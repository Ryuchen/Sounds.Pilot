"""Run the original add-on decision read across the real account lifecycle."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from queue import Queue
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount
from common.mysql_test_support import require_disposable_mysql
from engagement.confirmation import process_order
from engagement.models import RetirementAudit
from orders import addon_refund
from orders.models import GameCategory, Order, OrderAddonPayment, OrderAddonRefund, ServiceAddonConfiguration, ServiceAddonPriceOption
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_service
from stores.context import store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from wallet.models import ProviderReport, Transaction, Wallet
from common.test_pk_alignment import align_store_pks_case


@dataclass
class Sample:
    store: Store
    host: str
    boss: ClubAccount
    provider: ClubAccount
    staff: APIClient
    refund: OrderAddonRefund
    decision_path: str
    staff_receipt_path: str
    settled_at: datetime


@override_settings(
    ORDINARY_SERVICE_FUNDING_ENABLED=True, RECEIPT_USAGE_LEDGER_ENABLED=True,
    BOSS_FUNDING_SELECTION_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
    ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True,
    LEGACY_FORCE_AUTH_COMPAT=False, PROVIDER_WECHAT_GATE_ENABLED=False, LOGIN_OTP_REQUIRED=False,
    LICENSE_ACCOUNT_ADMISSION_ENABLED=False, ALLOWED_HOSTS=['*'], PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=False,
    ADDON_PAYMENT_INTERNAL_TESTING=False, ADDON_REFUND_EXECUTION_INTERNAL_TESTING=False, ADDON_SETTLEMENT_INTERNAL_TESTING=False,
    SERVICE_ORDINARY_FUNDING_TESTING=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
)
@align_store_pks_case
class AddonRefundRetirementLiveTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    if settings.ISOLATED_CONTROL_PLANE:
        databases.add('store_a')
    reset_sequences = True
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge

    @classmethod
    def setUpClass(cls):
        for alias in cls.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])
        super().setUpClass()

    def create_settled_receipt(self, store, host, amount, *, original_cycle=1):
        with store_context(store):
            self.client = APIClient(HTTP_HOST=host)
            flow.ReleaseFlowTest.setUp(self)
            buyer, provider = self.accounts[self.boss.pk], self.accounts[self.provider.pk]
            if original_cycle > 1:
                ClubAccount.objects.filter(pk__in=[buyer.pk, provider.pk]).update(business_cycle=original_cycle)
                buyer.refresh_from_db()
                provider.refresh_from_db()
            profile = self.provider.escort_profile
            profile.deposit_mode, profile.deposit_paid = 'EARNINGS', 0
            profile.save(update_fields=['deposit_mode', 'deposit_paid'])
            role = self.admin.admin_membership.roles.get()
            role.permissions += ['user:retire', 'escort:retire', 'escort:deposit_refund', 'wallet:adjust', 'support:edit']
            role.save(update_fields=['permissions'])
            game = GameCategory.objects.create(name='原加购退店核对')
            self.service.game_category = game
            self.service.save(update_fields=['game_category'])
            profile.service_items.add(self.service)
            addon = make_service(name='隔离加购', game_category=game, is_addon=True)
            config = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon, enabled=True,
                condition_mode='NONE', version=1)
            ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=1000)

            self.ok(self.recharge())
            self.login(self.boss)
            order_id = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
                'provider_id': provider.pk, 'support_contact_id': self.card.pk, 'client_request_id': 'retire-live-original'},
                format='json'))['id']
            order_url = f'/api/orders/orders/{order_id}/'
            self.login(self.provider)
            self.ok(self.client.post(order_url + 'start/', {'entry_image': flow.screenshot()}, format='multipart'))
            self.login(self.boss)
            intents = order_url + 'addons/intents/'
            for quantity in (1, 2):
                intent = self.ok(self.client.post(intents, {'addon_id': addon.pk, 'unit': 'HOUR', 'quantity': quantity,
                    'configuration_version': 1, 'provider_account_id': provider.pk, 'request_id': f'retire-live-addon-{quantity}',
                    'expected_amount': 1000 * quantity, 'gift_balance_amount': 1000 if quantity == 1 else 0,
                    'compensation_balance_amount': 0}, format='json'))
                paid = self.ok(self.client.post(f"{intents}{intent['id']}/pay/", {}, format='json'))
            payment = OrderAddonPayment.objects.get(pk=paid['payment_id'])
            self.assertEqual(payment.intent.segment.provider_business_cycle, provider.business_cycle)

            self.login(self.provider)
            self.ok(self.client.post(order_url + 'complete/', {'completion_image': flow.screenshot()}, format='multipart'))
            self.login(self.admin)
            staff = APIClient(HTTP_HOST=settings.ADMIN_STORE_HOST, **self.client._credentials)
            opened = self.ok(staff.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order_id, 'addon_payment_id': payment.pk, 'reason': '隔离原加购部分退款',
                'client_request_id': 'retire-live-case', 'affected_provider_account_ids': [provider.pk],
                'affected_segment_ids': [payment.intent.segment_id],
            }, format='json'))
            base = f'orders/{order_id}/addons/payments/{payment.pk}/refund-proposals/'
            proposal = self.ok(staff.post(f'/api/admin/{base}', {'create_only': True, 'case_id': opened['id'],
                'case_request_id': 'retire-live-case', 'request_id': 'retire-live-proposal',
                'amount_raw': amount, 'explanation': '按原付款实际返还'}, format='json'))
            path = base + f"{proposal['id']}/"
            decision_path = f'/api/orders/{path}'
            for signer in (self.boss, self.provider):
                self.login(signer)
                self.ok(self.client.post(decision_path, {'accepted': True}, format='json'))
            executed = self.ok(staff.post(f'/api/admin/{path}execute/', {}, format='json'))
            refund = OrderAddonRefund.objects.select_related('proposal', 'buyer_transaction').get(
                pk=executed['execution_receipt']['refund_id'])
            self.assertEqual((refund.amount, refund.payment_id, refund.buyer_transaction.amount), (amount, payment.pk, amount))
            self.ok(staff.post(f"/api/admin/aftersales/{opened['id']}/resolve/",
                               {'resolution': '加购原付款已返款'}, format='json'))

            self.login(self.provider)
            report = ProviderReport.objects.get(order_id=order_id, provider_account=provider)
            report_path = f'/api/wallet/reports/{report.pk}/'
            self.ok(self.client.post(report_path + 'images/', {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
            self.ok(self.client.post(report_path + 'submit/', {}, format='json'))
            self.ok(staff.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            report.refresh_from_db()
            with flow.settlement_time(report.submitted_at + timedelta(hours=73)):
                self.assertTrue(process_order(order_id))
            order = Order.objects.get(pk=order_id)
            self.assertIsNotNone(order.settled_at)
            self.assertEqual(order.business_cycle, buyer.business_cycle)
            self.assertTrue(payment.settlements.exists())
            return Sample(store, host, buyer, provider, staff, refund, decision_path,
                          f'/api/admin/{path}execution-receipt/', order.settled_at)

    def password_session(self, host, account, audience):
        browser = APIClient(HTTP_HOST=host)
        credentials = {'audience': audience, 'username': account.username, 'password': 'isolated-addon-cycle-password'}
        sent = []
        path = '/api/users/password-login/'
        with patch('users.password_login.send_verification_code', side_effect=lambda phone, code: sent.append(code)):
            challenge = self.ok(browser.post(path, credentials, format='json'))
            self.assertTrue(challenge['requiresSms'])
            self.assertEqual(len(sent), 1)
            session = self.ok(browser.post(path, {**credentials, 'smsChallenge': challenge['smsChallenge'],
                                                  'smsCode': sent[0]}, format='json'))
        browser.credentials(HTTP_AUTHORIZATION='Bearer ' + session['token'])
        claim = AccessToken(session['token'])
        self.assertEqual((claim['account_id'], claim['account_type']), (account.pk, account.account_type))
        return browser, claim

    def prepare_account(self, sample, account, number, *, close_balance=False):
        with store_context(sample.store):
            account.phone, account.is_phone_verified = number, True
            account.set_password('isolated-addon-cycle-password')
            account.save(update_fields=['phone', 'is_phone_verified', 'password'])
            if not close_balance:
                return
            if account.account_type == 'PROVIDER':
                profile = account.escort_profile
                profile.refresh_from_db()
                if profile.deposit_paid:
                    path = f'/api/admin/escorts/{profile.pk}/deposit-refund/'
                    preview = self.ok(sample.staff.get(path))
                    self.assertTrue(preview['can_refund'], preview)
                    self.ok(sample.staff.post(path, {'amount': profile.deposit_paid, 'reason': '隔离历史押金结清',
                        'client_request_id': 'addon-live-deposit-refund'}, format='json'))
            wallet = Wallet.objects.get(account=account)
            self.assertEqual(wallet.frozen_amount, 0)
            if wallet.balance:
                self.ok(sample.staff.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {'amount': -wallet.balance,
                    'remark': '隔离样本结清余额', 'client_request_id': 'addon-live-clear', 'coin_units_per_coin': wallet.coin_units_per_coin},
                    format='json'))
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, 0)

    def retire(self, sample, account, audience):
        path = (f'/api/admin/users/{account.pk}/' if audience == 'boss'
                else f'/api/admin/providers/{account.pk}/retirement/')
        preview = self.ok(sample.staff.get(path + 'retire-preview/' if audience == 'boss' else path))
        self.assertTrue(preview['can_retire'], preview['facts']['blocking_reasons'])
        self.assertEqual((preview['facts']['wallet_balance'], preview['facts']['wallet_frozen']), (0, 0))
        data = {'reason': '隔离加购原决定核对', 'confirm': True, 'confirmation_token': preview['confirmation_token']}
        if audience == 'provider':
            data['client_request_id'] = 'addon-live-provider-retirement'
        result = self.ok(sample.staff.post(path + 'retire/' if audience == 'boss' else path, data, format='json'))
        return result['business_cycle']

    def ledger(self, store):
        with store_context(store):
            return (
                list(Wallet.objects.order_by('pk').values_list('pk', 'balance', 'frozen_amount')),
                list(Transaction.objects.order_by('pk').values_list('pk', 'wallet_id', 'tx_type', 'amount',
                                                                    'balance_before', 'balance_after')),
                list(OrderAddonPayment.objects.order_by('pk').values_list('pk', 'buyer_transaction_id')),
                list(OrderAddonRefund.objects.order_by('pk').values_list('pk', 'payment_id', 'buyer_transaction_id', 'amount')),
            )

    def read_only(self, sample, client, path):
        with CaptureQueriesContext(connections[sample.store.database_alias]) as queries:
            response = client.get(path)
        self.assertFalse([row['sql'] for row in queries if row['sql'].split()[0].upper() in
                          {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}])
        return response

    def exercise(self, audience):
        store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪', 'database_alias': 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default',
            'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
        })
        other_store = xinan_store()
        left = self.create_settled_receipt(store, 'sl.esports.club', 500)
        right = self.create_settled_receipt(other_store, 'xa.esports.club', 600, original_cycle=2)
        self.assertEqual((left.decision_path, left.refund.proposal.case_id), (right.decision_path, right.refund.proposal.case_id))
        account = left.boss if audience == 'boss' else left.provider
        other_account = right.boss if audience == 'boss' else right.provider
        self.assertEqual(account.pk, other_account.pk)
        check_at = max(left.settled_at, right.settled_at) + timedelta(days=8)
        self.enterContext(patch('django.utils.timezone.now', return_value=check_at))
        if audience == 'provider':
            self.enterContext(override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, PROVIDER_RETIREMENT_ENABLED=True))
        self.prepare_account(left, account, '13800001234', close_balance=True)
        self.prepare_account(right, other_account, '13800001234')

        old, old_claim = self.password_session(left.host, account, audience)
        other_reader, _ = self.password_session(right.host, other_account, audience)
        original = self.ok(self.read_only(left, old, left.decision_path))
        self.assertEqual((original['payment_id'], original['case_id'], original['amount_raw'], original['refund_executed']),
                         (left.refund.payment_id, left.refund.proposal.case_id, 500, True))
        self.assertEqual([row['accepted'] for row in original['decisions']
                          if row['account_id'] == account.pk and row['role'] == account.account_type], [True])
        order_list = f'/api/orders/orders/{left.refund.order_id}/addons/refund-proposals/'
        payment_list = left.decision_path.rsplit('/', 2)[0] + '/'
        list_paths = (order_list, payment_list)
        summary = [{'payment_id': left.refund.payment_id, 'proposal_id': left.refund.proposal_id,
                    'status': 'ACCEPTED', 'my_accepted': True}]
        original_reads = {left.decision_path: original, order_list: summary, payment_list: [original]}
        for path in list_paths:
            self.assertEqual(self.ok(self.read_only(left, old, path)), original_reads[path])
        staff_result = self.ok(self.read_only(left, left.staff, left.staff_receipt_path))
        before = (self.ledger(store), self.ledger(other_store))
        ready = Queue()
        resume = Event()
        read_response = addon_refund._proposal_read_response

        def hold(account, data):
            self.assertFalse(connections[store.database_alias].in_atomic_block)
            ready.put(data)
            self.assertTrue(resume.wait(20), 'Lifecycle did not complete before returning the original decision')
            return read_response(account, data)

        def inflight(path):
            reader = APIClient(HTTP_HOST=left.host, **old._credentials)
            try:
                return self.read_only(left, reader, path)
            finally:
                connections.close_all()

        original_cycle = account.business_cycle
        with patch.object(addon_refund, '_proposal_read_response', hold), ThreadPoolExecutor(max_workers=3) as pool:
            pending = {path: pool.submit(inflight, path) for path in original_reads}
            try:
                self.assertCountEqual([ready.get(timeout=10) for _ in pending], list(original_reads.values()))
                self.assertEqual(self.retire(left, account, audience), original_cycle + 1)
                with store_context(store):
                    account.refresh_from_db()
                    audit = RetirementAudit.objects.get(account=account, business_cycle=original_cycle)
                self.assertEqual((account.business_cycle, account.license_membership_active), (original_cycle + 1, False))
                after_retire = self.read_only(left, old, left.decision_path)
                self.assertEqual(after_retire.status_code, 401, after_retire.data)
                for path in list_paths:
                    denied = self.read_only(left, old, path)
                    self.assertEqual(denied.status_code, 401, denied.data)
                with patch('django.utils.timezone.now', return_value=check_at + timedelta(seconds=61)):
                    new, new_claim = self.password_session(left.host, account, audience)
                with store_context(store):
                    account.refresh_from_db()
                current_cycle = original_cycle + (1 if audience == 'boss' else 2)
                self.assertEqual((account.business_cycle, account.license_membership_active), (current_cycle, True))
                self.assertEqual((old_claim['business_cycle'], new_claim['business_cycle']), (original_cycle, current_cycle))
            finally:
                resume.set()
            late = {path: future.result(timeout=10) for path, future in pending.items()}

        for response in late.values():
            self.assertEqual(response.status_code, 403, response.data)
            self.assertNotIn('data', response.json())
        after_resume = self.read_only(left, old, left.decision_path)
        self.assertEqual(after_resume.status_code, 401, after_resume.data)
        fresh = self.read_only(left, new, left.decision_path)
        other = self.read_only(right, other_reader, right.decision_path)
        self.assertEqual((other.status_code, other['X-Store-Slug']), (200, other_store.slug))
        self.assertEqual((other.data['data']['payment_id'], other.data['data']['amount_raw']), (right.refund.payment_id, 600))
        wrong_host = APIClient(HTTP_HOST=right.host, **new._credentials)
        for path, expected in zip(list_paths, (summary, [other.data['data']]), strict=True):
            old_read = self.read_only(left, old, path)
            self.assertEqual(old_read.status_code, 401, old_read.data)
            current = self.read_only(left, new, path)
            self.assertEqual((current.status_code, current.json()), (200, {'code': 0, 'data': []}))
            local = self.read_only(right, other_reader, path)
            self.assertEqual((local['X-Store-Slug'], self.ok(local)), (other_store.slug, expected))
            crossed = self.read_only(right, wrong_host, path)
            self.assertEqual(crossed.status_code, 401, crossed.data)
        self.assertEqual(self.ok(self.read_only(left, left.staff, left.staff_receipt_path)), staff_result)
        self.assertEqual((self.ledger(store), self.ledger(other_store)), before)
        print(f'{audience} order={left.refund.order_id} payment={left.refund.payment_id} '
              f'case={left.refund.proposal.case_id} proposal={left.refund.proposal_id} refund={left.refund.pk} '
              f'credit={left.refund.buyer_transaction_id} audit={audit.pk} '
              f'cycles={original_cycle}->{original_cycle + 1}->{current_cycle} '
              f'inflight={late[left.decision_path].status_code} old_after_retire={after_retire.status_code} '
              f'old_after_rejoin={after_resume.status_code} new={fresh.status_code} other={other.status_code} '
              f'list_inflight={[late[path].status_code for path in list_paths]} list_new=200_empty '
              f'list_xinan_cycle={other_account.business_cycle} wallet_rows_unchanged={True}', flush=True)
        self.assertEqual(fresh.status_code, 404, fresh.data)
        self.assertEqual(fresh.json(), {'code': 404, 'errorCode': 'NOT_FOUND', 'msg': '方案不存在'})

    def test_boss_original_decision_during_real_retirement_and_rejoin(self):
        self.exercise('boss')

    @skipUnless(connections['default'].vendor == 'mysql', 'Requires registered MySQL provider lifecycle locks')
    def test_provider_original_decision_during_real_retirement_and_rejoin(self):
        self.exercise('provider')
