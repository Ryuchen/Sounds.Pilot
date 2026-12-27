from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from tempfile import TemporaryDirectory
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import close_old_connections, connections
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_settlement_time, require_disposable_mysql
from console.deposit_refund import deposit_refund_eligibility
from orders.tests.factories import make_console_user, make_provider
from stores.context import store_context
from stores.db import transaction
from stores.models import StoreDomain
from wallet.models import (CashDepositTopup, DepositRefundApplication, IdempotencyKey, Transaction, Wallet,
                           WalletBookWriteGate, get_platform_wallet)
from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
from wallet.services import get_wallet
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False)
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class DepositRefundCutoverTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def test_staff_deposit_returns_wait_for_the_book_and_recover_the_original_posting(self):
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        left, right = WalletPrecisionAuditTests.make_stores(self)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
                                           ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club']))
        operators, memberships, profiles, due = {}, {}, {}, {}
        for store, host, count in ((left, 'sl.esports.club', 2), (right, 'xa.esports.club', 1)):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                staff = make_console_user(['escort:view', 'escort:deposit_topup', 'escort:deposit_refund'])
                account = get_or_create_account_for_legacy_user(staff)
                staff.admin_membership.account = account
                staff.admin_membership.save(update_fields=['account'])
                token, _ = issue_account_tokens(account)
                operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')
                operators[store.slug] = operator
                memberships[store.slug] = staff.admin_membership
                profiles[store.slug] = []
                for index in range(count):
                    user = make_provider(pk=62001 + index, deposit_mode='CASH', deposit_paid=0)
                    owner = get_or_create_account_for_legacy_user(user)
                    profile = user.escort_profile
                    profile.account = owner
                    profile.save(update_fields=['account'])
                    get_wallet(account=owner, user=user)
                    if store == left and index == 1:
                        token, _ = issue_account_tokens(owner)
                        applicant = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')
                    profiles[store.slug].append(profile)
                    posted = operator.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                        'amount': profile.effective_deposit_required, 'reason': '隔离测试现金押金收据',
                        'reference': f'deposit-cutover-receipt-{index}', 'client_request_id': f'deposit-cutover-paid-{index}',
                    }, format='json')
                    self.assertEqual(posted.data['code'], 0, posted.data)
                last = CashDepositTopup.objects.order_by('-created_at').first()
                due[store.slug] = last.created_at + timedelta(days=7, seconds=1)

        direct = {'amount': 9, 'coin_units_per_coin': 100, 'reason': '隔离测试退还本人押金',
                  'client_request_id': 'deposit-cutover-direct'}
        approval = {'request_id': 'deposit-cutover-approval', 'reason': '按原申请退还本人押金' + '已' * 245}
        left_profile = profiles[left.slug][0]
        left_path = f'/api/admin/escorts/{left_profile.pk}/deposit-refund/'
        with store_context(left), mysql_settlement_time(due[left.slug]):
            opened = applicant.post('/api/wallet/deposit-applications/', {
                'amount': 11, 'request_id': 'deposit-cutover-original-application',
            }, format='json')
            self.assertEqual(opened.data['code'], 0, opened.data)
            application = DepositRefundApplication.objects.get(pk=opened.data['data']['id'])
            process = f'/api/admin/deposit-applications/{application.pk}/process/'
            self.assertTrue(pause_wallet_writes('deposit-cutover-pause'))
            self.assertTrue(convert_live_wallets(pause_request_id='deposit-cutover-pause')['changed'])
            left_staff = operators[left.slug]
            blocked_direct = left_staff.post(left_path, direct, format='json')
            blocked_application = left_staff.post(process, approval, format='json')
            for blocked in (blocked_direct, blocked_application):
                self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                                 (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
            self.assertFalse(IdempotencyKey.objects.filter(request_id__in=(direct['client_request_id'], approval['request_id'])).exists())
            self.assertFalse(Transaction.objects.filter(tx_type='DEPOSIT', amount__gt=0).exists())
            application.refresh_from_db()
            self.assertEqual((application.status, application.coin_units_per_coin, application.amount), ('PENDING', 10, 11))

        with store_context(right), mysql_settlement_time(due[right.slug]):
            profile = profiles[right.slug][0]
            path = f'/api/admin/escorts/{profile.pk}/deposit-refund/'
            staff = operators[right.slug]
            legacy = {**direct, 'amount': 1}
            legacy.pop('coin_units_per_coin')
            revoke_id = 'deposit-cutover-legacy-revoked'
            caught_up = Event()
            membership = memberships[right.slug]
            original_role_ids = list(membership.roles.values_list('pk', flat=True))
            legacy_wallet = Wallet.objects.get(account=profile.account)
            Wallet.objects.filter(pk=legacy_wallet.pk).update(account=None)

            def watch_wallet_lock(*args, **kwargs):
                if kwargs.get('for_update'):
                    caught_up.set()
                return get_wallet(*args, **kwargs)

            def submit_during_revocation():
                close_old_connections()
                try:
                    with store_context(right), mysql_settlement_time(due[right.slug]):
                        return APIClient(**staff.defaults).post(path, {**legacy, 'client_request_id': revoke_id}, format='json')
                finally:
                    close_old_connections()

            try:
                with ThreadPoolExecutor(max_workers=1) as pool, patch('console.deposit_refund.get_wallet', watch_wallet_lock):
                    with transaction.atomic():
                        Wallet.objects.select_for_update().get(pk=legacy_wallet.pk)
                        pending = pool.submit(submit_during_revocation)
                        self.assertTrue(caught_up.wait(timeout=10))
                        membership.roles.clear()
                    denied = pending.result(timeout=15)
            finally:
                membership.roles.set(original_role_ids)
            self.assertEqual(denied.data['code'], 403, denied.data)
            self.assertFalse(IdempotencyKey.objects.filter(request_id=revoke_id).exists())
            legacy_wallet.refresh_from_db()
            self.assertIsNone(legacy_wallet.account_id)
            with patch('wallet.receipts.fund_success', side_effect=RuntimeError('隔离直退回执失败')):
                with self.assertRaisesMessage(RuntimeError, '隔离直退回执失败'):
                    staff.post(path, legacy, format='json')
            self.assertFalse(IdempotencyKey.objects.filter(request_id=legacy['client_request_id']).exists())
            self.assertFalse(Transaction.objects.filter(tx_type='DEPOSIT', amount__gt=0).exists())
            legacy_wallet.refresh_from_db()
            self.assertEqual((legacy_wallet.account_id, legacy_wallet.balance), (None, 0))

            def check_bound_history(owner, wallet):
                self.assertEqual(Wallet.objects.get(pk=wallet.pk).account_id, owner.account_id)
                return deposit_refund_eligibility(owner, wallet)

            with patch('console.deposit_refund.deposit_refund_eligibility', check_bound_history):
                posted = staff.post(path, legacy, format='json')
            self.assertEqual(posted.data['code'], 0, posted.data)
            legacy_wallet.refresh_from_db()
            self.assertEqual((legacy_wallet.account_id, legacy_wallet.balance), (profile.account_id, 1))
            proof = posted.data['data']
            self.assertEqual((proof['coin_units_per_coin'], proof['refunded_amount']), (10, 1))
            pause = 'deposit-cutover-legacy-direct'
            self.assertTrue(pause_wallet_writes(pause))
            originally = staff.post(path, legacy, format='json')
            self.assertEqual(originally.data.get('errorCode'), 'FUND_ALREADY_PROCESSED', originally.data)
            self.assertEqual(originally.data['fundResult'], posted.data)
            for changed in ({'amount': 2}, {'reason': '异内容'}, {'coin_units_per_coin': 100}):
                conflict = staff.post(path, {**legacy, **changed}, format='json')
                self.assertEqual(conflict.data.get('errorCode'), 'REQUEST_ID_CONFLICT', conflict.data)
            receipt = IdempotencyKey.objects.get(request_id=legacy['client_request_id'])
            IdempotencyKey.objects.filter(pk=receipt.pk).update(request_fingerprint='', response=None)
            try:
                old = staff.post(path, legacy, format='json')
                self.assertEqual(old.data.get('errorCode'), 'FUND_RESULT_UNAVAILABLE', old.data)
            finally:
                IdempotencyKey.objects.filter(pk=receipt.pk).update(
                    request_fingerprint=receipt.request_fingerprint, response=receipt.response)
            self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
            self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
            self.assertEqual(staff.post(path, legacy, format='json').data['fundResult'], posted.data)
            cross_store = staff.post(path, legacy, format='json', HTTP_HOST='sl.esports.club')
            self.assertIn(cross_store.status_code, (401, 403))
            self.assertNotIn('fundResult', cross_store.data)
            stale_id = 'deposit-cutover-stale-legacy'
            stale = staff.post(path, {**legacy, 'client_request_id': stale_id}, format='json')
            self.assertEqual((stale.data['code'], stale.data.get('errorCode')),
                             (409, 'DEPOSIT_REFUND_REFUSED'), stale.data)
            self.assertIn('记账单位已变化', stale.data['msg'])
            self.assertFalse(IdempotencyKey.objects.filter(request_id=stale_id).exists())
            credit = Transaction.objects.get(pk=proof['refund_transaction_id'])
            pair = Transaction.objects.filter(deposit_pair=credit)
            self.assertEqual((credit.coin_units_per_coin, pair.get().coin_units_per_coin), (10, 10))
            pair.update(coin_units_per_coin=100)
            try:
                bad = staff.post(path, legacy, format='json')
                self.assertEqual((bad.status_code, bad.data.get('errorCode')),
                                 (409, 'DEPOSIT_REFUND_RECEIPT_REVIEW'), bad.data)
            finally:
                pair.update(coin_units_per_coin=10)
            self.assertEqual(Wallet.objects.get(account=profile.account).balance, 10)
            self.assertEqual(Transaction.objects.filter(tx_type='DEPOSIT', amount__gt=0).count(), 1)

        with store_context(left), mysql_settlement_time(due[left.slug] + timedelta(seconds=1)):
            self.assertTrue(resume_wallet_writes('deposit-cutover-pause', expected_coin_units=100))
            result = left_staff.post(left_path, direct, format='json')
            payer_wallet = Wallet.objects.get(account_id=application.account_id)
            before = (payer_wallet.balance, get_platform_wallet().balance)
            with patch('wallet.deposit_applications.save_processing_receipt', side_effect=RuntimeError('隔离回执失败')):
                with self.assertRaisesMessage(RuntimeError, '隔离回执失败'):
                    left_staff.post(process, approval, format='json')
            application.refresh_from_db()
            payer_wallet.refresh_from_db()
            self.assertEqual((application.status, application.refund_transaction_id), ('PENDING', None))
            self.assertFalse(IdempotencyKey.objects.filter(request_id=approval['request_id']).exists())
            self.assertEqual((payer_wallet.balance, get_platform_wallet().balance), before)
            processed = left_staff.post(process, approval, format='json')
            for outcome in (result, processed):
                self.assertEqual(outcome.data['code'], 0, outcome.data)
            self.assertEqual(processed.data['data']['amount'], 11)
            application.refresh_from_db()
            self.assertEqual(application.processing_request.request_id, approval['request_id'])
            for tx_id, amount in ((result.data['data']['refund_transaction_id'], 9),
                                  (application.refund_transaction_id, 110)):
                refund = Transaction.objects.get(pk=tx_id)
                debit = Transaction.objects.get(deposit_pair=refund)
                self.assertEqual((refund.amount, debit.amount, refund.coin_units_per_coin, debit.coin_units_per_coin),
                                 (amount, -amount, 100, 100))
            self.assertTrue(pause_wallet_writes('deposit-cutover-replay'))
            self.assertEqual(left_staff.post(left_path, direct, format='json').data['fundResult'], result.data)
            for changed in ({**approval, 'reason': approval['reason'][:-1] + '改'},
                            {**approval, 'request_id': 'deposit-cutover-other-approval'}):
                conflict = left_staff.post(process, changed, format='json')
                self.assertEqual((conflict.status_code, conflict.data.get('errorCode')),
                                 (409, 'DEPOSIT_APPLICATION_PROCESS_CONFLICT'), conflict.data)
            self.assertFalse(IdempotencyKey.objects.filter(request_id='deposit-cutover-other-approval').exists())
            self.assertEqual(left_staff.post(process, approval, format='json').data, processed.data)
            DepositRefundApplication.objects.filter(pk=application.pk).update(resolution=approval['reason'][:-1] + '改')
            try:
                invalid = left_staff.post(process, approval, format='json')
                self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                                 (409, 'DEPOSIT_APPLICATION_PROCESS_REVIEW'), invalid.data)
            finally:
                DepositRefundApplication.objects.filter(pk=application.pk).update(resolution=approval['reason'])
            application_row = DepositRefundApplication.objects.filter(pk=application.pk)
            application_row.update(processing_request=None)
            try:
                missing = left_staff.post(process, approval, format='json')
                self.assertEqual((missing.status_code, missing.data.get('errorCode')),
                                 (409, 'DEPOSIT_APPLICATION_PROCESS_REVIEW'), missing.data)
            finally:
                application_row.update(processing_request_id=application.processing_request_id)
            direct_pair = Transaction.objects.filter(deposit_pair_id=result.data['data']['refund_transaction_id'])
            direct_pair.update(coin_units_per_coin=10)
            try:
                invalid = left_staff.post(left_path, direct, format='json')
                self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                                 (409, 'DEPOSIT_REFUND_RECEIPT_REVIEW'), invalid.data)
            finally:
                direct_pair.update(coin_units_per_coin=100)
            direct_credit = Transaction.objects.get(pk=result.data['data']['refund_transaction_id'])
            direct_postings = Transaction.objects.filter(pk__in=(direct_credit.pk, direct_pair.get().pk))
            direct_postings.update(deposit_business_cycle=None)
            try:
                invalid = left_staff.post(left_path, direct, format='json')
                self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                                 (409, 'DEPOSIT_REFUND_RECEIPT_REVIEW'), invalid.data)
            finally:
                direct_postings.update(deposit_business_cycle=direct_credit.deposit_business_cycle)
            application_pair = Transaction.objects.get(deposit_pair_id=application.refund_transaction_id)
            application_postings = Transaction.objects.filter(pk__in=(application.refund_transaction_id, application_pair.pk))
            application_postings.update(coin_units_per_coin=10)
            try:
                self.assertEqual(left_staff.post(process, approval, format='json').data['code'], 409)
            finally:
                application_postings.update(coin_units_per_coin=100)
            self.assertEqual(Transaction.objects.filter(tx_type='DEPOSIT', amount__gt=0).count(), 2)
            self.assertTrue(resume_wallet_writes('deposit-cutover-replay', expected_coin_units=100))
            application_row.update(status='PENDING')
            try:
                new_id = 'deposit-cutover-invalid-pending'
                invalid = left_staff.post(process, {**approval, 'request_id': new_id}, format='json')
                self.assertEqual((invalid.status_code, invalid.data.get('errorCode')),
                                 (409, 'DEPOSIT_APPLICATION_PROCESS_REVIEW'), invalid.data)
                self.assertFalse(IdempotencyKey.objects.filter(request_id=new_id).exists())
                self.assertEqual(Transaction.objects.filter(tx_type='DEPOSIT', amount__gt=0).count(), 2)
            finally:
                application_row.update(status='REFUNDED')
