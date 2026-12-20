import os
from datetime import timedelta, timezone as fixed_timezone
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, InterfaceError, OperationalError, connections
from django.db import transaction as directory_transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_provider
from stores.context import resolve_store, store_context
from stores.db import transaction
from stores.models import PlatformAccount, PlatformRoleGrant, Store
from stores.platform_auth import issue_tokens
from stores.tests_hosts import xinan_store
from wallet.models import (IdempotencyKey, SystemConfig, Transaction, WithdrawalPlatformEvent, WithdrawalRelease,
                           WithdrawRequest, get_platform_wallet)
from wallet.services import get_wallet
from site_messages.models import Message


@override_settings(ALLOWED_HOSTS=['*'], LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False, PLATFORM_IDENTITY_ENABLED=True)
class PlatformWithdrawalWorkflowTest(TestCase):
    databases = {'default', 'store_b'}
    if settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES:
        databases.add('store_a')

    def setUp(self):
        if settings.ISOLATED_CONTROL_PLANE and 'store_a' in self.databases:
            self.first, self.second = [
                Store.objects.update_or_create(slug=slug, defaults={
                    'database_alias': alias, 'name': name, 'status': Store.Status.ACTIVE,
                    'initialized_at': timezone.now(),
                })[0] for slug, alias, name in (
                    ('shenglang', 'store_a', '声浪电竞'), ('xinan', 'store_b', '兴安电竞'),
                )
            ]
        else:
            self.first, self.second = resolve_store(), xinan_store()
        self.finance = PlatformAccount(username='qa-finance', phone='13800001111', is_phone_verified=True)
        self.finance.set_password('test-only-password'); self.finance.save()
        PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug='xinan')
        self.finance_token = issue_tokens(self.finance, 'SMS', self.finance.phone)[0]
        with store_context(self.second):
            self.provider = make_provider()
            self.account = get_or_create_account_for_legacy_user(self.provider)
            self.wallet = get_wallet(account=self.account, user=self.provider)
            self.wallet.balance = 100000; self.wallet.save(update_fields=['balance'])
            staff = make_console_user(['withdraw:view', 'withdraw:audit'])
            self.staff = get_or_create_account_for_legacy_user(staff)
            staff.admin_membership.account = self.staff; staff.admin_membership.save(update_fields=['account'])
            for key, value in [('min_withdraw_amount','100'), ('withdraw_balance_threshold','0'), ('withdraw_tax_rate','5')]:
                SystemConfig.objects.update_or_create(key=key, defaults={'value':value})
            self.ptoken = issue_account_tokens(self.account)[0]
            self.stoken = issue_account_tokens(self.staff)[0]
        self.p = APIClient(HTTP_HOST='xa.esports.club'); self.p.credentials(HTTP_AUTHORIZATION='Bearer ' + self.ptoken)
        self.s = APIClient(HTTP_HOST='admin.esports.club'); self.s.credentials(HTTP_AUTHORIZATION='Bearer ' + self.stoken)
        self.f = APIClient(HTTP_HOST='admin.esports.club'); self.f.credentials(HTTP_AUTHORIZATION='Bearer ' + self.finance_token)

    def apply(self, key='withdraw-one'):
        result = self.p.post('/api/wallet/withdraw/', {'amount':20000, 'payee_method':'WECHAT',
            'payee_name':'测试收款人', 'payee_account':'qa-only', 'client_request_id':key}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        return result.data['data']['request']['id']

    def initial(self, pk):
        claim = self.s.post(f'/api/admin/withdrawals/{pk}/claim/').data
        self.assertEqual(claim['code'], 0, claim)
        result = self.s.post(f'/api/admin/withdrawals/{pk}/approve/',
            {'expected_claimed_at':claim['data']['claimed_at']}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)

    def action(self, pk, action, **data):
        return self.f.post(f'/api/admin/platform/withdrawals/xinan/{pk}/{action}', data, format='json')

    def test_hundredth_ledger_pays_to_fen_and_restores_one_tail(self):
        gross = 105_273
        with store_context(self.second):
            self.wallet.balance = gross
            self.wallet.coin_units_per_coin = 100
            self.wallet.save(update_fields=['balance', 'coin_units_per_coin'])
            SystemConfig.objects.filter(key='min_withdraw_amount').update(value='0')
            shop = get_platform_wallet()
            shop.coin_units_per_coin = 100
            shop.save(update_fields=['coin_units_per_coin'])
        url = '/api/wallet/withdraw/'
        quote = self.p.get(url, {'coin_units_per_coin': 100, 'amount': gross}).data['data']
        self.assertEqual((quote['actual_amount'], quote['tax_amount'], quote['payout_fen'], quote['retained_hundredths']),
                         (100_009, 5_264, 10_000, 9))
        self.assertEqual(quote['coin_units_per_coin'], 100)
        request = {'amount': gross, 'coin_units_per_coin': 100, 'payee_method': 'WECHAT',
                   'payee_name': '测试收款人', 'payee_account': 'qa-only', 'client_request_id': 'precision-withdraw',
                   'expected_config_version': quote['config_version'],
                   'expected_tax_rate': quote['tax_rate'], 'expected_tax_amount': quote['tax_amount'],
                   'expected_actual_amount': quote['actual_amount'], 'expected_payout_fen': quote['payout_fen'],
                   'expected_retained_hundredths': quote['retained_hundredths']}
        self.assertEqual(self.p.post(url, {**request, 'coin_units_per_coin': 10}, format='json').data['errorCode'],
                         'WITHDRAW_QUOTE_CHANGED')
        too_small = {**request, 'amount': 9, 'expected_tax_amount': 0, 'expected_actual_amount': 9,
                     'expected_payout_fen': 0,
                     'client_request_id': 'precision-zero-payout'}
        self.assertEqual(self.p.post(url, too_small, format='json').data['errorCode'], 'WITHDRAW_ZERO_PAYOUT')
        self.assertEqual(self.p.post(url, {**request, 'expected_retained_hundredths': 8}, format='json').data['errorCode'],
                         'WITHDRAW_QUOTE_CHANGED')
        with store_context(self.second):
            self.assertFalse(IdempotencyKey.objects.filter(request_id='precision-zero-payout').exists())
            self.wallet.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.wallet.frozen_amount), (gross, 0))
        original = self.p.post(url, request, format='json').data
        self.assertEqual(original['code'], 0, original)
        pk = original['data']['request']['id']
        with store_context(self.second):
            self.wallet.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.wallet.frozen_amount), (0, gross))
        self.initial(pk)
        self.assertEqual(self.action(pk, 'approve', client_request_id='precision-approval').data['code'], 0)
        payment = {'client_request_id': 'precision-paid', 'payout_reference': 'QA-PRECISION',
                   'paid_amount_fen': 10_000, 'paid_at': timezone.now().isoformat()}
        mismatch = self.action(pk, 'paid', **{**payment, 'client_request_id': 'precision-mismatch', 'paid_amount_fen': 10_001})
        self.assertEqual(mismatch.data['data']['status'], 'PAYMENT_UNKNOWN')
        with store_context(self.second):
            self.wallet.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.wallet.frozen_amount), (0, gross))
            self.assertFalse(self.wallet.transactions.filter(tx_type='WITHDRAW_TAIL').exists())
        self.assertEqual(self.action(pk, 'paid', **payment).data['code'], 0)
        self.assertTrue(self.action(pk, 'paid', **payment).data['data']['replayed'])
        self.assertEqual(self.p.post(url, request, format='json').data['fundResult'], original)
        with store_context(self.second):
            row = WithdrawRequest.objects.select_related('transaction', 'tail_return_transaction').get(pk=pk)
            self.wallet.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.wallet.frozen_amount), (9, 0))
            self.assertEqual((row.coin_units_per_coin, row.amount, row.payout_fen, row.retained_hundredths),
                             (100, gross, 10_000, 9))
            self.assertEqual((row.transaction.amount, row.transaction.coin_units_per_coin), (-gross, 100))
            tail = row.tail_return_transaction
            self.assertEqual((tail.wallet_id, tail.amount, tail.balance_before, tail.balance_after, tail.coin_units_per_coin),
                             (self.wallet.pk, 9, 0, 9, 100))
            self.assertEqual(self.wallet.transactions.filter(tx_type='WITHDRAW_TAIL').count(), 1)
            shop.refresh_from_db()
            fee = shop.transactions.get(tx_type=Transaction.TxType.WITHDRAW_TAX)
            self.assertEqual((shop.balance, fee.amount, fee.coin_units_per_coin), (5_264, 5_264, 100))
            self.assertEqual(-row.transaction.amount, 10 * row.payout_fen + fee.amount + tail.amount)
            from stores.platform_dashboard import _paid_withdrawal_summary
            self.assertEqual(_paid_withdrawal_summary()['actual_amount_fen'], 10_000)
            self.assertEqual(WithdrawalPlatformEvent.objects.get(withdrawal=row, action='paid').detail['retained_hundredths'], 9)

    def test_open_legacy_withdrawal_keeps_its_receipt_after_wallet_units_change(self):
        url = '/api/wallet/withdraw/'
        request = {'amount': 20_000, 'payee_method': 'WECHAT', 'payee_name': '测试收款人',
                   'payee_account': 'qa-only', 'client_request_id': 'previous-unit-withdraw'}
        original = self.p.post(url, request, format='json').data
        self.assertEqual(original['code'], 0, original)
        pk = original['data']['request']['id']
        pending_cancel = self.apply('previous-unit-cancel-original')
        with store_context(self.second):
            self.wallet.refresh_from_db()
            self.wallet.balance *= 10
            self.wallet.frozen_amount *= 10
            self.wallet.coin_units_per_coin = 100
            self.wallet.save(update_fields=['balance', 'frozen_amount', 'coin_units_per_coin'])
            shop = get_platform_wallet()
            shop.coin_units_per_coin = 100
            shop.save(update_fields=['coin_units_per_coin'])
        self.assertEqual(self.p.post(url, request, format='json').data['fundResult'], original)
        self.initial(pk)
        self.assertEqual(self.action(pk, 'approve', client_request_id='previous-unit-approve').data['code'], 0)
        payment = self.action(pk, 'paid', client_request_id='previous-unit-paid', payout_reference='QA-PREVIOUS',
                              paid_amount_fen=19_000, paid_at=timezone.now().isoformat())
        self.assertEqual(payment.data['code'], 0, payment.data)
        cancel_url = f'{url}{pending_cancel}/cancel/'
        cancellation = {'client_request_id': 'previous-unit-cancel'}
        cancelled = self.p.post(cancel_url, cancellation, format='json').data
        self.assertEqual(cancelled['code'], 0, cancelled)
        self.assertEqual(self.p.post(cancel_url, cancellation, format='json').data['fundResult'], cancelled)
        with store_context(self.second):
            row = WithdrawRequest.objects.get(pk=pk)
            self.assertEqual((row.amount, row.coin_units_per_coin, row.payout_fen), (20_000, 10, 19_000))
            self.assertEqual((row.transaction.amount, row.transaction.coin_units_per_coin), (-20_000, 10))
            self.assertIsNone(row.tail_return_transaction_id)
            self.wallet.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.wallet.frozen_amount), (800_000, 0))
            fee = Transaction.objects.get(wallet=shop, tx_type='WITHDRAW_TAX')
            self.assertEqual((fee.amount, fee.coin_units_per_coin), (10_000, 100))
            released = WithdrawalRelease.objects.select_related('original_transaction').get(withdrawal_id=pending_cancel)
            self.assertEqual((released.amount, released.coin_units_per_coin), (200_000, 100))
            self.assertEqual((released.original_transaction.amount, released.original_transaction.coin_units_per_coin),
                             (-20_000, 10))

    def test_platform_payment_reconciles_net_and_tax_once(self):
        for rate, tax in ((0, 0), (5, 1000)):
            with self.subTest(rate=rate):
                with store_context(self.second):
                    SystemConfig.objects.filter(key='withdraw_tax_rate').update(value=str(rate))
                    platform = get_platform_wallet()
                    platform_before = platform.balance
                    wallet_before = get_wallet(account=self.account).balance
                    existing_tax = list(platform.transactions.filter(tx_type='WITHDRAW_TAX').values_list('pk', flat=True))
                pk = self.apply(f'tax-{rate}')
                self.initial(pk)
                approved = self.action(pk, 'approve', client_request_id=f'tax-approval-{rate}')
                self.assertEqual(approved.data['code'], 0, approved.data)
                with store_context(self.second):
                    self.assertEqual(get_wallet(account=self.account).frozen_amount, 20000)
                    self.assertEqual(get_platform_wallet().balance, platform_before)
                net = 20000 - tax
                payment = {'client_request_id': f'tax-payment-{rate}', 'payout_reference': f'QA-TAX-{rate}',
                           'paid_amount_fen': net, 'paid_at': timezone.now().isoformat()}
                paid = self.action(pk, 'paid', **payment)
                self.assertEqual(paid.data['code'], 0, paid.data)
                self.assertTrue(self.action(pk, 'paid', **payment).data['data']['replayed'])
                with store_context(self.second):
                    row = WithdrawRequest.objects.get(pk=pk)
                    wallet = get_wallet(account=self.account)
                    platform.refresh_from_db()
                    traces = platform.transactions.filter(tx_type='WITHDRAW_TAX').exclude(pk__in=existing_tax)
                    self.assertEqual((row.status, row.tax_amount, row.actual_amount), ('PAID', tax, net))
                    self.assertEqual((row.transaction.status, row.transaction.amount), ('SUCCESS', -20000))
                    self.assertEqual((wallet_before - wallet.balance, wallet.frozen_amount), (net + tax, 0))
                    self.assertEqual(platform.balance - platform_before, tax)
                    self.assertEqual(list(traces.values_list('amount', 'balance_before', 'balance_after')),
                                     [(tax, platform_before, platform_before + tax)] if tax else [])

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                'License控制库故障边界/多店隔离/平台财务提现/门店上下文路由属正式契约深水区（18-盘点 License控制库/多店隔离/平台财务待联调）；最终联调启用')
    def test_store_initial_and_platform_final_do_not_pay_until_recorded(self):
        pk = self.apply(); self.initial(pk)
        with store_context(self.second):
            row = WithdrawRequest.objects.get(pk=pk); wallet = get_wallet(account=self.account)
            self.assertEqual((row.status, wallet.balance, wallet.frozen_amount, row.transaction.status),
                             ('STORE_APPROVED', 80000, 20000, 'PENDING'))
        self.assertEqual(self.action(pk, 'approve', client_request_id='platform-approve').data['code'], 0)
        with store_context(self.second):
            row.refresh_from_db(); wallet.refresh_from_db()
            self.assertEqual((row.status, wallet.frozen_amount, row.transaction.status), ('PLATFORM_APPROVED', 20000, 'PENDING'))
        payload = {'client_request_id':'payment-one', 'payout_reference':'QA-BATCH-1', 'paid_amount_fen':19000, 'paid_at':timezone.now().isoformat()}
        result = self.action(pk, 'paid', **payload)
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertTrue(self.action(pk, 'paid', **payload).data['data']['replayed'])
        with store_context(self.second):
            row.refresh_from_db(); wallet.refresh_from_db(); row.transaction.refresh_from_db()
            self.assertEqual((row.status, wallet.balance, wallet.frozen_amount, row.transaction.status), ('PAID', 80000, 0, 'SUCCESS'))
            self.assertEqual(Transaction.objects.filter(tx_type='WITHDRAW_TAX', amount=1000).count(), 1)
            self.assertEqual(WithdrawalPlatformEvent.objects.filter(withdrawal=row).count(), 2)
        history = self.f.get('/api/admin/platform/withdrawals/xinan', {'scope':'history'}).data['data']
        self.assertEqual(history['results'][0]['payout_reference'], 'QA-BATCH-1')
        self.assertEqual(self.f.get('/api/admin/platform/withdrawals/shenglang').status_code, 404)

    def test_control_failure_returns_retryable_503_without_changing_frozen_withdrawal(self):
        pk = self.apply(); self.initial(pk)
        def fail_control(_execute, _sql, _params, _many, _context):
            raise DatabaseError('simulated control outage')
        with connections['default'].execute_wrapper(fail_control):
            down = self.action(pk, 'approve', client_request_id='offline-approve')
        self.assertEqual(down.status_code, 503, down.data)
        self.assertIn('平台身份服务暂不可用', str(down.data))
        for error in (DatabaseError, InterfaceError):
            for boundary in ('_authorized_store', '_store_ready', 'account_for_token'):
                with self.subTest(error=error.__name__, boundary=boundary):
                    with patch(f'stores.platform_withdrawals.{boundary}', side_effect=error('control outage')):
                        unavailable = self.action(pk, 'approve', client_request_id='offline-approve')
                    self.assertEqual(unavailable.status_code, 503, unavailable.data)
                    self.assertEqual(unavailable.data['errorCode'], 'PLATFORM_UNAVAILABLE')
                    self.assertNotIn('data', unavailable.data)
        with store_context(self.second):
            row = WithdrawRequest.objects.get(pk=pk)
            wallet = get_wallet(account=self.account)
            self.assertEqual((row.status, wallet.balance, wallet.frozen_amount, row.transaction.status),
                             ('STORE_APPROVED', 80000, 20000, 'PENDING'))
            self.assertFalse(WithdrawalPlatformEvent.objects.filter(withdrawal=row).exists())
        restored = self.action(pk, 'approve', client_request_id='offline-approve')
        self.assertEqual(restored.status_code, 200, restored.data)
        self.assertEqual(restored.data['code'], 0, restored.data)

    def test_platform_approval_store_write_failure_can_retry_original_request(self):
        pk = self.apply()
        self.initial(pk)
        key = 'approve-store-write-retry'
        for error in (DatabaseError, InterfaceError):
            def disconnect_event_insert(execute, sql, params, many, context):
                if sql.lstrip().upper().startswith('INSERT') and 'wallet_withdrawalplatformevent' in sql.lower():
                    raise error('isolated store write failure')
                return execute(sql, params, many, context)

            with self.subTest(error=error.__name__):
                with connections[self.second.database_alias].execute_wrapper(disconnect_event_insert):
                    unavailable = self.action(pk, 'approve', client_request_id=key)
                self.assertEqual(unavailable.status_code, 503, unavailable.data)
                self.assertEqual(unavailable.data['errorCode'], 'WITHDRAWAL_UNAVAILABLE')
                self.assertNotIn('data', unavailable.data)
                with store_context(self.second):
                    row = WithdrawRequest.objects.select_related('transaction').get(pk=pk)
                    wallet = get_wallet(account=self.account)
                    self.assertEqual((row.status, row.transaction.status, wallet.balance, wallet.frozen_amount),
                                     ('STORE_APPROVED', 'PENDING', 80000, 20000))
                    self.assertFalse(WithdrawalPlatformEvent.objects.filter(withdrawal=row).exists())
        restored = self.action(pk, 'approve', client_request_id=key)
        self.assertEqual(restored.status_code, 200, restored.data)
        self.assertFalse(restored.data['data']['replayed'])
        replay = self.action(pk, 'approve', client_request_id=key)
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertTrue(replay.data['data']['replayed'])
        with store_context(self.second):
            row.refresh_from_db()
            wallet.refresh_from_db()
            self.assertEqual((row.status, row.transaction.status, wallet.balance, wallet.frozen_amount),
                             ('PLATFORM_APPROVED', 'PENDING', 80000, 20000))
            self.assertEqual(WithdrawalPlatformEvent.objects.filter(withdrawal=row, request_id=key).count(), 1)

    def test_committed_event_audit_is_recovered_by_original_request_retry(self):
        from stores.models import PlatformAuditEvent, PlatformWithdrawalAuditReceipt
        pk = self.apply(); self.initial(pk)
        def fail_audit_insert(execute, sql, params, many, context):
            if sql.lstrip().upper().startswith('INSERT') and 'stores_platformauditevent' in sql.lower():
                raise DatabaseError('simulated control audit write outage')
            return execute(sql, params, many, context)
        with connections['default'].execute_wrapper(fail_audit_insert):
            with self.captureOnCommitCallbacks(using='store_b', execute=True):
                first = self.action(pk, 'approve', client_request_id='recover-approve')
        self.assertEqual(first.data['code'], 0, first.data)
        self.assertEqual(first.data['data']['audit_status'], 'PENDING')
        with store_context(self.second):
            event = WithdrawalPlatformEvent.objects.get(withdrawal_id=pk, action='approve')
            wallet = get_wallet(account=self.account)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (80000, 20000))
        self.assertFalse(PlatformWithdrawalAuditReceipt.objects.filter(store=self.second, tenant_event_id=event.pk).exists())
        listing = self.f.get(f'/api/admin/platform/withdrawals/xinan/{pk}/audit-recover')
        self.assertEqual(listing.data['data']['events'][0]['audit_status'], 'MISSING')
        with self.captureOnCommitCallbacks(using='default', execute=True), self.captureOnCommitCallbacks(using='store_b', execute=True):
            repeat = self.action(pk, 'approve', client_request_id='recover-approve')
        self.assertTrue(repeat.data['data']['replayed'])
        self.assertEqual(repeat.data['data']['audit_status'], 'RECORDED')
        receipt = PlatformWithdrawalAuditReceipt.objects.get(store=self.second, tenant_event_id=event.pk)
        self.assertEqual((receipt.audit.account_id, receipt.audit.action, receipt.audit.detail['request_id']),
                         (self.finance.pk, 'withdraw.approve', 'recover-approve'))
        self.assertEqual(PlatformAuditEvent.objects.filter(action='withdraw.approve', target_id=str(pk)).count(), 1)
        with store_context(self.second):
            self.assertEqual(WithdrawalPlatformEvent.objects.filter(withdrawal_id=pk).count(), 1)
            wallet.refresh_from_db(); self.assertEqual((wallet.balance, wallet.frozen_amount), (80000, 20000))

    def test_manual_audit_disconnect_is_retryable_with_the_same_event(self):
        from stores.models import PlatformAuditEvent, PlatformWithdrawalAuditReceipt

        pk = self.apply()
        self.initial(pk)
        key = 'audit-disconnect-approve'
        approved = self.action(pk, 'approve', client_request_id=key)
        self.assertEqual(approved.status_code, 200, approved.data)
        with store_context(self.second):
            event = WithdrawalPlatformEvent.objects.get(withdrawal_id=pk, action='approve')
        path = f'/api/admin/platform/withdrawals/xinan/{pk}/audit-recover'
        data = {'event_id': event.pk, 'client_request_id': key}

        for alias, table in (
            ('default', 'stores_platformwithdrawalauditreceipt'),
            (self.second.database_alias, 'wallet_withdrawalplatformevent'),
        ):
            def disconnect(execute, sql, params, many, context):
                if sql.lstrip().upper().startswith('SELECT') and table in sql.lower():
                    raise InterfaceError('isolated audit connection lost')
                return execute(sql, params, many, context)

            with self.subTest(alias=alias), connections[alias].execute_wrapper(disconnect):
                for response in (self.f.get(path), self.f.post(path, data, format='json')):
                    self.assertEqual(response.status_code, 503, response.data)
                    self.assertEqual(response.data['errorCode'], 'AUDIT_UNAVAILABLE')
                    self.assertNotIn('data', response.data)
        self.assertFalse(PlatformWithdrawalAuditReceipt.objects.filter(store=self.second).exists())

        with self.captureOnCommitCallbacks(using='default', execute=True):
            recovered = self.f.post(path, data, format='json')
        self.assertEqual(recovered.status_code, 200, recovered.data)
        self.assertTrue(recovered.data['data']['recovered'])
        with self.captureOnCommitCallbacks(using='default', execute=True):
            replay = self.f.post(path, data, format='json')
        self.assertFalse(replay.data['data']['recovered'])
        self.assertEqual(replay.data['data']['audit_id'], recovered.data['data']['audit_id'])
        self.assertEqual(PlatformWithdrawalAuditReceipt.objects.filter(store=self.second).count(), 1)
        self.assertEqual(PlatformAuditEvent.objects.filter(
            target_store_slug=self.second.slug, action='withdraw.approve', target_id=str(pk)).count(), 1)

    def test_manual_audit_read_rechecks_store_scope_after_reading_events(self):
        from stores.platform_withdrawal_audit import read_event

        pk = self.apply()
        self.initial(pk)
        approved = self.action(pk, 'approve', client_request_id='audit-scope-approve')
        self.assertEqual(approved.status_code, 200, approved.data)
        PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug=self.first.slug)
        path = f'/api/admin/platform/withdrawals/xinan/{pk}/audit-recover'
        self.assertEqual(self.f.get(path).status_code, 200)

        def read_then_revoke(store, withdrawal_id, event_id):
            facts = read_event(store, withdrawal_id, event_id)
            PlatformRoleGrant.objects.filter(account=self.finance, scope_slug=store.slug).update(is_active=False)
            return facts

        with patch('stores.platform_withdrawal_audit.read_event', side_effect=read_then_revoke):
            response = self.f.get(path)
        self.assertEqual(response.status_code, 404)
        self.assertNotIn('data', response.data)
        self.assertEqual(self.f.get(path).status_code, 404)

    def test_withdrawal_queue_discards_payee_details_if_store_access_is_revoked(self):
        from stores.models import PlatformAuditEvent

        pk = self.apply()
        self.initial(pk)
        PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug=self.first.slug)
        path = '/api/admin/platform/withdrawals/xinan'
        allowed = self.f.get(path)
        self.assertEqual(allowed.status_code, 200, allowed.data)
        self.assertEqual((allowed.data['data']['results'][0]['id'], allowed['Cache-Control']), (pk, 'no-store'))
        self.assertEqual(allowed.data['data']['results'][0]['payee_account'], 'qa-only')
        reads = []

        def revoke_after_read(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if sql.lstrip().upper().startswith('SELECT') and 'payee_account' in sql.lower():
                reads.append(True)
                PlatformRoleGrant.objects.filter(account=self.finance, scope_slug=self.second.slug).update(is_active=False)
            return result

        with connections[self.second.database_alias].execute_wrapper(revoke_after_read):
            response = self.f.get(path)
        self.assertEqual(reads, [True])
        self.assertEqual(response.status_code, 404)
        self.assertNotIn('data', response.data)
        self.assertEqual(PlatformAuditEvent.objects.filter(
            account=self.finance, action='withdraw.view_queue', target_store_slug=self.second.slug).count(), 1)

    def test_withdrawal_stores_discards_revoked_store_from_final_scope(self):
        from stores.platform_withdrawals import _read_store

        pk = self.apply()
        self.initial(pk)
        self.first.initialized_at = timezone.now()
        self.first.save(update_fields=['initialized_at'])
        PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug=self.first.slug)

        def revoke_after_read(store):
            facts = _read_store(store)
            if store.pk == self.second.pk:
                self.assertEqual(facts[0], {'STORE_APPROVED': 1})
                PlatformRoleGrant.objects.filter(account=self.finance, scope_slug=store.slug).update(is_active=False)
            return facts

        with patch('stores.platform_withdrawals._read_store', side_effect=revoke_after_read):
            response = self.f.get('/api/admin/platform/withdrawals')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item['slug'] for item in response.data['data']['stores']], [self.first.slug])

    def test_withdrawal_list_results_preserve_known_stores_and_require_audit(self):
        pk = self.apply()
        self.initial(pk)
        self.first.initialized_at = timezone.now()
        self.first.save(update_fields=['initialized_at'])
        PlatformRoleGrant.objects.create(account=self.finance, role='FINANCE', scope_slug=self.first.slug)
        summary_path = '/api/admin/platform/withdrawals'
        queue_path = f'{summary_path}/xinan'

        def disconnect(execute, sql, params, many, context):
            if sql.lstrip().upper().startswith('SELECT') and 'wallet_withdrawrequest' in sql.lower():
                raise InterfaceError('isolated store connection lost')
            return execute(sql, params, many, context)

        with connections[self.second.database_alias].execute_wrapper(disconnect):
            summary = self.f.get(summary_path)
            queue = self.f.get(queue_path)
        self.assertEqual(summary.status_code, 200, summary.data)
        rows = {row['slug']: row for row in summary.data['data']['stores']}
        self.assertEqual((rows[self.first.slug]['status'], rows[self.first.slug]['counts']), ('OK', {}))
        self.assertEqual((rows[self.second.slug]['status'], rows[self.second.slug]['counts'],
                          rows[self.second.slug]['legacy_pending']), ('UNAVAILABLE', None, None))
        self.assertEqual(queue.status_code, 503, queue.data)
        self.assertNotIn('data', queue.data)

        def fail_audit(execute, sql, params, many, context):
            if sql.lstrip().upper().startswith('INSERT') and 'stores_platformauditevent' in sql.lower():
                raise InterfaceError('isolated control audit write failure')
            return execute(sql, params, many, context)

        for path in (summary_path, queue_path):
            with (self.subTest(path=path), directory_transaction.atomic(using='default'),
                  connections['default'].execute_wrapper(fail_audit)):
                response = self.f.get(path)
                self.assertEqual(response.status_code, 503, response.data)
                self.assertEqual(response.data['errorCode'], 'PLATFORM_UNAVAILABLE')
                self.assertNotIn('data', response.data)
        restored = self.f.get(queue_path)
        self.assertEqual(restored.status_code, 200, restored.data)
        self.assertEqual(restored.data['data']['results'][0]['id'], pk)

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                'License控制库故障边界/多店隔离/平台财务提现/门店上下文路由属正式契约深水区（18-盘点 License控制库/多店隔离/平台财务待联调）；最终联调启用')
    def test_paid_event_audit_recovery_preserves_actor_and_never_repays(self):
        from stores.models import PlatformAuditEvent, PlatformWithdrawalAuditReceipt
        pk = self.apply(); self.initial(pk)
        with self.captureOnCommitCallbacks(using='store_b', execute=True):
            self.assertEqual(self.action(pk, 'approve', client_request_id='paid-audit-approve').data['code'], 0)
        with self.captureOnCommitCallbacks(using='store_b', execute=True):
            self.assertEqual(self.action(pk, 'mark-unknown', client_request_id='paid-audit-unknown', reason='等待核对').data['code'], 0)
        payload = {'client_request_id': 'paid-audit-paid', 'payout_reference': 'synthetic-receipt', 'paid_amount_fen': 19000, 'paid_at': timezone.now().isoformat()}
        def fail_audit_insert(execute, sql, params, many, context):
            if sql.lstrip().upper().startswith('INSERT') and 'stores_platformauditevent' in sql.lower():
                raise DatabaseError('simulated control audit write outage')
            return execute(sql, params, many, context)
        with connections['default'].execute_wrapper(fail_audit_insert):
            with self.captureOnCommitCallbacks(using='store_b', execute=True):
                first = self.action(pk, 'paid', **payload)
        self.assertEqual(first.data['code'], 0, first.data)
        with store_context(self.second):
            event = WithdrawalPlatformEvent.objects.get(withdrawal_id=pk, action='paid')
            wallet = get_wallet(account=self.account)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (80000, 0))
            self.assertEqual(Transaction.objects.filter(tx_type='WITHDRAW_TAX', amount=1000).count(), 1)
        other = PlatformAccount(username='audit-recovery-finance', phone='13800002222', is_phone_verified=True)
        other.set_password('synthetic-password'); other.save()
        PlatformRoleGrant.objects.create(account=other, role='FINANCE', scope_slug='xinan')
        token, _ = issue_tokens(other, 'SMS', other.phone)
        client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        url = f'/api/admin/platform/withdrawals/xinan/{pk}/audit-recover'
        self.assertEqual(client.post(url, {'event_id': event.pk, 'client_request_id': 'wrong'}, format='json').status_code, 409)
        with self.captureOnCommitCallbacks(using='default', execute=True):
            recovered = client.post(url, {'event_id': event.pk, 'client_request_id': payload['client_request_id']}, format='json')
        self.assertEqual(recovered.status_code, 200, recovered.data)
        self.assertTrue(recovered.data['data']['recovered'])
        with self.captureOnCommitCallbacks(using='default', execute=True):
            repeat = client.post(url, {'event_id': event.pk, 'client_request_id': payload['client_request_id']}, format='json')
        self.assertFalse(repeat.data['data']['recovered'])
        audit = PlatformWithdrawalAuditReceipt.objects.get(store=self.second, tenant_event_id=event.pk).audit
        self.assertEqual((audit.account_id, audit.detail['recovered_by']), (self.finance.pk, str(other.pk)))
        self.assertEqual(PlatformAuditEvent.objects.filter(action='withdraw.paid', target_id=str(pk)).count(), 1)
        with store_context(self.second):
            wallet.refresh_from_db()
            self.assertEqual((wallet.balance, wallet.frozen_amount), (80000, 0))
            self.assertEqual(Transaction.objects.filter(tx_type='WITHDRAW_TAX', amount=1000).count(), 1)
            self.assertEqual(WithdrawalPlatformEvent.objects.filter(withdrawal_id=pk, action='paid').count(), 1)

    def test_owner_can_cancel_after_claim_but_before_store_review(self):
        pk = self.apply()
        self.assertEqual(self.s.post(f'/api/admin/withdrawals/{pk}/claim/').data['code'], 0)
        result = self.p.post(f'/api/wallet/withdraw/{pk}/cancel/', {'client_request_id':'cancel-1'}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        with store_context(self.second):
            row = WithdrawRequest.objects.get(pk=pk); wallet = get_wallet(account=self.account)
            self.assertEqual((row.status, wallet.balance, wallet.frozen_amount, row.transaction.status), ('CANCELLED', 100000, 0, 'FAILED'))
        self.assertEqual(self.s.post(f'/api/admin/withdrawals/{pk}/approve/', {}).status_code, 409)

    def test_unknown_payment_cannot_be_rejected_without_unpaid_confirmation(self):
        pk = self.apply(); self.initial(pk)
        self.action(pk, 'approve', client_request_id='approve')
        self.assertEqual(self.action(pk, 'mark-unknown', client_request_id='unknown', reason='等待核实').data['code'], 0)
        self.assertEqual(self.action(pk, 'reject', client_request_id='reject1', reason='核查').status_code, 409)
        with store_context(self.second):
            self.assertEqual(get_wallet(account=self.account).frozen_amount, 20000)
        result = self.action(pk, 'reject', client_request_id='reject2', reason='确认未付', confirmed_unpaid=True)
        self.assertEqual(result.data['code'], 0, result.data)
        with store_context(self.second):
            wallet = get_wallet(account=self.account)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (100000, 0))

    def dashboard_client(self):
        actor = PlatformAccount(username='qa-dashboard-admin', phone='13800003333')
        actor.set_password('test-only-dashboard-password')
        actor.save()
        PlatformRoleGrant.objects.create(account=actor, role='SUPER_ADMIN', scope_slug='*')
        dashboard = APIClient(HTTP_HOST='admin.esports.club')
        credentials = {'username': actor.username, 'password': 'test-only-dashboard-password'}
        delivered = []
        login = '/api/admin/platform/auth/login'
        with patch('stores.platform_auth.send_verification_code',
                   side_effect=lambda phone, code: delivered.append(code)):
            challenge = dashboard.post(login, credentials, format='json')
            self.assertEqual(challenge.status_code, 200, challenge.data)
            signed = dashboard.post(login, {**credentials, 'smsChallenge': challenge.data['data']['smsChallenge'],
                                            'smsCode': delivered[0]}, format='json')
            self.assertEqual(signed.status_code, 200, signed.data)
        dashboard.credentials(HTTP_AUTHORIZATION='Bearer ' + signed.data['data']['token'])
        return dashboard

    def test_dashboard_keeps_unconfirmed_payouts_out_of_a_complete_total(self):
        pk = self.apply()
        self.initial(pk)
        self.assertEqual(self.action(pk, 'approve', client_request_id='dashboard-approve').status_code, 200)
        dashboard = self.dashboard_client()
        path = '/api/admin/platform/dashboard'
        zero = {'count': 0, 'actual_amount_fen': 0}
        approved = dashboard.get(path).data['data']
        self.assertTrue(approved['complete'])
        self.assertEqual(approved['partial_paid_withdrawals'], zero)

        unknown = self.action(pk, 'mark-unknown', client_request_id='dashboard-unknown', reason='等待核实')
        self.assertEqual(unknown.status_code, 200, unknown.data)
        with CaptureQueriesContext(connections[self.second.database_alias]) as queries:
            pending = dashboard.get(path)
        self.assertEqual(pending.status_code, 200, pending.data)
        data = pending.data['data']
        rows = {row['slug']: row for row in data['stores']}
        self.assertFalse(data['complete'])
        self.assertEqual(data['partial_paid_withdrawals'], zero)
        self.assertEqual(rows[self.first.slug]['counts']['paid_withdrawals'],
                         {**zero, 'status': 'OK', 'actual_amount': 0})
        self.assertEqual(rows[self.second.slug]['status'], 'OK')
        self.assertIsNotNone(rows[self.second.slug]['read_at'])
        self.assertEqual(rows[self.second.slug]['counts']['paid_withdrawals'],
                         {'status': 'REVIEW', 'count': None, 'actual_amount': None, 'actual_amount_fen': None})
        payout_queries = [query for query in queries if query['sql'].lstrip().upper().startswith('SELECT')
                          and 'wallet_withdrawrequest' in query['sql'].lower()]
        self.assertEqual(len(payout_queries), 1)

        with store_context(self.second):
            row = WithdrawRequest.objects.select_related('transaction').get(pk=pk)
            wallet = get_wallet(account=self.account)
            self.assertEqual((row.status, row.transaction.status, wallet.balance, wallet.frozen_amount),
                             ('PAYMENT_UNKNOWN', 'PENDING', 80000, 20000))
            self.assertEqual((row.actual_amount, row.tax_amount), (19000, 1000))
            self.assertFalse(WithdrawalPlatformEvent.objects.filter(withdrawal=row, action='paid').exists())
        rejected = self.action(pk, 'reject', client_request_id='dashboard-rejected',
                               reason='确认未付', confirmed_unpaid=True)
        self.assertEqual(rejected.status_code, 200, rejected.data)
        resolved = dashboard.get(path).data['data']
        self.assertTrue(resolved['complete'])
        self.assertEqual(resolved['partial_paid_withdrawals'], zero)
        with store_context(self.second):
            row.refresh_from_db()
            wallet.refresh_from_db()
            self.assertEqual((row.status, row.transaction.status, wallet.balance, wallet.frozen_amount),
                             ('REJECTED', 'FAILED', 100000, 0))

    def test_dashboard_requires_matching_paid_event_and_wallet_posting(self):
        pk = self.apply()
        self.initial(pk)
        self.assertEqual(self.action(pk, 'approve', client_request_id='dashboard-event-approve').status_code, 200)
        paid_at = timezone.now().astimezone(fixed_timezone(timedelta(hours=8)))
        paid = self.action(pk, 'paid', client_request_id='dashboard-event-paid', payout_reference='QA-PAID-DASHBOARD',
                           paid_amount_fen=19000, paid_at=paid_at.isoformat())
        self.assertEqual(paid.status_code, 200, paid.data)
        dashboard = self.dashboard_client()

        def totals():
            response = dashboard.get('/api/admin/platform/dashboard')
            self.assertEqual(response.status_code, 200, response.data)
            return response.data['data']

        def assert_needs_review():
            data = totals()
            stores = {row['slug']: row['counts']['paid_withdrawals'] for row in data['stores']}
            self.assertEqual(stores[self.second.slug],
                             {'status': 'REVIEW', 'count': None, 'actual_amount': None, 'actual_amount_fen': None})
            self.assertFalse(data['complete'])
            self.assertEqual(data['partial_paid_withdrawals'], {'count': 0, 'actual_amount_fen': 0})

        with CaptureQueriesContext(connections[self.second.database_alias]) as queries:
            valid = totals()
        self.assertEqual(sum(query['sql'].lstrip().upper().startswith('SELECT')
                             and 'wallet_withdrawrequest' in query['sql'].lower() for query in queries), 1)
        self.assertTrue(valid['complete'])
        self.assertEqual(valid['partial_paid_withdrawals'], {'count': 1, 'actual_amount_fen': 19000})

        with store_context(self.second):
            event = WithdrawalPlatformEvent.objects.get(withdrawal_id=pk, action='paid')
            event.action = 'approve'
            event.save(update_fields=['action'])
        assert_needs_review()

        for changes in ({'paid_amount_fen': 19001}, {'paid_amount_fen': '19000'},
                        {'payout_reference': 'QA-WRONG'}, {'paid_at': (paid_at + timedelta(microseconds=1)).isoformat()}):
            with self.subTest(changes=changes):
                with store_context(self.second):
                    WithdrawalPlatformEvent.objects.filter(pk=event.pk).update(action='paid', detail={**event.detail, **changes})
                assert_needs_review()

        with store_context(self.second):
            legacy_detail = {key: value for key, value in event.detail.items() if key != 'paid_amount_fen'}
            WithdrawalPlatformEvent.objects.filter(pk=event.pk).update(detail=legacy_detail)
        assert_needs_review()

        with store_context(self.second):
            WithdrawalPlatformEvent.objects.filter(pk=event.pk).update(detail=event.detail)
            row = WithdrawRequest.objects.get(pk=pk)
            original_balance = row.transaction.balance_after
            Transaction.objects.filter(pk=row.transaction_id).update(balance_after=original_balance + 1)
        assert_needs_review()
        with store_context(self.second):
            Transaction.objects.filter(pk=row.transaction_id).update(balance_after=original_balance)
        restored = totals()
        self.assertEqual(restored['partial_paid_withdrawals'], valid['partial_paid_withdrawals'])

        with store_context(self.second):
            WithdrawalPlatformEvent.objects.create(withdrawal_id=pk, action='paid', from_status=event.from_status,
                to_status=event.to_status, platform_actor_id=event.platform_actor_id, actor_name=event.actor_name,
                request_id='duplicate-paid-event-test', request_fingerprint=event.request_fingerprint, detail=event.detail)
        assert_needs_review()

    def test_old_pending_record_cannot_be_mistaken_for_unpaid(self):
        pk = self.apply()
        with store_context(self.second):
            WithdrawRequest.objects.filter(pk=pk).update(workflow_version=1)
        self.assertEqual(self.s.post(f'/api/admin/withdrawals/{pk}/claim/').status_code, 409)
        self.assertEqual(self.p.post(f'/api/wallet/withdraw/{pk}/cancel/', {'client_request_id':'legacy'}, format='json').data['code'], 409)
        with store_context(self.second):
            self.assertEqual(get_wallet(account=self.account).frozen_amount, 20000)

    def test_platform_can_inspect_legacy_facts_without_guessing_payment_or_changing_funds(self):
        pk = self.apply()
        with store_context(self.second):
            row = WithdrawRequest.objects.get(pk=pk)
            row.workflow_version = 1
            row.payout_reference = 'HISTORICAL-EVIDENCE'
            row.save(update_fields=['workflow_version', 'payout_reference'])
            wallet = get_wallet(account=self.account)
            before = (wallet.balance, wallet.frozen_amount, row.status, row.transaction.status)
        summary = self.f.get('/api/admin/platform/withdrawals')
        self.assertEqual(summary['Cache-Control'], 'no-store')
        self.assertEqual([(item['slug'], item['legacy_pending']) for item in summary.data['data']['stores']], [('xinan', 1)])
        result = self.f.get('/api/admin/platform/withdrawals/xinan', {'scope': 'legacy'})
        self.assertEqual(result['Cache-Control'], 'no-store')
        record = result.data['data']['results'][0]
        self.assertEqual((record['id'], record['status'], record['payout_reference']), (pk, 'PENDING', 'HISTORICAL-EVIDENCE'))
        self.assertEqual((record['legacy_ledger']['transaction_status'], record['legacy_ledger']['transaction_amount'],
                          record['legacy_ledger']['wallet_frozen_total'], record['legacy_ledger']['owner_match']),
                         ('PENDING', -20000, 20000, True))
        self.assertEqual(self.f.get('/api/admin/platform/withdrawals/shenglang', {'scope':'legacy'}).status_code, 404)
        with store_context(self.second):
            row.refresh_from_db(); wallet.refresh_from_db(); row.transaction.refresh_from_db()
            self.assertEqual((wallet.balance, wallet.frozen_amount, row.status, row.transaction.status), before)
            self.assertFalse(WithdrawalPlatformEvent.objects.filter(withdrawal=row).exists())

    def test_legacy_missing_transaction_is_reported_without_fabrication(self):
        pk = self.apply()
        with store_context(self.second):
            WithdrawRequest.objects.filter(pk=pk).update(workflow_version=1, transaction=None)
        result = self.f.get('/api/admin/platform/withdrawals/xinan', {'scope':'legacy'}).data['data']['results'][0]
        self.assertEqual(result['legacy_ledger'], {'transaction_present': False})
        with store_context(self.second):
            self.assertEqual(get_wallet(account=self.account).frozen_amount, 20000)

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                'License控制库故障边界/多店隔离/平台财务提现/门店上下文路由属正式契约深水区（18-盘点 License控制库/多店隔离/平台财务待联调）；最终联调启用')
    @override_settings(WITHDRAWAL_NOTICE_RECOVERY_ENABLED=True)
    def test_review_and_payment_notices_follow_real_transitions_without_duplicates(self):
        pk = self.apply(); self.initial(pk)
        self.assertEqual(self.action(pk, 'approve', client_request_id='notices-approve').data['code'], 0)
        self.assertEqual(self.action(pk, 'mark-unknown', client_request_id='notices-unknown',
                                     reason='财务内部核实').data['code'], 0)
        payload = {'client_request_id':'notices-paid', 'payout_reference':'QA-NOTICE', 'paid_amount_fen':19000, 'paid_at':timezone.now().isoformat()}
        self.assertEqual(self.action(pk, 'paid', **payload).data['code'], 0)
        self.assertTrue(self.action(pk, 'paid', **payload).data['data']['replayed'])
        with store_context(self.second):
            messages = list(Message.objects.filter(recipient_account=self.account).order_by('id'))
            self.assertEqual([msg.title for msg in messages], ['提现申请已提交', '提现门店初审通过',
                             '提现平台终审通过', '提现打款待核实', '提现已登记打款'])
            self.assertTrue(all(msg.action_url == f'/pages/wallet/index?withdraw_id={pk}' for msg in messages))
            self.assertNotIn('财务内部核实', messages[2].detail)
        with store_context(self.first):
            self.assertFalse(Message.objects.filter(title='提现已登记打款').exists())
        self.assertEqual(self.p.get('/api/messages/').data['data']['total'], 5)

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                'License控制库故障边界/多店隔离/平台财务提现/门店上下文路由属正式契约深水区（18-盘点 License控制库/多店隔离/平台财务待联调）；最终联调启用')
    def test_message_failure_does_not_change_committed_payment_outcome(self):
        pk = self.apply(); self.initial(pk)
        self.action(pk, 'approve', client_request_id='notice-failure-approve')
        with patch('site_messages.models.Message.objects.create', side_effect=DatabaseError('isolated failure')):
            with self.assertLogs('wallet.withdraw_notifications', level='ERROR'):
                result = self.action(pk, 'paid', client_request_id='notice-failure-paid',
                                     payout_reference='QA-FAIL-NOTICE', paid_amount_fen=19000,
                                     paid_at=timezone.now().isoformat())
        self.assertEqual(result.data['code'], 0, result.data)
        with store_context(self.second):
            row = WithdrawRequest.objects.get(pk=pk); wallet = get_wallet(account=self.account)
            self.assertEqual((row.status, row.transaction.status, wallet.balance, wallet.frozen_amount),
                             ('PAID', 'SUCCESS', 80000, 0))

    def test_finance_rejection_and_cancellation_notify_after_unpaid_confirmation(self):
        for action, title in [('reject', '提现审核未通过'), ('cancel', '提现已取消')]:
            with self.subTest(action=action):
                pk = self.apply('notice-' + action); self.initial(pk)
                self.assertEqual(self.action(pk, action, client_request_id='notice-' + action,
                    reason='收款信息需核对', confirmed_unpaid=True).data['code'], 0)
                with store_context(self.second):
                    message = Message.objects.get(recipient_account=self.account, title=title,
                        action_url=f'/pages/wallet/index?withdraw_id={pk}')
                    self.assertIn('收款信息需核对', message.detail)
                    wallet = get_wallet(account=self.account)
                    self.assertEqual((wallet.balance, wallet.frozen_amount), (100000, 0))

    def test_rollback_removes_new_notice_and_leaves_funds_and_state(self):
        pk = self.apply(); self.initial(pk)
        with store_context(self.second):
            before = Message.objects.filter(recipient_account=self.account).count()
            with self.assertRaisesRegex(RuntimeError, 'rollback fixture'):
                with transaction.atomic():
                    self.assertEqual(self.action(pk, 'approve', client_request_id='notice-rollback').data['code'], 0)
                    raise RuntimeError('rollback fixture')
            row = WithdrawRequest.objects.get(pk=pk); wallet = get_wallet(account=self.account)
            self.assertEqual((row.status, wallet.balance, wallet.frozen_amount), ('STORE_APPROVED', 80000, 20000))
            self.assertEqual(Message.objects.filter(recipient_account=self.account).count(), before)

    def test_legacy_one_step_store_payout_request_is_rejected(self):
        pk = self.apply()
        claim = self.s.post(f'/api/admin/withdrawals/{pk}/claim/').data['data']
        result = self.s.post(f'/api/admin/withdrawals/{pk}/approve/', {
            'payout_reference':'OLD-CLIENT-PAYOUT', 'expected_claimed_at':claim['claimed_at'],
        }, format='json')
        self.assertEqual(result.data['code'], 400)
        with store_context(self.second):
            row = WithdrawRequest.objects.get(pk=pk); wallet = get_wallet(account=self.account)
            self.assertEqual((row.status, wallet.frozen_amount, row.transaction.status), ('PENDING', 20000, 'PENDING'))

    @skipUnless(os.environ.get('PILOT_ORDINARY_SETTLEMENT_FORMAL') == '1',
                'License控制库故障边界/多店隔离/平台财务提现/门店上下文路由属正式契约深水区（18-盘点 License控制库/多店隔离/平台财务待联调）；最终联调启用')
    def test_reused_batch_reference_requires_explicit_acknowledgement(self):
        for suffix in ('one', 'two'):
            pk = self.apply('request-' + suffix); self.initial(pk)
            self.assertEqual(self.action(pk, 'approve', client_request_id='approve-' + suffix).data['code'], 0)
            payload = {'client_request_id':'paid-' + suffix, 'payout_reference':'QA-SHARED-BATCH',
                       'paid_amount_fen':19000, 'paid_at':timezone.now().isoformat()}
            result = self.action(pk, 'paid', **payload)
            if suffix == 'two':
                self.assertEqual(result.data['errorCode'], 'DUPLICATE_PAYOUT_REFERENCE')
                with store_context(self.second):
                    self.assertEqual(WithdrawRequest.objects.get(pk=pk).status, 'PLATFORM_APPROVED')
                result = self.action(pk, 'paid', **payload, acknowledge_duplicate_reference=True)
            self.assertEqual(result.data['code'], 0, result.data)


@override_settings(ALLOWED_HOSTS=['*'], LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False,
                   PLATFORM_IDENTITY_ENABLED=True, WITHDRAWAL_NOTICE_RECOVERY_ENABLED=True)
class PlatformWithdrawalCommitRecoveryTest(TransactionTestCase):
    databases = {'default', 'store_b'}
    apply = PlatformWithdrawalWorkflowTest.apply
    initial = PlatformWithdrawalWorkflowTest.initial
    action = PlatformWithdrawalWorkflowTest.action

    def setUp(self):
        PlatformWithdrawalWorkflowTest.setUp(self)

    def lose_commit_confirmation(self, operation):
        store_db = connections[self.second.database_alias]
        commit = store_db._commit

        def lose_confirmation():
            commit()
            raise OperationalError('isolated confirmation loss after commit')

        with patch.object(store_db, '_commit', side_effect=lose_confirmation):
            return operation()

    def test_owner_submit_and_cancel_replay_after_commit_confirmation_is_lost(self):
        apply_path = '/api/wallet/withdraw/'
        apply_payload = {'client_request_id': 'owner-apply-commit-retry', 'amount': 20000,
                         'payee_method': 'WECHAT', 'payee_account': 'qa-only', 'payee_name': '隔离测试'}

        def submit(payload):
            return self.p.post(apply_path, payload, format='json')

        unavailable = self.lose_commit_confirmation(lambda: submit(apply_payload))
        self.assertEqual(unavailable.status_code, 503, unavailable.data)
        self.assertEqual(unavailable.data['errorCode'], 'WITHDRAWAL_UNAVAILABLE')
        self.assertNotIn('fundResult', unavailable.data)
        with store_context(self.second):
            row = WithdrawRequest.objects.select_related('transaction').get(account=self.account)
            wallet = get_wallet(account=self.account)
            self.assertEqual((wallet.balance, wallet.frozen_amount, row.status, row.transaction.status),
                             (80000, 20000, 'PENDING', 'PENDING'))
        applied = submit(apply_payload).data
        self.assertEqual(applied['errorCode'], 'FUND_ALREADY_PROCESSED')
        self.assertEqual(applied['fundResult']['data']['request']['id'], row.pk)
        self.assertEqual(submit({**apply_payload, 'amount': 19000}).data['errorCode'], 'REQUEST_ID_CONFLICT')

        cancel_path = f'{apply_path}{row.pk}/cancel/'
        cancel_payload = {'client_request_id': 'owner-cancel-commit-retry'}

        def cancel():
            return self.p.post(cancel_path, cancel_payload, format='json')

        unavailable = self.lose_commit_confirmation(cancel)
        self.assertEqual(unavailable.status_code, 503, unavailable.data)
        self.assertEqual(unavailable.data['errorCode'], 'WITHDRAWAL_UNAVAILABLE')
        cancelled = cancel().data
        self.assertEqual(cancelled['errorCode'], 'FUND_ALREADY_PROCESSED')
        self.assertEqual(cancelled['fundResult']['data'], {'id': row.pk, 'status': 'CANCELLED', 'balance': 100000})
        with store_context(self.second):
            row.refresh_from_db()
            wallet.refresh_from_db()
            release = WithdrawalRelease.objects.get(withdrawal=row)
            self.assertEqual((wallet.balance, wallet.frozen_amount, row.status, row.transaction.status),
                             (100000, 0, 'CANCELLED', 'FAILED'))
            self.assertEqual((release.amount, release.original_transaction_id), (20000, row.transaction_id))
            self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type=Transaction.TxType.WITHDRAW).count(), 1)
            self.assertEqual(IdempotencyKey.objects.filter(account=self.account, scope__in=('withdraw', 'withdraw.cancel')).count(), 2)
            titles = Message.objects.filter(recipient_account=self.account,
                action_url=f'/pages/wallet/index?withdraw_id={row.pk}').values_list('title', flat=True)
            self.assertCountEqual(titles, ('提现申请已提交', '提现申请已取消'))

    def test_owner_withdrawal_retries_only_with_an_original_receipt_key(self):
        def disconnect_on_read(execute, sql, params, many, context):
            if sql.lstrip().upper().startswith('SELECT') and 'wallet_idempotencykey' in sql.lower():
                raise InterfaceError('isolated withdrawal receipt lookup interrupted')
            return execute(sql, params, many, context)

        payload = {'amount': 20000, 'payee_method': 'WECHAT', 'payee_account': 'qa-only', 'payee_name': '隔离测试'}
        with connections[self.second.database_alias].execute_wrapper(disconnect_on_read):
            unavailable = self.p.post('/api/wallet/withdraw/', {**payload, 'client_request_id': 'owner-original-key'},
                                      format='json')
        self.assertEqual(unavailable.status_code, 503, unavailable.data)
        self.assertIn('原操作编号', unavailable.data['msg'])
        with patch('wallet.withdraw_rules.lock_withdraw_rules', side_effect=InterfaceError('isolated disconnect')):
            unavailable = self.p.post('/api/wallet/withdraw/', payload, format='json')
        self.assertEqual(unavailable.status_code, 503, unavailable.data)
        self.assertIn('请先核对提现记录', unavailable.data['msg'])
        self.assertNotIn('原操作编号', unavailable.data['msg'])
        with store_context(self.second):
            self.assertFalse(WithdrawRequest.objects.filter(account=self.account).exists())
            wallet = get_wallet(account=self.account)
            self.assertEqual((wallet.balance, wallet.frozen_amount), (100000, 0))

    def test_unpaid_rejection_replays_after_commit_confirmation_is_lost(self):
        from stores.models import PlatformWithdrawalAuditReceipt

        pk = self.apply()
        self.initial(pk)
        key = 'reject-commit-retry'
        payload = {'client_request_id': key, 'reason': '已核实未打款', 'confirmed_unpaid': True}
        unavailable = self.lose_commit_confirmation(lambda: self.action(pk, 'reject', **payload))
        self.assertEqual(unavailable.status_code, 503, unavailable.data)
        self.assertEqual(unavailable.data['errorCode'], 'WITHDRAWAL_UNAVAILABLE')
        self.assertFalse(PlatformWithdrawalAuditReceipt.objects.filter(store=self.second).exists())
        with store_context(self.second):
            event = WithdrawalPlatformEvent.objects.get(withdrawal_id=pk, request_id=key)
            release = WithdrawalRelease.objects.get(withdrawal_id=pk)
            self.assertEqual((release.balance_before, release.balance_after, release.frozen_before,
                              release.frozen_after, release.amount), (80000, 100000, 20000, 0, 20000))

        replay = self.action(pk, 'reject', **payload)
        self.assertEqual(replay.data['data'], {'id': pk, 'status': 'REJECTED', 'replayed': True,
                                               'audit_status': 'RECORDED'})
        self.assertTrue(PlatformWithdrawalAuditReceipt.objects.filter(store=self.second,
                                                                    tenant_event_id=event.pk).exists())
        with store_context(self.second):
            row = WithdrawRequest.objects.select_related('transaction').get(pk=pk)
            wallet = get_wallet(account=self.account)
            self.assertEqual((row.transaction_id, row.transaction.status, wallet.balance, wallet.frozen_amount),
                             (release.original_transaction_id, 'FAILED', 100000, 0))
            self.assertEqual(WithdrawalRelease.objects.get(withdrawal=row).pk, release.pk)
            self.assertEqual(WithdrawalPlatformEvent.objects.filter(withdrawal=row).count(), 1)
            self.assertEqual(Message.objects.filter(recipient_account=self.account, title='提现审核未通过',
                action_url=f'/pages/wallet/index?withdraw_id={pk}').count(), 1)

    def test_closure_preflight_keeps_unknown_payout_frozen_after_original_request_retry(self):
        from club_accounts.models import ClubAccount
        from engagement.models import MemberProfile
        from stores.closure_clock import CLOCK_SOURCE, ControlClockEvidence
        from stores.models import PlatformAuditEvent, PlatformWithdrawalAuditReceipt
        from wallet.models import Wallet

        pk = self.apply('closure-withdraw-apply')
        self.initial(pk)
        approved = self.action(pk, 'approve', client_request_id='closure-withdraw-approved')
        self.assertEqual(approved.data['data']['status'], 'PLATFORM_APPROVED')

        store = self.second
        with store_context(store):
            boss = ClubAccount.objects.create_account(
                username='closure-withdraw-zero-balance', account_type='BOSS', account_no='PILOT809110',
            )
            Wallet.objects.create(account=boss)
            MemberProfile.objects.create(account=boss, points_balance=0)

        operator = PlatformAccount.objects.create(
            username='closure-withdraw-operator', phone='13800009811', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=operator, role='SUPER_ADMIN', scope_slug=store.slug)
        token, _ = issue_tokens(operator, 'SMS', operator.phone)
        manager = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        closure = f'/api/admin/platform/store-management/{store.pk}/closure'
        preflight = f'{closure}/settlement-readiness'
        payload = {'client_request_id': 'closure-withdraw-unknown', 'reason': '隔离测试打款结果待核'}

        def snapshot():
            response = self.f.get(preflight)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response['Cache-Control'], 'no-store')
            data = response.data['data']
            self.assertFalse(data['can_finalize'])
            self.assertEqual(data['funds']['status'], 'CLEAR')
            self.assertIn('BUSINESS_OBLIGATIONS', data['blocking_reasons'])
            self.assertIn({'code': 'WITHDRAWALS', 'count': 1}, data['obligations']['metrics'])
            self.assertIn({'code': 'WITHDRAWALS_IN_FLIGHT', 'resource': 'withdrawal', 'reference': f'withdrawal:{pk}'},
                          data['obligations']['blockers'])
            for private_value in ('qa-only', '测试收款人', payload['client_request_id'], payload['reason']):
                self.assertNotIn(private_value, str(data))
            return data['snapshot_sha256']

        started_at = timezone.now()
        with patch('stores.closure.read_control_clock') as clock:
            clock.return_value = ControlClockEvidence(started_at, CLOCK_SOURCE, 'sqlite-test:closure-withdraw')
            notice = manager.post(closure, {
                'reason_category': 'OPERATOR_REQUEST', 'reason': '隔离闭店公示',
                'client_request_id': 'closure-withdraw-notice',
            }, format='json')
            self.assertEqual(notice.status_code, 201, notice.data)
            clock.return_value = ControlClockEvidence(started_at + timedelta(days=30), CLOCK_SOURCE,
                                                      'sqlite-test:closure-withdraw')
            expired = manager.post(f'{closure}/confirm-expiry', {
                'reason': '隔离公示期届满', 'client_request_id': 'closure-withdraw-expiry',
            }, format='json')
            self.assertEqual(expired.status_code, 201, expired.data)
            before = snapshot()

            unavailable = self.lose_commit_confirmation(lambda: self.action(pk, 'mark-unknown', **payload))
            self.assertEqual((unavailable.status_code, unavailable.data['errorCode']), (503, 'WITHDRAWAL_UNAVAILABLE'))
            with store_context(store):
                event = WithdrawalPlatformEvent.objects.get(withdrawal_id=pk, request_id=payload['client_request_id'])
                self.assertEqual((event.from_status, event.to_status), ('PLATFORM_APPROVED', 'PAYMENT_UNKNOWN'))
            receipt = PlatformWithdrawalAuditReceipt.objects.filter(store=store, tenant_event_id=event.pk)
            after = snapshot()
            self.assertNotEqual(before, after)
            self.assertFalse(receipt.exists())

            replayed = self.action(pk, 'mark-unknown', **payload)
            self.assertEqual(replayed.data['data'], {
                'id': pk, 'status': 'PAYMENT_UNKNOWN', 'replayed': True, 'audit_status': 'RECORDED',
            })
            self.assertEqual(receipt.get().audit.account_id, self.finance.pk)
            conflict = self.action(pk, 'mark-unknown', **{**payload, 'reason': '不同待核原因'})
            self.assertEqual((conflict.status_code, conflict.data['errorCode']), (409, 'REQUEST_ID_CONFLICT'))
            other_closure = f'/api/admin/platform/store-management/{self.first.pk}/closure/settlement-readiness'
            self.assertEqual(self.f.get(other_closure).status_code, 403)
            self.assertEqual(snapshot(), after)
            self.assertEqual(self.p.get('/api/stores/closure/').data['data']['status'], 'SETTLEMENT_PENDING')

        store.refresh_from_db()
        self.assertEqual(store.status, Store.Status.ACTIVE)
        self.assertEqual(PlatformAuditEvent.objects.filter(
            action='withdraw.mark-unknown', target_store_slug=store.slug, target_id=str(pk),
        ).count(), 1)
        with store_context(store):
            row = WithdrawRequest.objects.select_related('transaction__wallet').get(pk=pk)
            wallet = row.transaction.wallet
            self.assertEqual((row.status, row.transaction.status, wallet.balance, wallet.frozen_amount),
                             ('PAYMENT_UNKNOWN', 'PENDING', 80000, 20000))
            self.assertIsNone(row.paid_at)
            self.assertFalse(WithdrawalRelease.objects.filter(withdrawal_id=pk).exists())
            self.assertEqual(WithdrawalPlatformEvent.objects.filter(withdrawal_id=pk, action='mark-unknown').count(), 1)
