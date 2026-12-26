"""Exercise points checkout and settlement against an actual isolated recharge."""
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.points_redemption_config import save_points_terms
from engagement.services import change_points
from orders.tests import test_points_checkout_integration as integration
from orders.tests import test_points_redemption_preview as quote_fixture
from orders.tests.factories import fail_receipt_event, configure_delta_grab, make_console_user, make_provider
from stores.context import store_context
from stores import test_platform_pass_repayment as platform_tests
from wallet.models import RechargeRecord, Transaction
from wallet.services import get_wallet
from engagement.models import PointLedger
from orders.models import Order, OrderPointsRefund, OrderRefund



POINTS_RECHARGE_SETTINGS = dict(
    ALLOWED_HOSTS=['*'], PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
    POINTS_REDEMPTION_PREVIEW_ENABLED=True, DISCOUNT_OPTIONS_PREVIEW_ENABLED=True,
    DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True, POINTS_USAGE_SWITCHES_ENABLED=True,
    SERVICE_ORDER_POINTS_RECEIPT_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
    SERVICE_POINTS_CHECKOUT_TESTING=True, SERVICE_POINTS_ASSIGN_TESTING=True,
    SERVICE_POINTS_REPORT_TESTING=True, SERVICE_POINTS_FUNDING_TESTING=True,
    SERVICE_POINTS_SETTLEMENT_TESTING=True, ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    REQUIRE_ORDER_EVIDENCE_IMAGES=True, LEGACY_FORCE_AUTH_COMPAT=False,
    REQUIRE_RECHARGE_PROOF=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
    CELERY_TASK_ALWAYS_EAGER=False,
)


class PointsRechargeFixture(TestCase):
    databases = {'default', 'store_b'} if 'store_b' in settings.DATABASES else {'default'}
    if settings.ISOLATED_CONTROL_PLANE:
        databases = databases | {'store_a'}
    admin_host = 'admin.esports.club'
    payload = quote_fixture.PointsServiceQuoteTest.payload
    quoted_payload = integration.PointsCheckoutIntegrationTests.quoted_payload
    fund = integration.PointsFundingPlatformRecoveryTests.fund
    verify = integration.PointsFundingPlatformRecoveryTests.verify

    def setUp(self, *, recharge_gift=0, commission_rate=None):
        platform_tests.PlatformPassRepaymentTests.setUp(self)
        self.platform_client = self.client
        self.create_paid_order(recharge_gift=recharge_gift, commission_rate=commission_rate)
        self.client = self.platform_client
        registered = platform_tests.PlatformPassRepaymentTests.post(self, 'xinan')
        self.assertEqual(registered.status_code, 200, registered.data)
        self.claim = registered.data['data']['claim_id']
        self.receipt_id = registered.data['data']['receipt_id']
        self.url = f'/api/admin/platform/pass-refund-repayments/xinan/{self.claim}/points-allocation'
        from uuid import uuid4
        self.action_data = {'request_id': str(uuid4()), 'order_id': self.order.pk, 'amount': 300}

    def create_paid_order(self, *, recharge_gift=0, commission_rate=None, auto_grab=False, team_grab=False,
                          wallet_cutover=False, native_price=8000, native_point_value=2000, native_coupon_discount=0,
                          expect_principal_shortfall=False, cash_deposit=0):
        with store_context(self.second):
            quote_fixture.PointsServiceQuoteTest.setUp(self)
            # The shared quote fixture sets a balance directly. Replace it with
            # a real, isolated staff recharge before any order is submitted.
            self.wallet.balance = 0
            self.wallet.save(update_fields=['balance'])
            if recharge_gift:
                from engagement.models import RechargePackage
                RechargePackage.objects.create(amount=8000, gift_amount=recharge_gift, active=True)
            if commission_rate is not None:
                self.service.commission_override = True
                self.service.commission_rate = commission_rate
                self.service.save(update_fields=['commission_override', 'commission_rate'])
            self.profile.points_balance = 0
            self.profile.save(update_fields=['points_balance'])
            change_points(self.profile, 15000, 'isolated-points-closure:award',
                          'TEST_AWARD', '隔离测试积分')
            staff = make_console_user(['wallet:recharge'])
            staff_account = get_or_create_account_for_legacy_user(staff)
            staff.admin_membership.account = staff_account
            staff.admin_membership.save(update_fields=['account'])
            admin = APIClient(HTTP_HOST=self.admin_host,
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(staff_account)[0])
            recharges = (3000, 5000) if wallet_cutover else (8000,)
            for position, amount in enumerate(recharges, start=1):
                key = f'isolated-points-closure-{position}'
                quote = admin.get('/api/admin/wallets/recharge-quote/', {'amount': amount})
                self.assertEqual(quote.status_code, 200, quote.data)
                result = admin.post('/api/admin/wallets/recharge/', {
                    'account_id': self.account.pk, 'amount': amount, 'gift_amount': recharge_gift,
                    'trade_no': key, 'client_request_id': key, 'bonus_version': quote.data['data']['version'],
                }, format='json')
                self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(RechargeRecord.objects.filter(account=self.account).count(), len(recharges))
            self.assertEqual(Transaction.objects.filter(wallet=self.wallet, tx_type='TOPUP').count(), len(recharges))
            self.client = APIClient(HTTP_HOST='xa.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.account)[0])
            save_points_terms(group_point_hundredths=10000, group_coin_units=native_point_value,
                              max_ratio_basis_points=5000, version=1, audit=lambda *_: None)
            provider = (make_provider(deposit_mode='CASH', deposit_required=cash_deposit, deposit_paid=0)
                        if cash_deposit else make_provider(deposit_mode='EARNINGS'))
            provider_account = get_or_create_account_for_legacy_user(provider)
            provider.escort_profile.account = provider_account
            provider.escort_profile.save(update_fields=['account'])
            get_wallet(account=provider_account, user=provider)
            if cash_deposit:
                deposit_admin = self.native_points_staff('escort:deposit_topup')
                received = deposit_admin.post(f'/api/admin/escorts/{provider.escort_profile.pk}/deposit-topups/', {
                    'amount': cash_deposit, 'reason': '隔离测试。现金押金原收据', 'reference': 'NATIVE-ADDON-DEP',
                    'client_request_id': 'native-points-addon-cash-deposit',
                }, format='multipart')
                self.assertEqual(received.data['code'], 0, received.data)
            if auto_grab:
                from console.grab_config import save_grab_window
                from orders.grab_config import current_rules
                configure_delta_grab(self.service)
                save_grab_window(60, current_rules()['version'], lambda *_: None)
                if team_grab:
                    self.service.fulfillment_provider_count = 2
                    self.service.save(update_fields=['fulfillment_provider_count'])
            if wallet_cutover:
                self.account.boss_type = None
                self.account.save(update_fields=['boss_type'])
                self.service.price = native_price
                self.service.save(update_fields=['price'])
                if native_coupon_discount:
                    from coupons.models import Coupon, UserCoupon
                    coupon = Coupon.objects.create(name='原价积分单测试券', discount_type=Coupon.DiscountType.DIRECT,
                                                   amount=native_coupon_discount)
                    self.native_coupon = UserCoupon.objects.create(account=self.account, coupon=coupon)
                options = self.client.post('/api/orders/discount-options-preview/',
                    {'service_id': self.service.pk}, format='json')
                self.assertEqual(options.data['code'], 0, options.data)
                checkout = {'service_id': self.service.pk, 'preview_points_hundredths': 15000,
                    'client_request_id': 'native-points-payment',
                    'discount_selection_token': options.data['data']['options'][0]['selection_token']}
            else:
                checkout = self.payload()
            payload = {**checkout, 'dispatch_mode': 'BOSS_SELECT', 'dispatch_route': 'PUBLIC',
                       'provider_ids': [provider_account.pk]}
            if auto_grab:
                payload['dispatch_mode'] = 'AUTO_GRAB'
                payload.pop('provider_ids')
            if recharge_gift:
                payload['gift_balance_amount'] = recharge_gift
            if wallet_cutover:
                from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
                self.assertTrue(pause_wallet_writes('native-points-payment-fixture'))
                self.assertTrue(convert_live_wallets(pause_request_id='native-points-payment-fixture')['changed'])
                self.assertTrue(resume_wallet_writes('native-points-payment-fixture', expected_coin_units=100))
                payload['coin_units_per_coin'] = 100
            quote = self.client.post('/api/orders/quote/', payload, format='json')
            if expect_principal_shortfall:
                self.assertEqual(quote.status_code, 409, quote.data)
                self.assertIn('实付本金不足', quote.data['msg'])
                self.assertFalse(Order.objects.filter(customer_account=self.account).exists())
                self.assertFalse(Transaction.objects.filter(wallet=self.wallet, tx_type='PAY').exists())
                self.assertFalse(PointLedger.objects.filter(account=self.account, kind='ORDER_POINTS_REDEEM').exists())
                return
            self.assertEqual(quote.status_code, 200, quote.data)
            self.assertEqual(quote.data['code'], 0, quote.data)
            token = quote.data['data']['points_preview']['checkout_test_token']
            create_data = {key: value for key, value in payload.items() if key != 'preview_points_hundredths'}
            if wallet_cutover:
                self.assertEqual(quote.data['data']['coin_units_per_coin'], 100)
                preview = quote.data['data']['points_preview']
                self.assertEqual((preview['discount_units'], preview['estimated_payable_units'],
                                  preview['coin_units_per_coin']), (native_point_value * 10,
                                      (native_price - native_coupon_discount - native_point_value) * 10, 100))
                create_data['expected_amount'] = quote.data['data']['amount']
            create_data['points_checkout_test_token'] = token
            created = self.client.post('/api/orders/create/', create_data, format='json')
            self.assertEqual(created.data['code'], 0, created.data)
            if wallet_cutover:
                self.native_create_data = create_data
                self.assertEqual(created.data['data']['points_payment'], {'state': 'CONFIRMED', 'points_hundredths': 10000,
                    'discount_units': native_point_value * 10, 'coin_units_per_coin': 100})
                retry = self.client.post('/api/orders/create/', create_data, format='json')
                self.assertEqual(retry.data.get('errorCode'), 'FUND_ALREADY_PROCESSED', retry.data)
                self.assertEqual(retry.data['fundResult'], created.data)
            self.order = Order.objects.get(pk=created.data['data']['id'])
            if auto_grab:
                self.assertEqual(self.order.status, Order.Status.PENDING)
                self.assertFalse(self.order.providers.exists())
            else:
                self.assertEqual(self.order.status, Order.Status.GRABBED)
                self.assertTrue(self.order.providers.filter(provider_account=provider_account).exists())


@override_settings(**POINTS_RECHARGE_SETTINGS)
@skipUnless('store_b' in settings.DATABASES, 'Requires two isolated store databases')
class PointsRealRechargeClosureTest(PointsRechargeFixture):
    test_report_waits_for_full_funding_then_posts_real_income_once = (
        integration.PointsSettlementTwoStoreTests.test_report_waits_for_full_funding_then_posts_real_income_once)

    def setUp(self, **kwargs):
        # 共用折扣试算默认抽成已为 20%，本类复用的结单入账测试断言 52% 抽成，
        # 夹具建单必须显式传 52%，避免公用默认值变化改变既有断言。
        kwargs.setdefault('commission_rate', 52)
        super().setUp(**kwargs)

    @override_settings(SERVICE_POINTS_ASSIGNED_CANCEL_ENABLED=True)
    def test_staff_refund_of_unstarted_assigned_order_is_atomic_and_idempotent(self):
        with store_context(self.second):
            staff = make_console_user(['order:refund'])
            account = get_or_create_account_for_legacy_user(staff)
            staff.admin_membership.account = account
            staff.admin_membership.save(update_fields=['account'])
            admin = APIClient(HTTP_HOST='admin.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            path = f'/api/orders/orders/{self.order.pk}/refund/'
            data = {'reason': '客服协调取消', 'client_request_id': 'assigned-points-cancel-1'}
            with patch('orders.points_service_refund.change_points', side_effect=RuntimeError('模拟积分退款失败')):
                with self.assertRaises(RuntimeError):
                    admin.post(path, data, format='json')
            self.wallet.refresh_from_db(); self.profile.refresh_from_db(); self.order.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.profile.points_balance, self.order.status), (4000, 5000, 'GRABBED'))
            self.assertFalse(OrderRefund.objects.filter(order=self.order).exists())
            result = admin.post(path, data, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            self.wallet.refresh_from_db(); self.profile.refresh_from_db(); self.order.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.profile.points_balance, self.order.status), (8000, 15000, 'CANCELLED'))
            self.assertEqual(self.order.payment_status, Order.PaymentStatus.REFUNDED)
            receipt = OrderPointsRefund.objects.get(refund__order=self.order)
            self.assertEqual((receipt.coin_units, receipt.points_hundredths), (4000, 10000))
            repeated = admin.post(path, data, format='json')
            self.assertEqual(repeated.data['code'], 0, repeated.data)
            self.assertEqual(OrderRefund.objects.filter(order=self.order).count(), 1)
            self.assertEqual(PointLedger.objects.filter(order=self.order, kind='ORDER_POINTS_RETURN').count(), 1)
            PointLedger.objects.filter(pk=receipt.points_ledger_id).update(amount=1)
            damaged = admin.post(path, data, format='json')
            self.assertEqual((damaged.status_code, damaged.data['errorCode']), (400, 'REFUND_RECEIPT_REVIEW'), damaged.data)
            self.assertEqual(OrderRefund.objects.filter(order=self.order).count(), 1)

    @override_settings(SERVICE_POINTS_ASSIGNED_CANCEL_ENABLED=True,
                       RECEIPT_USAGE_LEDGER_INTERNAL_TESTING=True,
                       RECEIPT_USAGE_ALLOCATIONS_INTERNAL_TESTING=True)
    def test_unstarted_refund_releases_each_receipt_and_preserves_other_use(self):
        from uuid import uuid4

        from orders.models import OrderPointsFundingAllocation, PointsPrestartCancelFundingEvidence
        from stores.db import transaction
        from stores.models import PlatformPointsFundingOperation
        from users.models import PassRefundRepaymentReceipt
        from users.receipt_usage_ledger import initialize_empty_locked
        from users.receipt_usage_sources import verify_allocations_locked

        # Both incoming receipts are isolated bookkeeping fixtures.
        register = platform_tests.PlatformPassRepaymentTests.post
        finance_action = platform_tests.PlatformPassRepaymentTests.action
        other = register(self, 'xinan', {**self.data, 'request_id': str(uuid4()),
                                        'external_reference': 'isolated-prestart-second-receipt'})
        self.assertEqual(other.status_code, 200, other.data)
        other_claim = other.data['data']['claim_id']
        other_receipt = other.data['data']['receipt_id']
        receipts = (self.receipt_id, other_receipt)
        for claim in (self.claim, other_claim):
            result = finance_action(self, claim, 'verify', {'request_id': str(uuid4())})
            self.assertEqual(result.status_code, 200, result.data)
        with store_context(self.second), transaction.atomic():
            for receipt_id in receipts:
                initialize_empty_locked(receipt_id)
        pass_refund, _ = platform_tests.PlatformPassRepaymentTests.setup_refunds(self)
        passage = finance_action(self, self.claim, 'allocate',
            {'request_id': str(uuid4()), 'refund_id': pass_refund, 'amount': 100})
        self.assertEqual(passage.status_code, 200, passage.data)
        for claim, amount in ((self.claim, 300), (other_claim, 200)):
            allocated = finance_action(self, claim, 'points-allocation',
                {'request_id': str(uuid4()), 'order_id': self.order.pk, 'amount': amount})
            self.assertEqual(allocated.status_code, 200, allocated.data)

        def usage():
            with transaction.atomic():
                states = [verify_allocations_locked(receipt_id) for receipt_id in receipts]
                return [(state.pass_units, state.order_units, state.released_units) for state in states]

        def available():
            response = platform_tests.PlatformPassRepaymentTests.reconciliation(self)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['data']['status'], 'OK', response.data)
            return {row['receipt']['id']: row['receipt']['unallocated_amount']
                    for row in response.data['data']['claims']}

        self.assertEqual(available(), {self.receipt_id: 100, other_receipt: 300})
        queue_url = '/api/admin/platform/points-funding/xinan/orders'
        status_url = f'{queue_url}/{self.order.pk}'

        def assert_funding_status(expected):
            detail = self.platform_client.get(status_url, HTTP_AUTHORIZATION='Bearer ' + self.token)
            queue = self.platform_client.get(queue_url, {'after_id': self.order.pk - 1},
                                             HTTP_AUTHORIZATION='Bearer ' + self.token)
            self.assertEqual(queue.status_code, 200, queue.data)
            rows = [row for row in queue.data['data']['list'] if row['order_id'] == self.order.pk]
            if expected == 'REVIEW':
                self.assertEqual((detail.status_code, detail.data['errorCode']), (409, 'POINTS_FUNDING_REVIEW'))
                self.assertEqual([row['funding_status'] for row in rows], ['REVIEW'])
            else:
                self.assertEqual(detail.status_code, 200, detail.data)
                funding = detail.data['data']
                self.assertEqual((funding['required_units'], funding['allocated_units'], funding['remaining_units'],
                                  funding['fully_funded']), (0, 0, 0, True))
                self.assertEqual(rows, [])

        # Substitute the MySQL configuration prerequisite for this SQLite test.
        with (store_context(self.second),
              self.settings(SERVICE_POINTS_MYSQL_ENABLED=True, RECEIPT_USAGE_LEDGER_ENABLED=True),
              patch('orders.points_business_access.configured', return_value=True)):
            staff = make_console_user(['order:refund'])
            account = get_or_create_account_for_legacy_user(staff)
            staff.admin_membership.account = account
            staff.admin_membership.save(update_fields=['account'])
            admin = APIClient(HTTP_HOST='admin.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            order_url = f'/api/admin/orders/{self.order.pk}/'
            request = {'reason': '核对未开工后全退', 'client_request_id': 'prestart-two-receipt-refund'}
            preview = admin.get(order_url + 'refund-preview/')
            self.assertEqual(preview.data['code'], 0, preview.data)
            self.assertEqual(preview.data['data']['released_funding_units'], 500)
            self.assertEqual(usage(), [(100, 300, 0), (0, 200, 0)])

            with fail_receipt_event(self, receipt_id=other_receipt) as release_attempts:
                admin.post(order_url + 'refund/', request, format='json')
            self.assertEqual(release_attempts, list(receipts))
            self.assertEqual(usage(), [(100, 300, 0), (0, 200, 0)])
            self.assertFalse(self.order.refund_records.exists())
            self.assertFalse(PointsPrestartCancelFundingEvidence.objects.exists())
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.profile.points_balance), (4000, 5000))

            result = admin.post(order_url + 'refund/', request, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            self.assertEqual(admin.post(order_url + 'refund/', request, format='json').data['code'], 0)
            refund = self.order.refund_records.get()
            evidence = PointsPrestartCancelFundingEvidence.objects.get(points_refund__refund=refund)
            self.assertEqual(evidence.store_slug, self.second.slug)
            self.assertEqual(list(evidence.releases.order_by('allocation__receipt_id').values_list(
                'allocation__receipt_id', 'amount')), [(self.receipt_id, 300), (other_receipt, 200)])
            self.assertEqual(OrderPointsFundingAllocation.objects.filter(redemption__order=self.order).count(), 2)
            self.assertEqual(usage(), [(100, 300, 300), (0, 200, 200)])
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.profile.points_balance), (8000, 15000))
            self.assertEqual(PointLedger.objects.filter(order=self.order, kind='ORDER_POINTS_RETURN').count(), 1)
            assert_funding_status('RELEASED')
            operation = PlatformPointsFundingOperation.objects.get(claim_id=self.claim)
            PlatformPointsFundingOperation.objects.filter(pk=operation.pk).update(payload_digest='0' * 64)
            assert_funding_status('REVIEW')
            PlatformPointsFundingOperation.objects.filter(pk=operation.pk).update(payload_digest=operation.payload_digest)

        self.assertEqual(available(), {self.receipt_id: 400, other_receipt: 500})
        with store_context(self.second):
            buyer = APIClient(HTTP_HOST='xa.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.account)[0])
            with patch.object(self, 'client', buyer):
                payload = self.payload()
            payload.update(dispatch_mode='BOSS_SELECT', dispatch_route='PUBLIC',
                           provider_ids=[self.order.providers.get().provider_account_id],
                           client_request_id='prestart-reuse-after-refund')
            quote = buyer.post('/api/orders/quote/', payload, format='json')
            self.assertEqual(quote.data['code'], 0, quote.data)
            token = quote.data['data']['points_preview']['checkout_test_token']
            payload.pop('preview_points_hundredths')
            created = buyer.post('/api/orders/create/', {**payload, 'points_checkout_test_token': token}, format='json')
            self.assertEqual(created.data['code'], 0, created.data)
            new_order_id = created.data['data']['id']
        self.assertNotEqual(new_order_id, self.order.pk)
        reallocated = self.fund({'request_id': str(uuid4()), 'order_id': new_order_id, 'amount': 350})
        self.assertEqual(reallocated.status_code, 200, reallocated.data)
        self.assertEqual(available(), {self.receipt_id: 50, other_receipt: 500})
        with store_context(self.second):
            self.assertEqual(usage(), [(100, 650, 300), (0, 200, 200)])
            self.assertEqual(self.order.refund_records.get().pk, refund.pk)
            self.assertEqual(admin.post(order_url + 'refund/', request, format='json').data['code'], 0)
            with (self.settings(SERVICE_POINTS_MYSQL_ENABLED=True, RECEIPT_USAGE_LEDGER_ENABLED=True),
                  patch('orders.points_business_access.configured', return_value=True)):
                assert_funding_status('RELEASED')
        self.assertEqual(available(), {self.receipt_id: 50, other_receipt: 500})
        with store_context(self.first):
            self.assertFalse(PassRefundRepaymentReceipt.objects.exists())


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES
            and 'store_b' in settings.DATABASES, 'Requires isolated MySQL control and store databases')
@override_settings(**(POINTS_RECHARGE_SETTINGS | {'SERVICE_POINTS_CHECKOUT_TESTING': False}),
                   SERVICE_POINTS_MYSQL_ENABLED=True,
                   SERVICE_POINTS_ASSIGNED_CANCEL_ENABLED=True,
                   WALLET_HUNDREDTHS_API_ENABLED=True, WALLET_BOOK_WRITE_GATE_ENABLED=True)
class PointsAssignedWalletCutoverTest(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    admin_host = 'xa.esports.club'
    payload = PointsRechargeFixture.payload
    create_paid_order = PointsRechargeFixture.create_paid_order

    def setUp(self):
        from tempfile import TemporaryDirectory

        from django.db import connections

        from common.mysql_test_support import require_disposable_mysql
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate, get_platform_wallet
        from wallet.test_wallet_precision_audit import WalletPrecisionAuditTests

        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        _, self.second = WalletPrecisionAuditTests.make_stores(self)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory())))
        StoreDomain.objects.update_or_create(hostname=self.admin_host, defaults={'store': self.second, 'active': True})
        with store_context(self.second):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            get_platform_wallet()

    def test_new_selected_points_order_debits_principal_in_hundredths(self):
        from datetime import timedelta
        from console.roi_period import period_revenue
        from stores.db import transaction

        self.create_paid_order(commission_rate=40, wallet_cutover=True)
        with store_context(self.second):
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            redemption = self.order.points_redemption
            self.assertEqual((self.order.amount, redemption.paid_units, redemption.points_hundredths), (6000, 6000, 10000))
            self.assertEqual((redemption.payment.amount, redemption.payment.coin_units_per_coin), (-60000, 100))
            self.assertEqual((self.wallet.balance, self.profile.points_balance), (20000, 5000))
            sources = list(self.order.funding_allocations.select_related('lot').order_by('lot_id'))
            self.assertEqual([(row.kind, row.amount, row.lot.coin_units_per_coin, row.lot.remaining) for row in sources],
                             [('PREPAID', 30000, 100, 0), ('PREPAID', 30000, 100, 20000)])
            self.assertEqual(self.order.transactions.filter(tx_type='PAY').count(), 1)
            self.assertEqual(PointLedger.objects.filter(order=self.order, kind='ORDER_POINTS_REDEEM').count(), 1)
            paid_at = redemption.payment.created_at
            end = paid_at + timedelta(seconds=1)
            self.assertEqual(period_revenue(paid_at, end)['paid_units'], 6000)
            with transaction.atomic():
                source = sources[0]
                source.lot.account_id = self.order.provider_account_id
                source.lot.save(update_fields=['account'])
                detail = self.client.get(f'/api/orders/orders/{self.order.pk}/').data['data']
                self.assertEqual(detail['points_payment'], {'state': 'REVIEW'})
                self.assertIsNone(period_revenue(paid_at, end)['paid_units'])
                transaction.set_rollback(True)

    def test_new_selected_points_order_restores_original_principal_and_points_once(self):
        from orders.points_service_refund import verify_refund_history_locked
        from stores.db import transaction

        self.create_paid_order(commission_rate=40, wallet_cutover=True)
        with store_context(self.second):
            admin = self.native_points_staff('order:refund', 'order:view')
            path = f'/api/admin/orders/{self.order.pk}/'
            preview = admin.get(path + 'refund-preview/').data['data']
            self.assertEqual((preview['wallet_credit_amount'], preview['refund_points_hundredths'],
                              preview['coin_units_per_coin']), (60000, 10000, 100))
            data = {'reason': '开打前退回原支付', 'client_request_id': 'native-points-full-refund',
                    'refund_amount': 60000, 'coin_units_per_coin': 100, 'plan_token': preview['plan_token']}
            result = admin.post(path + 'refund/', data, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            self.assertEqual(admin.post(path + 'refund/', data, format='json').data['code'], 0)
            self.order.refresh_from_db()
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            self.assertEqual((self.order.status, self.wallet.balance, self.profile.points_balance),
                             ('CANCELLED', 80000, 15000))
            refund = self.order.refund_records.get()
            with transaction.atomic():
                posting = verify_refund_history_locked(refund.pk)
                self.assertEqual((posting.coin_transaction.amount, posting.coin_transaction.coin_units_per_coin,
                                  posting.points_hundredths), (60000, 100, 10000))
            sources = self.order.funding_allocations.select_related('lot').order_by('lot_id')
            self.assertEqual([(row.amount, row.refunded_amount, row.lot.remaining) for row in sources],
                             [(30000, 30000, 30000), (30000, 30000, 50000)])

    def native_points_staff(self, *permissions):
        staff = make_console_user(permissions)
        account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        return APIClient(HTTP_HOST=self.admin_host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def test_new_selected_points_order_posts_provider_and_shop_credits_in_hundredths(self):
        self.create_paid_order(commission_rate=40, wallet_cutover=True)
        self.assert_native_settlement(basis=8000, paid=60000, provider=48000, shop=12000)

    def test_new_selected_points_order_posts_fractional_provider_and_shop_income(self):
        self.create_paid_order(commission_rate=7, wallet_cutover=True, native_price=150, native_point_value=10)
        self.assert_native_settlement(basis=150, paid=1400, provider=1395, shop=5)

    def test_native_points_transfer_rechecks_principal_and_settles_both_segments(self):
        self.exercise_native_points_transfer()

    def test_native_points_transfer_refunds_original_assets_and_settles_retained_segments(self):
        self.exercise_native_points_transfer(refund_units=200)

    def test_native_points_transfer_returns_only_points_without_charging_provider(self):
        self.exercise_native_points_transfer(refund_units=100)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_native_points_transfer_uses_wallet_then_precise_cash_deposit(self):
        self.exercise_native_points_transfer(refund_units=1100, external_recovery=True)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_native_points_transfer_returns_all_original_assets_and_settles(self):
        self.exercise_native_points_transfer(refund_units=1500, external_recovery=True)

    def test_native_points_transfer_keeps_case_opened_during_service(self):
        self.exercise_native_points_transfer(refund_units=200, open_during_service=True)

    @override_settings(ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       SEGMENT_STANDARD_TRANSFER_ENABLED=True, SEGMENT_REPORT_ENABLED=True,
                       SEGMENT_SETTLEMENT_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def exercise_native_points_transfer(self, *, refund_units=None, open_during_service=False, external_recovery=False):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from django.utils import timezone
        from common.mysql_test_support import mysql_settlement_time
        from console.payroll_calculation import operating_roi
        from console.roi_period import service_payment_cost
        from engagement.confirmation import process_order
        from orders.models import (OrderOriginalShareTransfer, OrderSegmentReportSubmission,
                                   OrderSegmentSettlementManifest, OrderTransferSeatEvent)
        from orders.tests.test_release_flow import screenshot
        from stores.db import transaction
        from wallet.models import IdempotencyKey

        self.create_paid_order(commission_rate=13, wallet_cutover=True, native_price=150, native_point_value=10)
        with store_context(self.second), TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            order = self.order
            assignment = order.providers.get()
            replacement = make_provider(deposit_mode='CASH' if external_recovery else 'EARNINGS', deposit_paid=0)
            new_account = get_or_create_account_for_legacy_user(replacement)
            replacement.escort_profile.account = new_account
            replacement.escort_profile.save(update_fields=['account'])
            provider_wallet = get_wallet(account=new_account, user=replacement)
            if external_recovery:
                from wallet.club_rules import DEPOSIT_TARGET_KEY
                from wallet.models import SystemConfig
                SystemConfig.objects.update_or_create(key=DEPOSIT_TARGET_KEY,
                    defaults={'value': '{"cash_target":7,"earnings_target":80000,"version":1}'})
                finance = self.native_points_staff('escort:deposit_topup', 'wallet:adjust')
                topup = finance.post(f'/api/admin/escorts/{replacement.escort_profile.pk}/deposit-topups/', {
                    'amount': 7, 'reason': '隔离测试现金押金', 'reference': 'NATIVE-TRANSFER-CASH',
                    'client_request_id': 'native-transfer-cash-deposit'}, format='multipart')
                self.assertEqual(topup.data['code'], 0, topup.data)
                adjustment = finance.post(f'/api/admin/wallets/{provider_wallet.pk}/adjust/', {
                    'amount': 500 if refund_units == 1500 else 100,
                    'coin_units_per_coin': 100, 'remark': '隔离测试钱包余额',
                    'client_request_id': 'native-transfer-wallet-funds'}, format='json')
                self.assertEqual(adjustment.data['code'], 0, adjustment.data)
            old = APIClient(HTTP_HOST=self.admin_host,
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(assignment.provider_account)[0])
            new = APIClient(HTTP_HOST=self.admin_host,
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(new_account)[0])
            staff = self.native_points_staff('order:view', 'order:dispatch', 'report:view', 'report:audit',
                                            'order:refund', 'support:edit')
            order_path = f'/api/orders/orders/{order.pk}/'
            admin_path = f'/api/admin/orders/{order.pk}/'
            def ok(response):
                self.assertEqual(response.data['code'], 0, response.data)
                return response.data['data']
            ok(old.post(order_path + 'start/', {'entry_image': screenshot()}, format='multipart'))
            proof = order.funding_terms
            order.refresh_from_db()
            self.assertEqual(order.funding_terms, proof)
            body = {'native_wallet_transfer': True, 'reason': '客服协调更换陪玩', 'client_request_id': 'native-points-transfer',
                    'penalty_coin_units_per_coin': 100, 'transfers': [{
                        'old_provider_id': assignment.provider_account_id, 'new_provider_id': new_account.pk,
                        'split_type': 'PERCENT', 'split_value': 0, 'penalty_amount': 0,
                        'original_share': {'retained': 60 if refund_units else 50, 'transferred': 90 if refund_units else 100,
                                           'agreement': '双方确认原价份额'}}]}
            self.service.commission_rate = 0
            self.service.save(update_fields=['commission_rate'])
            refused = staff.post(admin_path + 'transfer/', body, format='json')
            self.assertIn('实付本金不足', refused.data['msg'])
            self.assertFalse(OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists())
            self.assertFalse(OrderTransferSeatEvent.objects.filter(seat__order=order).exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=body['client_request_id']).exists())
            self.assertFalse(order.status_logs.filter(action='TRANSFER').exists())
            self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -1400)])
            self.service.commission_rate = 7
            self.service.save(update_fields=['commission_rate'])
            self.assertTrue(ok(staff.get(admin_path))['native_wallet_transfer'])
            result = ok(staff.post(admin_path + 'transfer/', body, format='json'))['native_transfer_receipt']
            self.assertEqual(ok(staff.post(admin_path + 'transfer/', body, format='json'))['native_transfer_receipt'], result)
            event = OrderOriginalShareTransfer.objects.get(pk=result['event_id'])
            conflicting = staff.post(admin_path + 'transfer/', {**body, 'reason': '异内容复用原号'}, format='json')
            self.assertEqual(conflicting.status_code, 409, conflicting.data)
            with transaction.atomic():
                lot = order.funding_allocations.get().lot
                type(lot).objects.filter(pk=lot.pk).update(coin_units_per_coin=10)
                damaged = staff.post(admin_path + 'transfer/', body, format='json')
                self.assertEqual(damaged.data['errorCode'], 'SERVICE_TRANSFER_RECEIPT_REVIEW', damaged.data)
                transaction.set_rollback(True)
            ok(old.post(order_path + 'participation-evidence/', {'segment_id': event.previous_segment_id,
                'completion_image': screenshot()}, format='multipart'))
            ok(new.post(order_path + 'participation-start/', {'segment_id': event.next_segment_id,
                'entry_image': screenshot()}, format='multipart'))
            if open_during_service:
                with transaction.atomic():
                    blocked = ok(self.open_native_points_case(order, staff, event))
                    blocked_complete = new.post(order_path + 'complete/', {'completion_image': screenshot()}, format='multipart')
                    self.assertEqual(blocked_complete.status_code, 400, blocked_complete.data)
                    self.assertEqual(blocked_complete.data['msg'], '售后处理中，暂不能结单，请等待客服处理')
                    self.assertTrue(order.aftersales.filter(pk=blocked['id'], status='OPEN').exists())
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                    self.assertFalse(order.refund_records.exists())
                    transaction.set_rollback(True)
            ok(new.post(order_path + 'complete/', {'completion_image': screenshot()}, format='multipart'))
            opened = ok(self.open_native_points_case(order, staff, event)) if open_during_service else None
            for player, segment in ((old, event.previous_segment_id), (new, event.next_segment_id)):
                for action, fields, request_format in (
                    ('open', {}, 'json'), ('upload', {'image': screenshot()}, 'multipart'), ('submit', {'version': 0}, 'json')
                ):
                    ok(player.post(order_path + 'segment-report/', {'segment_id': segment, 'action': action,
                        'client_request_id': f'points-segment-{segment}-{action}', **fields}, format=request_format))
                ok(staff.post(admin_path + f'segments/{segment}/report-review/', {'action': 'approve', 'version': 1}, format='json'))
            if refund_units:
                return self.exercise_native_points_transfer_refund(order, staff, new, event, body, result,
                    opened=opened, refund_units=refund_units, external_recovery=external_recovery)
            preview = ok(staff.get(admin_path + 'segment-settlement-plan/'))
            self.assertEqual((preview['coin_units_per_coin'], preview['store_income']), (100, 35))
            reports = OrderSegmentReportSubmission.objects.filter(report__segment__attribution__order=order)
            due = max(reports.values_list('submitted_at', flat=True)) + timedelta(hours=order.service_freeze_hours)
            with mysql_settlement_time(due):
                process_order(order.pk)
                process_order(order.pk)
                self.assertEqual(ok(staff.post(admin_path + 'transfer/', body, format='json'))['native_transfer_receipt'], result)
                self.assertEqual(ok(staff.get(admin_path))['precise_income'],
                    {'coin_units_per_coin': 100, 'provider_income': 1365, 'shop_income': 35})
                self.assertEqual(ok(self.client.get(order_path))['settlement_status'], 'SETTLED')
                for client, income in ((old, 435), (new, 930)):
                    result = ok(client.get(order_path + 'settlement-breakdown/'))
                    self.assertEqual((result['coin_units_per_coin'], result['totals']['posted_income_raw']), (100, income), result)
                payment_at = order.points_redemption.payment.created_at
                self.assertEqual(service_payment_cost(order, payment_at, event.created_at)['provider'], 1305)
                self.assertEqual(service_payment_cost(order, event.created_at, due + timedelta(seconds=1))['provider'], 60)
                self.assertEqual(service_payment_cost(order, payment_at, due + timedelta(seconds=1))['provider'], 1365)
            self.assertTrue(OrderSegmentSettlementManifest.objects.filter(order=order, finalized_at__isnull=False).exists())
            ledger = order.transactions.order_by('amount').values_list('tx_type', 'amount', 'coin_units_per_coin')
            self.assertEqual(list(ledger.filter(tx_type__in=['PAY', 'INCOME', 'SHOP_INCOME'])),
                             [('PAY', -1400, 100), ('SHOP_INCOME', 35, 100), ('INCOME', 435, 100), ('INCOME', 930, 100)])
            self.assertEqual(list(ledger.filter(tx_type__in=['DEPOSIT', 'DEPOSIT_INCOME'])),
                             [('DEPOSIT', -558, 100), ('DEPOSIT', -261, 100), ('DEPOSIT_INCOME', 261, 100),
                              ('DEPOSIT_INCOME', 558, 100)])
            order.refresh_from_db()
            self.assertEqual(order.funding_terms, proof)
            with transaction.atomic():
                # A damaged transfer is the only event in the queried day.
                later = event.created_at + timedelta(days=1)
                OrderOriginalShareTransfer.objects.filter(pk=event.pk).update(created_at=later)
                Transaction.objects.filter(pk=order.points_redemption.payment_id).update(coin_units_per_coin=10)
                day = timezone.localdate(later)
                self.assertIsNone(operating_roi(day, day)['operating']['provider_cost_fen'])
                transaction.set_rollback(True)

    def open_native_points_case(self, order, staff, event):
        return staff.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': order.pk, 'reason': '按接替段部分退还原本金和积分',
            'client_request_id': 'native-transfer-points-refund-case',
            'affected_provider_account_ids': [event.next_segment.provider_account_id],
            'affected_segment_ids': [event.next_segment_id]}, format='json')

    def exercise_native_points_transfer_refund(self, order, staff, replacement, event, transfer_body, transfer_receipt,
                                               *, opened, refund_units, external_recovery):
        from datetime import timedelta
        from common.mysql_test_support import mysql_settlement_time
        from console.dispatch_original_facts import main_order_original_net
        from engagement.confirmation import aftersale_deadline, process_order
        from engagement.models import TransferRefundPointsConsumptionEvidence
        from engagement.tasks import confirm_due_consumption
        from console.roi_period import period_revenue, points_negotiation_cost
        from orders.models import NegotiationDecision, OrderSegmentReportSubmission, OrderSegmentSettlementManifest
        from orders.points_native_transfer_refund import OPENING_KEY
        from stores.db import transaction
        from wallet.precision_upgrade import pause_wallet_writes, resume_wallet_writes

        def ok(response):
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data['data']

        opened_before_completion = opened is not None
        order.refresh_from_db()
        buyer_case_path = f'/api/orders/orders/{order.pk}/aftersale/'
        if opened is None:
            deadline = aftersale_deadline(order)
            with (mysql_settlement_time(deadline),
                  patch('django.utils.timezone.now', return_value=deadline - timedelta(seconds=30))):
                expired = self.open_native_points_case(order, staff, event)
            self.assertIn('已超过原订单售后期限', expired.data['msg'])
            self.assertFalse(order.aftersales.exists())
            no_key = self.client.post(buyer_case_path, {'reason': '申请核对接替段'}, format='json')
            self.assertIn('请输入原售后请求编号', no_key.data['msg'])
            self.assertFalse(order.aftersales.exists())
            with transaction.atomic():
                ok(self.client.post(buyer_case_path, {'client_request_id': 'buyer-default-points-transfer',
                    'reason': '申请核对接替段'}, format='json'))
                self.assertEqual(order.aftersales.get().affected_segment_ids, [event.next_segment_id])
                transaction.set_rollback(True)
            opened = ok(self.open_native_points_case(order, staff, event))
        case = opened
        path = f'/api/admin/aftersales/{case["id"]}/'
        self.assertEqual(ok(staff.get(path + 'negotiation-proposal/'))['coin_units_per_coin'], 100)
        cash, points_returned = {100: (0, 666), 200: (100, 1333), 1100: (1000, 7333), 1500: (1400, 10000)}[refund_units]
        final = refund_units == 1500
        wallet_deduction = 500 if final else 100
        retained, extra = max(837 - cash, 0), max(cash - 837, 0)
        terms = {'refund_units': refund_units, 'coin_units_per_coin': 100}
        with transaction.atomic():
            opened = order.aftersales.get()
            opened.history[-1][OPENING_KEY] = 'invalid'
            opened.save(update_fields=['history'])
            disputed = staff.get(path + 'negotiation-preview/', terms)
            self.assertIn('开案凭证待核对', disputed.data['msg'])
            transaction.set_rollback(True)
        short = ok(staff.get(path + 'negotiation-preview/', {**terms, 'refund_units': 1200}))
        self.assertEqual(short['agreement_available'], final)
        self.assertEqual(short['execution_available'], final)
        quote = ok(staff.get(path + 'negotiation-preview/', terms))
        self.assertTrue(quote['agreement_available'], quote)
        self.assertTrue(quote['execution_available'], quote)
        self.assertEqual((quote['coin_units_per_coin'], quote['refund_units'], quote['refund_coin_units'],
                          quote['refund_points_hundredths']), (100, refund_units, cash, points_returned))
        self.assertEqual(quote['provider_terms'], [{'account_id': event.next_segment.provider_account_id,
            'original_income_units': 837, 'burden_units': cash, 'retained_units': retained, 'additional_units': extra}])
        proposal_input = {**terms,
            'request_id': 'native-transfer-points-refund-proposal', 'expected_version': 0,
            'provider_terms': [{'account_id': event.next_segment.provider_account_id, 'retained_units': retained}],
            'explanation': '按原构成退本金与积分'}
        proposal = ok(staff.post(path + 'negotiation-proposal/', proposal_input, format='json'))
        for client in (self.client, replacement):
            ok(client.post(f'/api/orders/orders/{order.pk}/negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        proposal_entry = ok(staff.get(path + 'negotiation-proposal/'))
        self.assertTrue(proposal_entry['execution_available'])
        self.assertEqual(proposal_entry['funding_coin_units_per_coin'], 100)
        entry = ok(staff.get(path + 'negotiation-execution/'))
        self.assertTrue(entry['execution_enabled'])
        self.assertTrue(entry.get('native_points_refund'))
        self.assertEqual(entry['funding_coin_units_per_coin'], 100)
        accepted = entry['proposal']
        self.assertEqual((accepted['id'], accepted['coin_units_per_coin'], accepted['refund_units'],
                          accepted['refund_coin_units'], accepted['refund_points_hundredths']),
                         (proposal['id'], 100, refund_units, cash, points_returned))
        funding = ok(staff.get(path + 'negotiation-funding/', terms))
        self.assertTrue(funding['executable'])
        if external_recovery:
            self.assertEqual(funding['providers'], [{'account_id': event.next_segment.provider_account_id,
                'pending_income_units': 837, 'wallet_units': wallet_deduction, 'deposit_units': 63, 'shortfall_units': 0}])
        self.wallet.refresh_from_db()
        self.profile.refresh_from_db()
        allocation = order.funding_allocations.get()
        opening_lot, wallet_before, points_before = allocation.lot.remaining, self.wallet.balance, self.profile.points_balance
        payload = {'proposal_id': proposal['id'], 'client_request_id': 'native-transfer-points-refund-execute',
                   **terms}
        original_ids = {key: payload[key] for key in ('proposal_id', 'client_request_id')}
        if external_recovery:
            from wallet.models import Wallet
            finance = self.native_points_staff('wallet:adjust')
            recovery_wallet = Wallet.objects.get(account_id=event.next_segment.provider_account_id)
            for wallet_change in (-10, 70):
                with transaction.atomic():
                    ok(finance.post(f'/api/admin/wallets/{recovery_wallet.pk}/adjust/', {
                        'amount': wallet_change, 'coin_units_per_coin': 100, 'remark': '模拟已确认后可用余额变化',
                        'client_request_id': 'native-transfer-wallet-race'}, format='json'))
                    outcome = staff.post(path + 'negotiation-execution/', payload, format='json')
                    if wallet_change < 0:
                        self.assertNotEqual(outcome.data['code'], 0, outcome.data)
                        self.assertFalse(order.refund_records.exists())
                        self.assertFalse(PointLedger.objects.filter(order=order, kind='ORDER_POINTS_RETURN').exists())
                        self.wallet.refresh_from_db()
                        self.assertEqual(self.wallet.balance, wallet_before)
                    else:
                        ok(outcome)
                        wallet_only = order.refund_records.get().points_refund.negotiation_posting.shares.get()
                        self.assertEqual((wallet_only.wallet_deduction, wallet_only.wallet_transaction.balance_after),
                                         (extra, 7))
                        self.assertIsNone(wallet_only.deposit_deficit_id)
                    transaction.set_rollback(True)
        due = max(OrderSegmentReportSubmission.objects.filter(report__segment__attribution__order=order)
                  .values_list('submitted_at', flat=True)) + timedelta(hours=order.service_freeze_hours)
        if opened_before_completion:
            with mysql_settlement_time(due):
                process_order(order.pk)
                self.assertFalse(OrderSegmentSettlementManifest.objects.filter(order=order).exists())
                self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                result = ok(staff.post(path + 'negotiation-execution/', payload, format='json'))
            due += timedelta(seconds=1)
        else:
            result = ok(staff.post(path + 'negotiation-execution/', original_ids if not cash else payload, format='json'))
        self.assertEqual((result['wallet_refund_amount'], result['wallet_coin_units_per_coin']), (cash, 100))
        refund = order.refund_records.get()
        self.assertEqual(result.get('points_ledger_id'), refund.points_refund.points_ledger_id)
        self.assertIsNotNone(result.get('points_ledger_id'))
        if external_recovery:
            refund = order.refund_records.get()
            share = refund.points_refund.negotiation_posting.shares.get()
            self.assertEqual((refund.recovered_amount, refund.recovered_coin_units_per_coin), (extra, 100))
            self.assertEqual((share.pending_deduction, share.wallet_deduction, share.deposit_deduction),
                             (837, wallet_deduction, 63))
            debit = share.wallet_transaction
            self.assertEqual((debit.amount, debit.coin_units_per_coin, debit.balance_after), (-wallet_deduction, 100, 0))
            deficit = share.deposit_deficit
            self.assertEqual((deficit.amount, deficit.coin_units_per_coin, deficit.remaining_hundredths), (63, 100, 63))
            self.assertEqual(deficit.profile.deposit_paid_hundredths, 7)
            self.assertEqual(deficit.source_store_transaction.amount, -63)
        if not cash:
            self.assertIsNone(result['customer_transaction_id'])
            self.assertFalse(order.transactions.filter(tx_type='REFUND').exists())
            refund = order.refund_records.get()
            self.assertIsNone(refund.customer_transaction_id)
            self.assertIsNone(refund.points_refund.coin_transaction_id)
            self.assertEqual(result['points_ledger_id'], refund.points_refund.points_ledger_id)
            share = refund.points_refund.negotiation_posting.shares.get()
            self.assertEqual((share.burden, share.pending_deduction, share.wallet_deduction, share.deposit_deduction),
                             (0, 0, 0, 0))
            self.assertIsNone(share.wallet_transaction_id)
            self.assertIsNone(share.deposit_deficit_id)
        self.assertTrue(pause_wallet_writes('native-transfer-refund-replay'))
        self.assertEqual(ok(staff.post(path + 'negotiation-execution/', payload, format='json')), result)
        self.assertEqual(ok(staff.get(path + 'negotiation-execution/', original_ids)), result)
        with override_settings(NEGOTIATION_REFUND_EXECUTION_ENABLED=False):
            self.assertEqual(staff.get(path + 'negotiation-execution/').status_code, 404)
            self.assertEqual(ok(staff.get(path + 'negotiation-execution/', original_ids)), result)
            self.assertEqual(staff.get(path + 'negotiation-execution/', payload).status_code, 404)
            self.assertEqual(staff.post(path + 'negotiation-execution/', payload, format='json').status_code, 404)
        if not cash:
            self.assertEqual(ok(staff.post(path + 'negotiation-execution/', original_ids, format='json')), result)
        admin_path = f'/api/admin/orders/{order.pk}/'
        self.assertEqual(ok(staff.post(admin_path + 'transfer/', transfer_body, format='json'))[
            'native_transfer_receipt'], transfer_receipt)
        changed = staff.post(path + 'negotiation-execution/', {**payload, 'refund_units': 300}, format='json')
        self.assertEqual(changed.status_code, 409, changed.data)
        changed_proposal = {**payload, 'proposal_id': proposal['id'] + 1000}
        for response in (staff.post(path + 'negotiation-execution/', changed_proposal, format='json'),
                         staff.get(path + 'negotiation-execution/', changed_proposal)):
            self.assertEqual(response.status_code, 409, response.data)
        if external_recovery:
            for disputed_id in (debit.pk, deficit.source_store_transaction_id):
                with transaction.atomic():
                    Transaction.objects.filter(pk=disputed_id).update(coin_units_per_coin=10)
                    disputed = staff.post(path + 'negotiation-execution/', payload, format='json')
                    self.assertNotEqual(disputed.data['code'], 0, disputed.data)
                    transaction.set_rollback(True)
        with transaction.atomic():
            refund = order.refund_records.get()
            points = refund.points_refund.points_ledger
            PointLedger.objects.filter(pk=points.pk).update(created_at=points.created_at + timedelta(days=1))
            disputed = staff.post(admin_path + 'transfer/', transfer_body, format='json')
            self.assertEqual(disputed.data['errorCode'], 'SERVICE_TRANSFER_RECEIPT_REVIEW', disputed.data)
            if not cash:
                suspect = period_revenue(refund.created_at, points.created_at + timedelta(seconds=1))
                self.assertIn(order.pk, suspect['invalid_points_order_ids'])
                self.assertIsNone(suspect['refunded_points_hundredths'])
            transaction.set_rollback(True)
        if not cash:
            from orders.points_transfer_wallet_refund import MARKER
            with transaction.atomic():
                refund = order.refund_records.get()
                effects = {key: value for key, value in refund.benefit_effects.items() if key != MARKER}
                OrderRefund.objects.filter(pk=refund.pk).update(benefit_effects=effects)
                disputed = staff.post(path + 'negotiation-execution/', payload, format='json')
                self.assertEqual(disputed.status_code, 400, disputed.data)
                self.assertEqual(order.refund_records.count(), 1)
                posting = refund.points_refund.negotiation_posting
                type(posting.proposal).objects.filter(pk=proposal['id']).update(precise_basis=None)
                points_at = refund.points_refund.points_ledger.created_at
                suspect = period_revenue(points_at, points_at + timedelta(seconds=1))
                self.assertIn(order.pk, suspect['invalid_points_order_ids'])
                self.assertIsNone(suspect['refunded_points_hundredths'])
                self.assertIsNone(suspect['refunded_points_value_units'])
                transaction.set_rollback(True)
        self.assertTrue(resume_wallet_writes('native-transfer-refund-replay', expected_coin_units=100))
        self.assertEqual(ok(staff.post(path + 'negotiation-proposal/', proposal_input, format='json'))['id'], proposal['id'])
        buyer_case = ok(self.client.get(buyer_case_path))
        self.assertEqual((buyer_case['status'], buyer_case['confirmed_termination_segment_ids']),
                         ('REFUNDED' if final else 'PARTIALLY_REFUNDED', [event.next_segment_id]))
        if final:
            order.refresh_from_db()
            self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'REFUNDED'))
            self.assertTrue(order.refund_records.get().points_refund.is_final)
        allocation.refresh_from_db()
        self.wallet.refresh_from_db()
        self.profile.refresh_from_db()
        self.assertEqual((allocation.refunded_amount, allocation.lot.remaining, self.wallet.balance,
                          self.profile.points_balance),
                         (cash, opening_lot + cash, wallet_before + cash, points_before + points_returned))
        with mysql_settlement_time(due):
            if final:
                confirm_due_consumption()
                confirm_due_consumption()
            else:
                process_order(order.pk)
                process_order(order.pk)
            self.assertEqual(ok(staff.get(path + 'negotiation-execution/', payload)), result)
            self.assertEqual(ok(staff.post(admin_path + 'transfer/', transfer_body, format='json'))[
                'native_transfer_receipt'], transfer_receipt)
            admin_order = ok(staff.get(admin_path))
            self.assertEqual(admin_order['precise_income'],
                {'coin_units_per_coin': 100, 'provider_income': 522 + retained, 'shop_income': 41})
            order_path = f'/api/orders/orders/{order.pk}/'
            buyer_order = ok(self.client.get(order_path))
            self.assertEqual(buyer_order['settlement_status'], 'SETTLED')
            breakdown = ok(replacement.get(order_path + 'settlement-breakdown/'))
            self.assertEqual((breakdown['coin_units_per_coin'], breakdown['totals']['posted_income_raw']), (100, retained))
            if external_recovery:
                admin_share = admin_order['refund_summary']['records'][0]
                self.assertEqual((admin_share['recovered_coin_units_per_coin'], admin_share['recovered_amount'],
                    admin_share['pending_deduction'], admin_share['wallet_deduction'], admin_share['deposit_deduction']),
                    (100, extra, 837, wallet_deduction, 63))
                provider_share = ok(replacement.get(order_path))['refund_summary']
                self.assertEqual((provider_share['income_coin_units_per_coin'], provider_share['recovered_amount'],
                    provider_share['negotiated_provider_burden'], provider_share['net_income']),
                    (100, extra, cash, -wallet_deduction))
                with transaction.atomic():
                    order.refund_records.update(recovered_coin_units_per_coin=10)
                    self.assertIsNone(ok(staff.get(admin_path))['refund_summary']['recovered_amount'])
                    self.assertTrue(ok(replacement.get(order_path))['refund_summary']['income_breakdown_unavailable'])
                    transaction.set_rollback(True)
            payment_at = order.points_redemption.payment.created_at
            refund = order.refund_records.get()
            refund_at = (refund.customer_transaction or refund.points_refund.points_ledger).created_at
            if not cash:
                for details in (admin_order, buyer_order):
                    refund_item = details['refund_summary']['records'][0]
                    self.assertNotIn('wallet_credit', refund_item)
                    self.assertEqual((refund_item['points_return_hundredths'], refund_item['points_ledger_id']),
                                     (points_returned, result['points_ledger_id']))
                before_points = period_revenue(refund.created_at, refund_at)
                self.assertNotIn(order.pk, before_points['refund_order_ids'])
                self.assertEqual(before_points['refunded_points_hundredths'], 0)
            self.assertEqual(points_negotiation_cost(order, payment_at, refund_at)['provider'], 1359)
            self.assertEqual(points_negotiation_cost(order, refund_at, due + timedelta(seconds=1))['provider'], -cash)
            self.assertEqual(period_revenue(payment_at, refund_at)['net_units'], 140)
            after = period_revenue(refund_at, due + timedelta(seconds=1))
            self.assertEqual((after['net_units'], after['refunded_points_hundredths']), (-cash // 10, points_returned))
            self.assertEqual(after['refunded_points_value_units'], points_returned // 1000)
            self.assertIn(order.pk, after['refund_order_ids'])
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        earnings = [(41, 100), (522, 100)]
        if retained:
            earnings.append((retained, 100))
        self.assertEqual(list(order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME')).order_by('amount')
                              .values_list('amount', 'coin_units_per_coin')), earnings)
        self.assertEqual(order.refund_records.count(), 1)
        self.assertEqual(PointLedger.objects.filter(order=order, kind='ORDER_POINTS_RETURN').count(), 1)
        consumption = TransferRefundPointsConsumptionEvidence.objects.get(manifest__order=order)
        self.assertEqual((consumption.paid_units, consumption.refunded_coin_units, consumption.net_paid_units,
                          consumption.net_principal_units, consumption.refunded_principal_units),
                         (140, cash // 10, 140 - cash // 10, 140 - cash // 10, cash // 10))
        if final:
            self.assertIsNone(consumption.confirmation_id)
            self.assertIsNone(consumption.points_ledger_id)
            as_of = due + timedelta(seconds=1)
            original = main_order_original_net(order, as_of=as_of)
            self.assertIsNotNone(original)
            self.assertEqual((original.original_units, original.refunded_equivalent_units, original.net_units),
                             (150, 150, 0))
            with transaction.atomic():
                Transaction.objects.filter(pk=refund.customer_transaction_id).update(coin_units_per_coin=10)
                self.assertIsNone(main_order_original_net(order, as_of=as_of))
                transaction.set_rollback(True)
            with transaction.atomic():
                NegotiationDecision.objects.filter(proposal_id=proposal['id'], role='BOSS').update(accepted=False)
                self.assertIsNone(main_order_original_net(order, as_of=as_of))
                transaction.set_rollback(True)
        if external_recovery:
            finance = self.native_points_staff('escort:deposit_topup')
            topup_path = f'/api/admin/escorts/{deficit.profile_id}/deposit-topups/'
            supplement = {'amount': 6, 'reason': '隔离测试部分补足押金', 'reference': 'NATIVE-TRANSFER-REPAY',
                          'client_request_id': 'native-transfer-cash-repay'}
            with transaction.atomic():
                points = order.refund_records.get().points_refund.points_ledger
                PointLedger.objects.filter(pk=points.pk).update(amount=points.amount + 1)
                rejected = finance.post(topup_path, supplement, format='multipart')
                self.assertNotEqual(rejected.data['code'], 0, rejected.data)
                self.assertFalse(deficit.cash_repayments.exists())
                transaction.set_rollback(True)
            topup = ok(finance.post(topup_path, supplement, format='multipart'))
            self.assertEqual(ok(finance.post(topup_path, supplement, format='multipart')), topup)
            deficit.refresh_from_db()
            self.assertEqual(deficit.remaining_hundredths, 3)
            self.assertEqual(ok(staff.get(path + 'negotiation-execution/', payload)), result)
        if not cash:
            with transaction.atomic():
                orphan = PointLedger.objects.create(account_id=order.customer_account_id, order=order,
                    kind='ORDER_POINTS_RETURN', event_key=f'isolated-orphan-points:{order.pk}',
                    amount=1, balance_after=points_before + points_returned + 1, remark='隔离用例缺主退款凭证')
                orphan_at = due + timedelta(days=1)
                PointLedger.objects.filter(pk=orphan.pk).update(created_at=orphan_at)
                suspect = period_revenue(orphan_at, orphan_at + timedelta(seconds=1))
                self.assertIn(order.pk, suspect['invalid_points_order_ids'])
                self.assertIsNone(suspect['refunded_points_hundredths'])
                self.assertIsNone(suspect['refunded_points_value_units'])
                transaction.set_rollback(True)

    def test_new_selected_points_order_pays_original_share_after_coupon_discount(self):
        self.create_paid_order(commission_rate=20, wallet_cutover=True, native_price=150, native_point_value=10,
                               native_coupon_discount=10)
        self.assert_native_settlement(basis=150, paid=1300, provider=1200, shop=100)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_new_selected_points_order_accrues_fee_on_original_price(self):
        from datetime import timedelta

        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from stores.db import transaction

        self.store = self.second
        license_ = PlatformServiceFeeTests.authorize_store(self)
        self.create_paid_order(commission_rate=20, wallet_cutover=True, native_price=150, native_point_value=10,
                               native_coupon_discount=10)
        self.assert_native_settlement(basis=150, paid=1300, provider=1200, shop=100)
        with store_context(self.second):
            payment = self.order.points_redemption.payment
            fee = self.order.platform_service_fees.get()
            self.assertEqual((fee.payment_id, fee.license_reference, fee.original_coin_hundredths,
                              fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                             (payment.pk, str(license_.pk), 1500, 1500, 15))
            admin = self.native_points_staff('order:view', 'order:platform_fee_view')
            path = f'/api/admin/orders/{self.order.pk}/platform-service-fee/'
            with patch('django.utils.timezone.now', return_value=fee.settled_at + timedelta(seconds=1)):
                detail = admin.get(path).data['data']
                self.assertEqual((detail['status'], detail['fee_coins'], detail['fee_coin_hundredths']), ('ACCRUED', 0, 15))
                with transaction.atomic():
                    PointLedger.objects.filter(pk=self.order.points_redemption.ledger_id).update(amount=-1)
                    detail = admin.get(path).data['data']
                    self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
                    transaction.set_rollback(True)
                with transaction.atomic():
                    self.order.transactions.filter(tx_type='INCOME').update(coin_units_per_coin=10)
                    detail = admin.get(path).data['data']
                    self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
                    transaction.set_rollback(True)
                with transaction.atomic():
                    self.order.platform_service_fees.update(rate_bps=0, fee_coin_hundredths=0)
                    detail = admin.get(path).data['data']
                    self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
                    transaction.set_rollback(True)

    def buy_native_points_principal_addon(self, *, price=170):
        from orders.models import GameCategory, ServiceAddonConfiguration, ServiceAddonPriceOption
        from orders.tests.factories import make_service
        from orders.tests.test_release_flow import screenshot

        order = self.order
        assignment = order.providers.get()
        game = GameCategory.objects.create(name='积分主单的本金加购')
        self.service.game_category = game
        self.service.save(update_fields=['game_category'])
        addon = make_service(name='本金加购', game_category=game, is_addon=True)
        configuration = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon,
            enabled=True, conditions='', condition_mode='NONE', version=1)
        ServiceAddonPriceOption.objects.create(configuration=configuration, unit='HOUR', price=price)
        player = APIClient(HTTP_HOST=self.admin_host,
            HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(assignment.provider_account)[0])
        order_api = f'/api/orders/orders/{order.pk}/'
        result = player.post(order_api + 'start/', {'entry_image': screenshot()}, format='multipart')
        self.assertEqual(result.data['code'], 0, result.data)
        intents = order_api + 'addons/intents/'
        terms = {'addon_id': addon.pk, 'unit': 'HOUR', 'quantity': 1,
            'configuration_version': 1, 'provider_account_id': assignment.provider_account_id,
            'request_id': 'native-points-principal-addon', 'expected_amount': price * 10,
            'coin_units_per_coin': 100, 'gift_balance_amount': 0, 'compensation_balance_amount': 0}
        result = self.client.post(intents, terms, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        intent = result.data['data']
        path = intents + str(result.data['data']['id']) + '/pay/'
        result = self.client.post(path, {}, format='json')
        self.assertEqual(result.status_code, 200, result.data)
        self.assertTrue(intent['payment_available'], intent)
        return player, order.addon_intents.get().payment, path, terms

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_native_points_principal_addon_debits_and_settles_in_hundredths(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from django.utils import timezone

        from common.mysql_test_support import mysql_settlement_time
        from console.deposit_addon_clearance import addon_clearance
        from console.deposit_points_clearance import verified_initial_person
        from console.roi_period import service_payment_cost
        from engagement.confirmation import process_order
        from orders.models import OrderAddonConsumption
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from orders.tests.test_release_flow import screenshot
        from stores.db import transaction
        from wallet.models import ProviderReport
        from wallet.precision_upgrade import pause_wallet_writes, resume_wallet_writes

        self.store = self.second
        PlatformServiceFeeTests.authorize_store(self)
        self.create_paid_order(commission_rate=7, wallet_cutover=True, native_price=150, native_point_value=10)
        with store_context(self.second), TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            order = self.order
            assignment = order.providers.get()
            order_api = f'/api/orders/orders/{order.pk}/'
            intents = order_api + 'addons/intents/'
            player, payment, path, terms = self.buy_native_points_principal_addon()
            self.assertEqual((payment.buyer_transaction.amount, payment.coin_units_per_coin), (-1700, 100))
            replay = self.client.post(path, {}, format='json')
            self.assertEqual(replay.data['data']['payment_id'], payment.pk, replay.data)
            self.assertTrue(pause_wallet_writes('native-points-addon-replay'))
            replay = self.client.post(path, {}, format='json')
            self.assertEqual(replay.data['data']['payment_id'], payment.pk, replay.data)
            self.assertTrue(resume_wallet_writes('native-points-addon-replay', expected_coin_units=100))
            second = self.client.post(intents, {**terms, 'request_id': 'native-points-addon-new-intent'}, format='json')
            self.assertEqual(second.status_code, 200, second.data)
            self.assertFalse(second.data['data']['payment_available'])
            secondary_path = intents + str(second.data['data']['id']) + '/pay/'
            refused = self.client.post(secondary_path, {}, format='json')
            self.assertEqual(refused.status_code, 400, refused.data)
            self.wallet.refresh_from_db()
            self.assertEqual(self.wallet.balance, 76900)
            self.assertFalse(order.platform_service_fees.exists())
            pending = player.get(order_api + 'settlement-breakdown/').data['data']
            self.assertEqual((pending['coin_units_per_coin'], pending['totals']['pending_income_raw']), (100, 2976))

            result = player.post(order_api + 'complete/', {'completion_image': screenshot()}, format='multipart')
            self.assertEqual(result.data['code'], 0, result.data)
            report = ProviderReport.objects.get(order=order)
            result = player.post(f'/api/wallet/reports/{report.pk}/images/',
                {'kind': 'RESULT', 'image': screenshot()}, format='multipart')
            self.assertEqual(result.data['code'], 0, result.data)
            result = player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            admin = self.native_points_staff('order:view', 'order:platform_fee_view', 'report:view', 'report:audit')
            result = admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            report.refresh_from_db()
            matured = report.submitted_at + timedelta(hours=73)
            fee_url = f'/api/admin/orders/{order.pk}/platform-service-fee/'
            period_url = '/api/admin/orders/platform-service-fees/'
            month = {'month': timezone.localtime(matured).strftime('%Y-%m')}
            with mysql_settlement_time(matured), patch('django.utils.timezone.now', return_value=matured):
                process_order(order.pk)
                process_order(order.pk)
                detail = admin.get(fee_url).data['data']
                period = admin.get(period_url, month).data['data']
                self.assertEqual((period['status'], period['net_coin_hundredths'], period['net_coins']),
                                 ('VERIFIED', 32, 0))
                with transaction.atomic():
                    order.platform_service_fees.filter(addon_settlement__isnull=False).delete()
                    missing = admin.get(period_url, month).data['data']
                    self.assertEqual((missing['status'], missing['pending_accrual_order_ids']),
                                     ('REVIEW', [order.pk]))
                    self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                    transaction.set_rollback(True)
                with transaction.atomic():
                    order.transactions.filter(tx_type='INCOME', amount=1581).update(coin_units_per_coin=10)
                    self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                    transaction.set_rollback(True)
                with transaction.atomic():
                    order.transactions.filter(tx_type='INCOME', amount=1581).update(
                        created_at=matured - timedelta(minutes=1))
                    self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                    transaction.set_rollback(True)
            ledger = list(order.transactions.filter(tx_type__in=['PAY', 'INCOME', 'SHOP_INCOME'])
                .order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin'))
            self.assertEqual(ledger, [('PAY', -1400, 100), ('INCOME', 1395, 100),
                                     ('INCOME', 1581, 100), ('SHOP_INCOME', 124, 100)])
            settlement = payment.settlements.get()
            self.assertEqual((settlement.amount, settlement.income_transaction.amount), (1581, 1581))
            order.refresh_from_db()
            clearance = addon_clearance(assignment.provider.escort_profile, settlement.income_transaction.wallet, now=matured)
            self.assertEqual((clearance['pending'], clearance['needs_review'], clearance['income_transaction_ids']),
                             (0, False, [settlement.income_transaction_id]))
            self.assertEqual(verified_initial_person(order, assignment), (True, order.points_settlement.persons.get()))
            self.assertEqual(OrderAddonConsumption.objects.get(payment=payment).principal_units, 170)
            shown = admin.get(f'/api/admin/orders/{order.pk}/').data['data']
            self.assertEqual((shown['provider_income'], shown['shop_income'], shown['coin_units_per_coin']),
                             (2976, 124, 100))
            breakdown = player.get(order_api + 'settlement-breakdown/').data['data']
            self.assertEqual((breakdown['coin_units_per_coin'], breakdown['totals']['posted_income_raw'],
                              breakdown['addon_earnings'][0]['net_income_raw']), (100, 2976, 1581))
            paid_at = payment.buyer_transaction.created_at
            self.assertEqual(service_payment_cost(order, paid_at, paid_at + timedelta(seconds=1)),
                             {'provider': 1581, 'referral': 0, 'gift_compensation': 0, 'coin_units_per_coin': 100})
            self.assertEqual(list(order.platform_service_fees.order_by('pk')
                .values_list('payment_id', 'addon_settlement_id', 'fee_coin_hundredths')),
                [(order.points_redemption.payment_id, None, 15),
                 (payment.buyer_transaction_id, settlement.pk, 17)])
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('ACCRUED', 32))

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_points_addon_refund_preserves_the_main_payment_and_original_shop_share(self):
        self.exercise_native_points_addon_refunds()

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_points_addon_reconciles_each_refund_round_from_its_original_balance(self):
        self.exercise_native_points_addon_refunds(followup=600)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_points_addon_full_refund_uses_main_pending_for_the_exact_shortfall(self):
        self.exercise_native_points_addon_refunds(followup=1200)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_points_addon_partial_refund_uses_main_pending_without_erasing_remaining_fee(self):
        self.exercise_native_points_addon_refunds(first_amount=1600)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_points_addon_full_refund_can_use_exactly_all_pending_income(self):
        self.exercise_native_points_addon_refunds(first_amount=3900, main_price=210, addon_price=390, commission_rate=35)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_points_addon_full_refund_debits_exact_available_wallet_shortfall(self):
        self.exercise_native_points_addon_refunds(first_amount=1700, commission_rate=53)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_points_addon_full_refund_records_sub_tenth_wallet_debit(self):
        self.exercise_native_points_addon_refunds(first_amount=2500, main_price=240, addon_price=250, commission_rate=49)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True,
                       REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_points_addon_full_refund_uses_cash_deposit_after_exact_available_wallet(self):
        self.exercise_native_points_addon_refunds(first_amount=1700, commission_rate=53, cash_deposit=40000,
                                                available_wallet=71)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True,
                       REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True,
                       NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_native_points_addon_full_refund_records_zero_available_wallet_before_cash_deposit(self):
        self.exercise_native_points_addon_refunds(first_amount=2500, main_price=240, addon_price=250,
                                                commission_rate=49, cash_deposit=40000)

    def exercise_native_points_addon_refunds(self, *, first_amount=500, followup=0,
                                          main_price=150, addon_price=170, commission_rate=7,
                                          cash_deposit=0, available_wallet=0):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from django.utils import timezone

        from common.mysql_test_support import mysql_settlement_time
        from console.deposit_addon_clearance import addon_clearance
        from console.deposit_points_clearance import verified_initial_person
        from console.roi_period import period_revenue, service_payment_cost
        from engagement.confirmation import process_order
        from orders.models import AfterSale, OrderAddonConsumption, OrderAddonFundingReleaseRun
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from orders.tests.test_release_flow import screenshot
        from stores.db import transaction
        from wallet.models import ProviderReport
        from wallet.precision_upgrade import pause_wallet_writes, resume_wallet_writes

        self.store = self.second
        main_original = main_price * 10
        main_paid = main_original - 100
        addon_paid = addon_price * 10
        main_original_income = main_original * (100 - commission_rate) // 100
        addon_original_income = addon_paid * (100 - commission_rate) // 100
        shop_income = main_paid + addon_paid - main_original_income - addon_original_income
        buyer_remaining = 80000 - main_paid - addon_paid
        returned = first_amount + followup
        addon_retained = max(addon_original_income - returned, 0)
        first_retained = max(addon_original_income - first_amount, 0)
        main_retained = max(main_original_income - max(returned - addon_original_income, 0), 0)
        shortfall = max(returned - addon_original_income - main_original_income, 0)
        provider_wallet_due = available_wallet if cash_deposit else shortfall
        deposit_due = shortfall - provider_wallet_due
        fees = (main_original + addon_paid - returned) // 100
        PlatformServiceFeeTests.authorize_store(self)
        self.create_paid_order(commission_rate=commission_rate, wallet_cutover=True, native_price=main_price,
                               native_point_value=10, cash_deposit=cash_deposit)
        with store_context(self.second), TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            player, payment, _, _ = self.buy_native_points_principal_addon(price=addon_price)
            order = self.order
            if shortfall:
                assignment = order.providers.get()
                provider_wallet = get_wallet(account=assignment.provider_account, user=assignment.provider, create=False)

                def seed_available(amount, *, freeze=False):
                    # A brought-forward wallet credit in the isolated store.
                    if not amount:
                        return
                    with transaction.atomic():
                        provider_wallet.refresh_from_db()
                        before = provider_wallet.balance
                        provider_wallet.balance += amount
                        provider_wallet.save(update_fields=['balance'])
                        income = Transaction.objects.create(wallet=provider_wallet, coin_units_per_coin=100,
                            tx_type=Transaction.TxType.INCOME, amount=amount, balance_before=before,
                            balance_after=provider_wallet.balance, remark='隔离测试的期初陪玩余额')
                        if freeze:
                            from wallet.income import hold_provider_income
                            hold_provider_income(income, profile=None, hold_hours=1, deposit_percent=0)

                seed_available(available_wallet if cash_deposit else provider_wallet_due - 1)
                seed_available(500, freeze=True)
            admin = self.native_points_staff('order:view', 'order:refund', 'order:settle', 'support:edit',
                'report:view', 'report:audit', 'order:platform_fee_view')
            case_request = 'native-points-addon-refund-case'
            result = admin.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order.pk, 'addon_payment_id': payment.pk,
                'affected_provider_account_ids': [payment.intent.provider_id],
                'affected_segment_ids': [payment.intent.segment_id],
                'reason': '加购尚未完整履约', 'client_request_id': case_request,
            }, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            case_id = result.data['data']['id']
            stem = f'orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'
            proposals = '/api/admin/' + stem
            payload = {'case_id': case_id, 'request_id': 'native-points-addon-refund-terms',
                'create_only': True, 'case_request_id': case_request, 'amount_raw': first_amount,
                'coin_units_per_coin': 100, 'explanation': '双方确认退回未履约的加购本金'}
            too_large = admin.post(proposals, {**payload, 'amount_raw': addon_paid + 100}, format='json')
            self.assertEqual(too_large.status_code, 400, too_large.data)
            self.assertFalse(payment.refund_proposals.exists())
            result = admin.post(proposals, payload, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            proposal_id = result.data['data']['id']
            decision = f'/api/orders/{stem}{proposal_id}/'
            provider_decision = {'accepted': True}
            if shortfall:
                terms = player.get(decision)
                self.assertEqual(terms.data['code'], 0, terms.data)
                details = terms.data['data']
                self.assertFalse(details['refund_executed'])
                field = 'wallet_or_deposit_deduction_raw' if cash_deposit else 'wallet_deduction_raw'
                self.assertEqual((details['coin_units_per_coin'], details['participants'][0][field]), (100, shortfall))
                if cash_deposit:
                    token = details['cash_deposit_consent_token']
                    self.assertRegex(token, r'^[a-f0-9]{64}$')
                    self.assertNotIn('cash_deposit_consent_token', self.client.get(decision).data['data'])
                    self.assertEqual(player.post(decision, provider_decision, format='json').status_code, 409)
                    self.assertEqual(player.post(decision, {**provider_decision, 'cash_deposit_consent_token': '0' * 64},
                                                 format='json').status_code, 409)
                    provider_decision['cash_deposit_consent_token'] = token
                    self.assertEqual(player.post(decision, provider_decision, format='json').data['code'], 0)
                    with transaction.atomic():
                        payment.refund_proposals.get(pk=proposal_id).decisions.filter(role='PROVIDER').update(cash_terms_digest='')
                        self.assertEqual(player.get(decision).status_code, 409)
                        self.assertEqual(player.post(decision, provider_decision, format='json').status_code, 409)
                        transaction.set_rollback(True)
            for actor, confirmation in ((self.client, {'accepted': True}), (player, provider_decision)):
                result = actor.post(decision, confirmation, format='json')
                self.assertEqual(result.data['code'], 0, result.data)
            execution = f'{proposals}{proposal_id}/execute/'
            receipt_url = f'{proposals}{proposal_id}/execution-receipt/'
            if deposit_due:
                from wallet.models import CashDepositTopup, get_platform_wallet

                source = CashDepositTopup.objects.get()
                initial_store_balance = get_platform_wallet().balance
                proposal = payment.refund_proposals.get(pk=proposal_id)
                provider_consent = proposal.decisions.get(role='PROVIDER')
                proposal.decisions.filter(pk=provider_consent.pk).update(cash_terms_digest='')
                try:
                    refused = admin.post(execution, {}, format='json')
                    self.assertEqual(refused.status_code, 400, refused.data)
                    self.assertEqual(refused.data['msg'], '百分位加购原退款承担确认凭证待核对')
                    self.assertFalse(payment.refund_records.exists())
                finally:
                    proposal.decisions.filter(pk=provider_consent.pk).update(cash_terms_digest=token)
                CashDepositTopup.objects.filter(pk=source.pk).update(reference_key='')
                try:
                    refused = admin.post(execution, {}, format='json')
                    self.assertEqual(refused.status_code, 400, refused.data)
                    self.assertFalse(payment.refund_records.exists())
                    self.assertEqual(payment.allocations.get().refunded_amount, 0)
                    provider_wallet.refresh_from_db()
                    self.wallet.refresh_from_db()
                    self.assertEqual((self.wallet.balance, provider_wallet.balance, provider_wallet.frozen_amount),
                                     (buyer_remaining, available_wallet, 500))
                    self.assertEqual(get_platform_wallet().balance, initial_store_balance)
                    self.assertEqual(source.profile.deposit_paid_hundredths, cash_deposit * 10)
                finally:
                    CashDepositTopup.objects.filter(pk=source.pk).update(reference_key=source.reference_key)
            if provider_wallet_due and not cash_deposit:
                allocations = list(payment.allocations.values_list('pk', 'refunded_amount', 'lot__remaining'))
                proposal = payment.refund_proposals.get(pk=proposal_id)
                altered = dict(proposal.precise_pending_plan, version=5)
                altered['wallet_or_deposit_deduction'] = altered.pop('wallet_deduction')
                payment.refund_proposals.filter(pk=proposal_id).update(precise_pending_plan=altered)
                try:
                    refused = admin.post(execution, {}, format='json')
                    self.assertEqual(refused.status_code, 400, refused.data)
                    self.assertEqual(refused.data['msg'], '百分位加购原退款承担确认凭证待核对')
                    self.assertFalse(payment.refund_records.exists())
                finally:
                    payment.refund_proposals.filter(pk=proposal_id).update(precise_pending_plan=proposal.precise_pending_plan)
                withheld = admin.post(execution, {}, format='json')
                self.assertEqual(withheld.status_code, 400, withheld.data)
                self.assertFalse(payment.refund_records.exists())
                self.assertEqual(list(payment.allocations.values_list('pk', 'refunded_amount', 'lot__remaining')),
                                 allocations)
                self.wallet.refresh_from_db()
                provider_wallet.refresh_from_db()
                self.assertEqual((self.wallet.balance, provider_wallet.balance), (buyer_remaining, provider_wallet_due - 1))
                self.assertEqual(provider_wallet.frozen_amount, 500)
                seed_available(1)
            result = admin.post(execution, {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            receipt = result.data['data']['execution_receipt']
            self.assertEqual((receipt['amount_raw'], receipt['wallet_amount'], receipt['coin_units_per_coin']),
                             (first_amount, first_amount, 100))
            self.assertEqual(admin.get(receipt_url).data['data']['execution_receipt'], receipt)
            refund = payment.refund_records.get()
            if provider_wallet_due:
                debit = refund.provider_transaction
                self.assertEqual((debit.wallet_id, debit.amount, debit.coin_units_per_coin, debit.tx_type),
                                 (provider_wallet.pk, -provider_wallet_due, 100, 'REFUND'))
                self.assertEqual((debit.balance_before, debit.balance_after), (provider_wallet_due, 0))
                self.assertEqual(result.data['data']['participants'][0]['wallet_deduction_raw'], provider_wallet_due)
                self.assertEqual(refund.proposal.participants.get().provider_transaction_id, debit.pk)
            if deposit_due:
                gap = refund.deposit_deficits.get()
                deposit_tx = gap.source_store_transaction
                self.assertEqual((gap.amount, gap.coin_units_per_coin, gap.remaining), (deposit_due, 100, deposit_due))
                self.assertEqual((deposit_tx.amount, deposit_tx.coin_units_per_coin, deposit_tx.tx_type),
                                 (-deposit_due, 100, 'DEPOSIT_INCOME'))
                self.assertEqual(result.data['data']['participants'][0]['deposit_deduction_raw'], deposit_due)
                gap.profile.refresh_from_db()
                self.assertEqual(gap.profile.deposit_paid_hundredths, cash_deposit * 10 - deposit_due)
                self.assertEqual(get_platform_wallet().balance, initial_store_balance - deposit_due)
                if not provider_wallet_due:
                    proof = refund.zero_wallet_evidence
                    self.assertEqual((proof.wallet_id, proof.balance, proof.frozen_amount), (provider_wallet.pk, 0, 500))
                    self.assertIsNone(refund.provider_transaction_id)
                with transaction.atomic():
                    Transaction.objects.filter(pk=deposit_tx.pk).update(coin_units_per_coin=10)
                    self.assertIsNone(admin.get(receipt_url).data['data']['execution_receipt'])
                    transaction.set_rollback(True)
                if deposit_due >= 10:
                    deposit_admin = self.native_points_staff('escort:deposit_topup')
                    topup_path = f'/api/admin/escorts/{gap.profile_id}/deposit-topups/'
                    supplement = {'amount': deposit_due // 10, 'reason': '隔离测试。依原分补押金缺口',
                        'reference': 'NATIVE-ADDON-DEP-REPAY', 'client_request_id': 'native-points-addon-deposit-repay'}
                    old_run = OrderAddonFundingReleaseRun.objects.get(refund=refund)
                    OrderAddonFundingReleaseRun.objects.filter(pk=old_run.pk).update(points_addon_hash='0' * 64)
                    try:
                        rejected = deposit_admin.post(topup_path, supplement, format='json')
                        self.assertNotEqual(rejected.data['code'], 0, rejected.data)
                        self.assertFalse(gap.cash_repayments.exists())
                        self.assertEqual(get_platform_wallet().balance, initial_store_balance - deposit_due)
                    finally:
                        OrderAddonFundingReleaseRun.objects.filter(pk=old_run.pk).update(
                            points_addon_hash=old_run.points_addon_hash)
                    paid = deposit_admin.post(topup_path, supplement, format='json')
                    self.assertEqual(paid.data['code'], 0, paid.data)
                    self.assertEqual(deposit_admin.post(topup_path, supplement, format='json').data['data'], paid.data['data'])
                    gap.refresh_from_db()
                    gap.profile.refresh_from_db()
                    self.assertEqual((gap.remaining_hundredths, gap.profile.deposit_paid_hundredths),
                                     (deposit_due % 10, cash_deposit * 10 - deposit_due % 10))
                    self.assertEqual(admin.get(receipt_url).data['data']['execution_receipt'], receipt)
            self.assertEqual((refund.buyer_transaction.amount, refund.buyer_transaction.coin_units_per_coin), (first_amount, 100))
            self.assertEqual(payment.allocations.get().refunded_amount, first_amount)
            run = OrderAddonFundingReleaseRun.objects.get(refund=refund)
            self.assertEqual((run.required_amount, run.allocated_before, run.released_amount, run.allocation_snapshot),
                             (0, 0, 0, []))
            self.assertFalse(run.releases.exists())
            self.wallet.refresh_from_db()
            self.assertEqual(self.wallet.balance, buyer_remaining + first_amount)
            self.assertFalse(order.refund_records.exists())
            self.assertEqual(order.points_redemption.payment.amount, -main_paid)
            resolved = admin.post(f'/api/admin/aftersales/{case_id}/resolve/', {'resolution': '加购已返款'}, format='json')
            self.assertEqual(resolved.data['code'], 0, resolved.data)
            if followup:
                next_request = 'native-points-addon-refund-followup'
                opening = {'order_id': order.pk, 'addon_payment_id': payment.pk,
                    'affected_provider_account_ids': [payment.intent.provider_id],
                    'affected_segment_ids': [payment.intent.segment_id],
                    'reason': '再次发现未履约的加购', 'client_request_id': next_request}
                with transaction.atomic():
                    case = AfterSale.objects.get(pk=case_id)
                    AfterSale.objects.filter(pk=case_id).update(history=case.history[:-1])
                    refused = admin.post('/api/admin/aftersales/open-negotiation/', opening, format='json')
                    self.assertNotEqual(refused.data['code'], 0, refused.data)
                    transaction.set_rollback(True)
                reopened = admin.post('/api/admin/aftersales/open-negotiation/', opening, format='json')
                self.assertEqual(reopened.data['code'], 0, reopened.data)
                self.assertEqual(reopened.data['data']['id'], case_id)
                next_terms = {**payload, 'request_id': 'native-points-addon-refund-second-terms',
                              'case_request_id': next_request, 'amount_raw': followup}
                refused = admin.post(proposals, {**next_terms, 'amount_raw': addon_paid - first_amount + 100}, format='json')
                self.assertEqual(refused.status_code, 400, refused.data)
                result = admin.post(proposals, next_terms, format='json')
                self.assertEqual(result.data['code'], 0, result.data)
                next_id = result.data['data']['id']
                for actor in (self.client, player):
                    result = actor.post(f'/api/orders/{stem}{next_id}/', {'accepted': True}, format='json')
                    self.assertEqual(result.data['code'], 0, result.data)
                next_execution = f'{proposals}{next_id}/execute/'
                result = admin.post(next_execution, {}, format='json')
                self.assertEqual(result.data['code'], 0, result.data)
                next_receipt = result.data['data']['execution_receipt']
                self.assertEqual((next_receipt['amount_raw'], result.data['data']['provider_income_retained_raw']),
                                 (followup, addon_retained))
                second = payment.refund_records.exclude(pk=refund.pk).get()
                self.assertEqual((second.proposal.precise_pending_plan['refunded_before'],
                                  second.proposal.precise_pending_plan['provider_income_before']), (first_amount, first_retained))
                self.assertEqual(second.proposal.precise_pending_plan['main_pending_deduction'], main_original_income - main_retained)
                later_run = OrderAddonFundingReleaseRun.objects.get(refund=second)
                self.assertEqual((later_run.points_addon_snapshot['kind'], later_run.points_addon_snapshot['previous_refund_id'],
                                  later_run.points_addon_snapshot['refunded_before']),
                                 ('NATIVE_PRINCIPAL_V3' if main_retained < main_original_income else 'NATIVE_PRINCIPAL_V2',
                                  refund.pk, first_amount))
                self.assertEqual(OrderAddonFundingReleaseRun.objects.get(pk=run.pk).points_addon_snapshot,
                                 run.points_addon_snapshot)
                self.assertEqual(payment.allocations.get().refunded_amount, returned)
                self.wallet.refresh_from_db()
                self.assertEqual(self.wallet.balance, buyer_remaining + returned)
                result = admin.post(f'/api/admin/aftersales/{case_id}/resolve/', {'resolution': '复查后结案'}, format='json')
                self.assertEqual(result.data['code'], 0, result.data)
                replay = admin.post(execution, {}, format='json')
                self.assertEqual((replay.data['data']['execution_receipt'], replay.data['data']['provider_income_retained_raw']),
                                 (receipt, first_retained))
                with transaction.atomic():
                    OrderAddonFundingReleaseRun.objects.filter(refund=second).update(points_addon_hash='b' * 64)
                    self.assertEqual(admin.get(receipt_url).data['data']['execution_receipt'], receipt)
                    self.assertIsNone(admin.get(f'{proposals}{next_id}/execution-receipt/').data['data']['execution_receipt'])
                    transaction.set_rollback(True)

            result = player.post(f'/api/orders/orders/{order.pk}/complete/',
                {'completion_image': screenshot()}, format='multipart')
            self.assertEqual(result.data['code'], 0, result.data)
            report = ProviderReport.objects.get(order=order)
            result = player.post(f'/api/wallet/reports/{report.pk}/images/',
                {'kind': 'RESULT', 'image': screenshot()}, format='multipart')
            self.assertEqual(result.data['code'], 0, result.data)
            result = player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            result = admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            report.refresh_from_db()
            matured = report.submitted_at + timedelta(hours=73)
            fee_url = f'/api/admin/orders/{order.pk}/platform-service-fee/'
            period_url = '/api/admin/orders/platform-service-fees/'
            month = {'month': timezone.localtime(matured).strftime('%Y-%m')}
            with mysql_settlement_time(matured):
                process_order(order.pk)
                process_order(order.pk)
                detail = admin.get(fee_url).data['data']
                period = admin.get(period_url, month).data['data']
                self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', fees))
                with transaction.atomic():
                    OrderAddonFundingReleaseRun.objects.filter(pk=run.pk).update(points_addon_hash='0' * 64)
                    self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                    self.assertEqual(admin.get(period_url, month).data['data']['status'], 'REVIEW')
                    self.assertIsNone(admin.get(receipt_url).data['data']['execution_receipt'])
                    transaction.set_rollback(True)
                with transaction.atomic():
                    Transaction.objects.filter(pk=refund.buyer_transaction_id).update(coin_units_per_coin=10)
                    self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                    transaction.set_rollback(True)
                if deposit_due:
                    with transaction.atomic():
                        orphaned_at = deposit_tx.created_at + timedelta(days=31)
                        with patch('django.utils.timezone.now', return_value=orphaned_at):
                            Transaction.objects.create(order=order, wallet=deposit_tx.wallet, amount=-1,
                                coin_units_per_coin=100, tx_type=Transaction.TxType.DEPOSIT_INCOME, balance_before=1,
                                balance_after=0, remark=deposit_tx.remark)
                        self.assertEqual(admin.get(receipt_url).data['data']['execution_receipt'], receipt)
                        self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                        self.assertEqual(period_revenue(orphaned_at, orphaned_at + timedelta(seconds=1))['invalid_order_ids'],
                                         [order.pk])
                        transaction.set_rollback(True)
            replay = admin.post(execution, {}, format='json')
            self.assertEqual(replay.data['data']['execution_receipt'], receipt, replay.data)
            self.assertEqual(admin.get(proposals).data['code'], 0)
            payment_list_url = f'/api/orders/{stem}'
            summary_url = f'/api/orders/orders/{order.pk}/addons/refund-proposals/'
            rounds = [(proposal_id, first_amount, receipt, first_retained)]
            if followup:
                rounds.insert(0, (next_id, followup, next_receipt, addon_retained))
            summary = [
                {'payment_id': payment.pk, 'proposal_id': round_id, 'status': 'ACCEPTED', 'my_accepted': True}
                for round_id, _, _, _ in rounds
            ]
            for round_id, amount, original_receipt, _ in rounds:
                self.assertEqual((original_receipt['amount_raw'], original_receipt['coin_units_per_coin'],
                                  original_receipt['wallet_amount'], original_receipt['wallet_coin_units_per_coin']),
                                 (amount, 100, amount, 100))
                result = admin.get(f'{proposals}{round_id}/execution-receipt/')
                self.assertEqual(result.status_code, 200, result.data)
                self.assertEqual(result.data['data']['execution_receipt'], original_receipt)
            for role, actor in (('BOSS', self.client), ('PROVIDER', player)):
                with self.subTest(role=role):
                    result = actor.get(summary_url)
                    self.assertEqual((result.status_code, result.data), (200, {'code': 0, 'data': summary}))
                    result = actor.get(payment_list_url)
                    self.assertEqual((result.status_code, result.data['code']), (200, 0), result.data)
                    rows = result.data['data']
                    self.assertEqual([row['id'] for row in rows], [row['proposal_id'] for row in summary])
                    for row, (round_id, amount, _, retained) in zip(rows, rounds, strict=True):
                        exact = actor.get(f'{payment_list_url}{round_id}/')
                        self.assertEqual((exact.status_code, exact.data), (200, {'code': 0, 'data': row}))
                        self.assertEqual((row['payment_id'], row['case_id'], row['amount_raw'],
                                          row['coin_units_per_coin'], row['provider_income_retained_raw'],
                                          row['refund_executed']),
                                         (payment.pk, case_id, amount, 100, retained, True))
            if followup:
                for actor, account in ((self.client, order.customer_account), (player, payment.intent.provider)):
                    with self.subTest(rejoined_role=account.account_type), transaction.atomic():
                        # Exercise the retired and readmitted account states within the existing rollback fixture.
                        membership = type(account).objects.filter(pk=account.pk)
                        retired_cycle = account.business_cycle + 1
                        membership.update(business_cycle=retired_cycle, license_membership_active=False)
                        for url in (summary_url, payment_list_url):
                            result = actor.get(url)
                            self.assertEqual(result.status_code, 401, result.data)
                        rejoined_cycle = retired_cycle + (account.account_type == 'PROVIDER')
                        membership.update(business_cycle=rejoined_cycle, license_membership_active=True)
                        rejoined = APIClient(HTTP_HOST=self.admin_host,
                            HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(membership.get())[0])
                        for url in (summary_url, payment_list_url):
                            result = actor.get(url)
                            self.assertEqual(result.status_code, 401, result.data)
                        result = rejoined.get(summary_url)
                        self.assertEqual((result.status_code, result.data), (200, {'code': 0, 'data': []}))
                        for url in (payment_list_url, *(f'{payment_list_url}{round_id}/' for round_id, _, _, _ in rounds)):
                            result = rejoined.get(url)
                            self.assertEqual(result.status_code, 404, result.data)
                            self.assertFalse(result.data.get('data'), result.data)
                        if account.account_type == 'PROVIDER':
                            from orders.points_service_payment import NATIVE_WALLET_MARKER
                            order.refresh_from_db()
                            damaged = {key: value for key, value in order.funding_terms.items()
                                       if key != NATIVE_WALLET_MARKER}
                            Order.objects.filter(pk=order.pk).update(funding_terms=damaged)
                            self.assertEqual(rejoined.get(summary_url).data['data'], [])
                        transaction.set_rollback(True)
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False):
                replay = admin.post(execution, {}, format='json')
                self.assertEqual(replay.data['data']['execution_receipt'], receipt, replay.data)
            self.assertTrue(pause_wallet_writes('native-points-addon-refund-replay'))
            replay = admin.post(execution, {}, format='json')
            self.assertEqual(replay.data['data']['execution_receipt'], receipt, replay.data)
            if followup:
                replay = admin.post(next_execution, {}, format='json')
                self.assertEqual((replay.data['data']['execution_receipt'], replay.data['data']['provider_income_retained_raw']),
                                 (next_receipt, addon_retained))
            self.assertTrue(resume_wallet_writes('native-points-addon-refund-replay', expected_coin_units=100))
            self.assertEqual(payment.refund_records.count(), 2 if followup else 1)
            if provider_wallet_due:
                provider_wallet.refresh_from_db()
                self.assertEqual(provider_wallet.balance, 0)
                self.assertEqual(provider_wallet.frozen_amount, 500)
                self.assertEqual(provider_wallet.transactions.filter(tx_type='REFUND').count(), 1)
                with transaction.atomic():
                    Transaction.objects.filter(pk=debit.pk).update(coin_units_per_coin=10)
                    self.assertIsNone(admin.get(receipt_url).data['data']['execution_receipt'])
                    self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                    transaction.set_rollback(True)
                with transaction.atomic():
                    with patch('django.utils.timezone.now', return_value=debit.created_at):
                        orphan = Transaction.objects.create(wallet=provider_wallet, amount=-1, coin_units_per_coin=100,
                            tx_type=Transaction.TxType.REFUND, balance_before=1, balance_after=0, remark=debit.remark)
                    self.assertIsNone(admin.get(receipt_url).data['data']['execution_receipt'])
                    self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                    orphaned_at = debit.created_at + timedelta(days=31)
                    Transaction.objects.filter(pk=orphan.pk).update(created_at=orphaned_at)
                    self.assertEqual(admin.get(receipt_url).data['data']['execution_receipt'], receipt)
                    self.assertEqual(period_revenue(orphaned_at, orphaned_at + timedelta(seconds=1))['invalid_order_ids'],
                                     [order.pk])
                    transaction.set_rollback(True)
            paid_at, refunded_at = payment.buyer_transaction.created_at, refund.buyer_transaction.created_at
            self.assertEqual(service_payment_cost(order, paid_at, refunded_at)['provider'], addon_original_income)
            first_end = second.buyer_transaction.created_at if followup else refunded_at + timedelta(seconds=1)
            self.assertEqual(service_payment_cost(order, refunded_at, first_end)['provider'], -first_amount)
            self.assertEqual(period_revenue(refunded_at, first_end)['refunded_units'], first_amount // 10)
            if followup:
                self.assertEqual(service_payment_cost(order, first_end, first_end + timedelta(seconds=1))['provider'], -followup)
            with transaction.atomic():
                orphaned_at = refunded_at + timedelta(days=31)
                with patch('django.utils.timezone.now', return_value=orphaned_at):
                    Transaction.objects.create(wallet=self.wallet, amount=100, coin_units_per_coin=100, tx_type='REFUND',
                        balance_before=self.wallet.balance, balance_after=self.wallet.balance + 100,
                        remark=f'订单 {order.order_no} 加购退款')
                orphan = period_revenue(orphaned_at, orphaned_at + timedelta(seconds=1))
                self.assertEqual((orphan['refunded_units'], orphan['invalid_order_ids']), (None, [order.pk]))
                transaction.set_rollback(True)
            ledger = list(order.transactions.filter(tx_type__in=['PAY', 'INCOME', 'SHOP_INCOME'])
                .order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin'))
            self.assertEqual(ledger, [('PAY', -main_paid, 100),
                                     *([('INCOME', main_retained, 100)] if main_retained else []),
                                     *([('INCOME', addon_retained, 100)] if addon_retained else []),
                                     ('SHOP_INCOME', shop_income, 100)])
            settlement = payment.settlements.get()
            self.assertEqual(settlement.amount, addon_retained)
            self.assertEqual(bool(settlement.income_transaction_id), bool(addon_retained))
            order.refresh_from_db()
            assignment = order.providers.get()
            main_person = order.points_settlement.persons.get()
            self.assertEqual(verified_initial_person(order, assignment), (True, main_person))
            recipient = get_wallet(account=assignment.provider_account, user=assignment.provider, create=False)
            clearance = addon_clearance(assignment.provider.escort_profile, recipient, now=matured)
            self.assertEqual((clearance['pending'], clearance['needs_review'], clearance['income_transaction_ids']),
                             (0, False, [settlement.income_transaction_id] if addon_retained else []))
            consumption = OrderAddonConsumption.objects.get(payment=payment)
            self.assertEqual(consumption.refunded_principal_units, returned // 10)
            self.assertFalse(PointLedger.objects.filter(order=order, kind='ORDER_POINTS_RETURN').exists())
            if returned == addon_paid:
                self.assertEqual(consumption.awarded_points, 0)
                self.assertEqual(order.platform_service_fees.get(addon_settlement=settlement).status, 'NOT_DUE')
            order_api = f'/api/orders/orders/{order.pk}/'
            shown = admin.get(f'/api/admin/orders/{order.pk}/').data['data']
            self.assertEqual((shown['provider_income'], shown['shop_income'], shown['coin_units_per_coin']),
                             (main_retained + addon_retained, shop_income, 100))
            breakdown = player.get(order_api + 'settlement-breakdown/').data['data']
            self.assertEqual((breakdown['coin_units_per_coin'], breakdown['totals']['posted_income_raw'],
                              breakdown['totals']['main_net_income_raw'], breakdown['totals']['addon_net_income_raw']),
                             (100, main_retained + addon_retained, main_retained, addon_retained))
            if 0 < main_retained < main_original_income:
                with transaction.atomic():
                    Transaction.objects.filter(pk=main_person.income_transaction_id).update(amount=main_retained + 1)
                    self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                    self.assertEqual(verified_initial_person(order, assignment), (True, None))
                    transaction.set_rollback(True)
                with transaction.atomic():
                    Transaction.objects.filter(pk=main_person.income_transaction_id).update(
                        created_at=matured - timedelta(minutes=1))
                    self.assertEqual(admin.get(fee_url).data['data']['status'], 'REVIEW')
                    self.assertEqual(verified_initial_person(order, assignment), (True, None))
                    transaction.set_rollback(True)
            self.assertEqual(list(order.platform_service_fees.order_by('pk').values_list(
                'payment_id', 'net_original_coin_hundredths', 'fee_coin_hundredths')),
                [(order.points_redemption.payment_id, main_original, main_original // 100),
                 (payment.buyer_transaction_id, addon_paid - returned, (addon_paid - returned) // 100)])
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('ACCRUED', fees))

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True,
                       NEGOTIATION_REFUND_EXECUTION_ENABLED=True)
    def test_points_refund_before_settlement_accrues_on_the_actual_assets_returned(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from common.mysql_test_support import mysql_settlement_time
        from engagement.confirmation import process_order
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from orders.tests.test_release_flow import screenshot
        from stores.db import transaction
        from wallet.models import ProviderReport

        self.store = self.second
        PlatformServiceFeeTests.authorize_store(self)
        self.create_paid_order(commission_rate=64)
        with store_context(self.second), TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            order = self.order
            assignment = order.providers.get()
            admin = self.native_points_staff('order:view', 'order:refund', 'support:edit', 'report:view',
                                             'report:audit', 'order:platform_fee_view')
            player = APIClient(HTTP_HOST=self.admin_host,
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(assignment.provider_account)[0])
            order_api = f'/api/orders/orders/{order.pk}/'
            result = player.post(order_api + 'start/', {'entry_image': screenshot()}, format='multipart')
            self.assertEqual(result.data['code'], 0, result.data)
            result = admin.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order.pk, 'affected_provider_account_ids': [assignment.provider_account_id],
                'reason': '原服务协商按实退款', 'client_request_id': 'points-fee-before-case',
            }, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            case_api = f"/api/admin/aftersales/{result.data['data']['id']}/"
            result = admin.post(case_api + 'negotiation-proposal/', {
                'request_id': 'points-fee-before-terms', 'expected_version': 0, 'refund_units': 3000,
                'provider_terms': [{'account_id': assignment.provider_account_id, 'retained_units': 1600}],
                'coin_units_per_coin': 10, 'explanation': '原价部分退回并保留已履约收益',
            }, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            proposal_id = result.data['data']['id']
            for actor in (self.client, player):
                result = actor.post(order_api + 'negotiation-proposal/',
                    {'proposal_id': proposal_id, 'accepted': True}, format='json')
                self.assertEqual(result.data['code'], 0, result.data)
            execution = {'proposal_id': proposal_id, 'client_request_id': 'points-fee-before-execute'}
            result = admin.post(case_api + 'negotiation-execution/', execution, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            refund = order.refund_records.get().points_refund
            self.assertEqual((refund.coin_transaction.amount, refund.points_ledger.amount,
                              refund.redemption.group_points_hundredths, refund.redemption.group_coin_units),
                             (2000, 5000, 10000, 2000))
            report = ProviderReport.objects.get(order=order)
            for kind in ('COMPLETION', 'RESULT'):
                result = player.post(f'/api/wallet/reports/{report.pk}/images/',
                    {'kind': kind, 'image': screenshot()}, format='multipart')
                self.assertEqual(result.data['code'], 0, result.data)
            result = player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            result = admin.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            report.refresh_from_db()
            mature = max(report.submitted_at, refund.created_at) + timedelta(hours=73)
            with mysql_settlement_time(mature), patch('django.utils.timezone.now', return_value=mature):
                process_order(order.pk)
                process_order(order.pk)
            fee = order.platform_service_fees.get()
            self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                              fee.fee_coin_hundredths, fee.payment_id),
                             (100000, 70000, 700, refund.redemption.payment_id))
            self.assertFalse(fee.reversals.exists())
            # 按原付款单位核对实际收益。
            income_rows = order.transactions.filter(tx_type='INCOME')
            self.assertTrue(income_rows.exists())
            for tx in income_rows:
                self.assertEqual(tx.coin_units_per_coin, 10)
            path = f'/api/admin/orders/{order.pk}/platform-service-fee/'
            with patch('django.utils.timezone.now', return_value=fee.settled_at + timedelta(seconds=1)):
                detail = admin.get(path).data['data']
                self.assertEqual((detail['status'], detail['fee_coins'], detail['fee_coin_hundredths']), ('ACCRUED', 7, 700))
                with transaction.atomic():
                    PointLedger.objects.filter(pk=refund.points_ledger_id).update(amount=4999)
                    detail = admin.get(path).data['data']
                    self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
                    transaction.set_rollback(True)
                with transaction.atomic():
                    order.transactions.filter(tx_type='INCOME').update(coin_units_per_coin=100)
                    detail = admin.get(path).data['data']
                    self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
                    transaction.set_rollback(True)

    def test_new_selected_discounted_points_quote_rejects_unfunded_provider_share(self):
        self.create_paid_order(commission_rate=7, wallet_cutover=True, native_price=150, native_point_value=10,
                               native_coupon_discount=10, expect_principal_shortfall=True)

    def test_new_selected_discounted_points_order_returns_paid_assets_and_coupon_before_start(self):
        from coupons.models import UserCoupon
        from stores.db import transaction

        self.create_paid_order(commission_rate=20, wallet_cutover=True, native_price=150, native_point_value=10,
                               native_coupon_discount=10)
        with store_context(self.second):
            admin = self.native_points_staff('order:view', 'order:refund')
            path = f'/api/admin/orders/{self.order.pk}/'
            preview = admin.get(path + 'refund-preview/').data['data']
            self.assertEqual((preview['refund_equivalent_units'], preview['refund_coin_units'],
                              preview['refund_points_hundredths']), (1400, 1300, 10000))
            data = {'reason': '开打前全退实付本金和积分', 'client_request_id': 'native-discount-points-full-refund',
                    'refund_amount': 1300, 'coin_units_per_coin': 100, 'plan_token': preview['plan_token']}
            with transaction.atomic():
                UserCoupon.objects.filter(pk=self.native_coupon.pk).update(order=None)
                blocked = admin.post(path + 'refund/', data, format='json')
                self.assertNotEqual(blocked.data['code'], 0, blocked.data)
                self.assertFalse(self.order.refund_records.exists())
                self.assertFalse(self.order.transactions.filter(tx_type='REFUND').exists())
                transaction.set_rollback(True)
            result = admin.post(path + 'refund/', data, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            self.assertEqual(admin.post(path + 'refund/', data, format='json').data['code'], 0)
            ledger = list(self.order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin'))
            self.assertEqual(ledger, [('PAY', -1300, 100), ('REFUND', 1300, 100)])
            self.native_coupon.refresh_from_db()
            self.assertEqual(self.native_coupon.status, UserCoupon.Status.UNUSED)
            self.profile.refresh_from_db()
            self.assertEqual(self.profile.points_balance, 15000)
            reuse = self.client.post('/api/orders/create/', {**self.native_create_data,
                'client_request_id': 'native-points-coupon-reused'}, format='json')
            self.assertEqual(reuse.data['code'], 0, reuse.data)
            self.native_coupon.refresh_from_db()
            self.assertEqual((self.native_coupon.status, self.native_coupon.order_id),
                             (UserCoupon.Status.USED, reuse.data['data']['id']))
            self.assertEqual(admin.post(path + 'refund/', data, format='json').data['code'], 0)
            with transaction.atomic():
                UserCoupon.objects.filter(pk=self.native_coupon.pk).update(order=self.order)
                occupied = admin.post(path + 'refund/', data, format='json')
                self.assertEqual(occupied.data['errorCode'], 'REFUND_LEDGER_INCOMPLETE', occupied.data)
                transaction.set_rollback(True)
            with transaction.atomic():
                saved = self.order.refund_records.get()
                saved.benefit_effects['order_coupon_results'] = []
                saved.save(update_fields=['benefit_effects'])
                damaged = admin.post(path + 'refund/', data, format='json')
                self.assertEqual(damaged.data['errorCode'], 'REFUND_LEDGER_INCOMPLETE', damaged.data)
                transaction.set_rollback(True)

    def assert_native_settlement(self, *, basis, paid, provider, shop):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from rest_framework.exceptions import ValidationError
        from common.mysql_test_support import mysql_settlement_time
        from console.deposit_points_clearance import verified_initial_person
        from console.roi_period import service_payment_cost
        from engagement.confirmation import process_order
        from orders.models import OrderPointsSettlement
        from orders.points_business_access import service_order
        from orders.points_report import verified_report_snapshot
        from orders.points_service_payment import NATIVE_SPLIT_MARKER
        from orders.points_transfer_refund_access import transfer_capture
        from orders.tests.test_release_flow import screenshot
        from stores.db import transaction
        from wallet.models import ProviderReport

        with store_context(self.second), TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            assignment = self.order.providers.get()
            with transaction.atomic(), service_order(self.order.pk, phase='report'):
                share = verified_report_snapshot(self.order, assignment.provider_account_id, assignment.provider_id)
                self.assertEqual(share.incoming_basis, basis)
            player = APIClient(HTTP_HOST='xa.esports.club',
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(assignment.provider_account)[0])
            for action, key in (('start', 'entry_image'), ('complete', 'completion_image')):
                result = player.post(f'/api/orders/orders/{self.order.pk}/{action}/', {key: screenshot()}, format='multipart')
                self.assertEqual(result.data['code'], 0, (action, result.data))
                if action == 'start':
                    with self.assertRaisesMessage(ValidationError, '百分位转单分账尚未接通'):
                        with transaction.atomic(), transfer_capture(self.order.pk):
                            self.fail('原生百分位积分单不能从旧转单入口修改资金份额')
            report = ProviderReport.objects.get(order=self.order)
            result = player.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'RESULT', 'image': screenshot()}, format='multipart')
            self.assertEqual(result.data['code'], 0, result.data)
            result = player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            admin = self.native_points_staff('dashboard:view', 'report:view', 'report:audit', 'order:view')
            report_url = f'/api/admin/reports/{report.pk}/'
            result = admin.post(report_url + 'approve/', {}, format='json')
            self.assertEqual(result.data['code'], 0, result.data)
            report.refresh_from_db()
            matured = report.submitted_at + timedelta(hours=73)
            with mysql_settlement_time(matured), patch('django.utils.timezone.now', return_value=matured):
                process_order(self.order.pk)
                process_order(self.order.pk)
            ledger = list(self.order.transactions.filter(tx_type__in=['PAY', 'INCOME', 'SHOP_INCOME'])
                          .order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin'))
            self.assertEqual(ledger, [('PAY', -paid, 100), ('INCOME', provider, 100), ('SHOP_INCOME', shop, 100)])
            settlement = OrderPointsSettlement.objects.get(order=self.order)
            self.assertEqual((settlement.persons.get().income_transaction.amount, settlement.store_transaction.amount),
                             (provider, shop))
            self.order.refresh_from_db()
            self.assertEqual(verified_initial_person(self.order, assignment), (True, settlement.persons.get()))
            paid_at = settlement.redemption.payment.created_at
            self.assertEqual(service_payment_cost(self.order, paid_at, paid_at + timedelta(seconds=1)),
                             {'provider': provider, 'referral': 0, 'gift_compensation': 0, 'coin_units_per_coin': 100})
            console = admin.get(report_url).data['data']
            self.assertEqual((console['payout_amount'], console['coin_units_per_coin']), (provider, 100))
            report_list = player.get('/api/wallet/reports/', {'order_id': self.order.pk}).data['data']
            self.assertEqual((report_list[0]['payout_amount'], report_list[0]['coin_units_per_coin']), (provider, 100))
            order_url = f'/api/admin/orders/{self.order.pk}/'
            shown = admin.get(order_url).data['data']
            self.assertEqual((shown['provider_income'], shown['shop_income'], shown['coin_units_per_coin']),
                             (provider, shop, 100))
            with transaction.atomic():
                current = Order.objects.get(pk=self.order.pk)
                current.funding_terms[NATIVE_SPLIT_MARKER]['provider_income'] += 1
                current.save(update_fields=['funding_terms'])
                self.assertIsNone(admin.get(report_url).data['data']['payout_amount'])
                self.assertIsNone(admin.get(order_url).data['data']['shop_income'])
                self.assertIsNone(service_payment_cost(current, paid_at, paid_at + timedelta(seconds=1)))
                self.assertEqual(verified_initial_person(current, assignment), (True, None))
                transaction.set_rollback(True)
            with transaction.atomic():
                current = Order.objects.get(pk=self.order.pk)
                current.funding_terms.pop(NATIVE_SPLIT_MARKER)
                current.save(update_fields=['funding_terms'])
                payout = admin.get(report_url).data['data']['payout_amount']
                legacy_equivalent = provider % 10 == 0 and self.order.original_amount == settlement.redemption.deal_units
                self.assertEqual(payout, provider if legacy_equivalent else None)
                transaction.set_rollback(True)

    def test_assigned_points_refund_uses_current_wallet_and_preserves_original_composition(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from django.db import close_old_connections

        from orders.points_service_refund import ASSIGNED_CUTOVER_KEY
        from orders.refunds import request_fingerprint
        from wallet.book_write_gate import admit_wallet_write
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        self.create_paid_order()
        with store_context(self.second):
            original = Transaction.objects.get(order=self.order, tx_type='PAY')
            allocation = self.order.funding_allocations.get()
            self.assertEqual((original.amount, original.coin_units_per_coin, allocation.amount), (-4000, 10, 4000))
            pause_id = 'assigned-points-refund-cutover'
            self.assertTrue(pause_wallet_writes(pause_id))
            self.assertTrue(convert_live_wallets(pause_request_id=pause_id)['changed'])
            self.assertTrue(resume_wallet_writes(pause_id, expected_coin_units=100))
            staff = make_console_user(['order:refund', 'order:view'])
            account = get_or_create_account_for_legacy_user(staff)
            staff.admin_membership.account = account
            staff.admin_membership.save(update_fields=['account'])
            token = issue_account_tokens(account)[0]
            admin = APIClient(HTTP_HOST=self.admin_host, HTTP_AUTHORIZATION='Bearer ' + token)
            quote_path = f'/api/admin/orders/{self.order.pk}/refund-preview/'
            preview = admin.get(quote_path)
            self.assertEqual(preview.data['code'], 0, preview.data)
            quote = preview.data['data']
            self.assertEqual((quote.get('order_id'), quote.get('eligible'), quote.get('refund_amount'),
                              quote.get('coin_units_per_coin'), quote.get('refund_points_hundredths')),
                             (self.order.pk, True, 40000, 100, 10000))
            path = quote_path.replace('refund-preview/', 'refund/')
            data = {'reason': '已核对原支付退回积分和本金', 'client_request_id': 'assigned-points-cutover-cancel',
                    'refund_amount': 40000, 'coin_units_per_coin': 100}
            refused = admin.post(path, data, format='json')
            self.assertEqual(refused.data.get('errorCode'), 'REFUND_PLAN_CHANGED', refused.data)
            authorized = {**data, 'plan_token': quote['plan_token']}
            self.assertTrue(pause_wallet_writes('assigned-points-refund-write'))
            blocked = admin.post(path, authorized, format='json')
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'))
            self.assertTrue(resume_wallet_writes('assigned-points-refund-write', expected_coin_units=100))
            with patch('orders.points_service_refund.change_points', side_effect=RuntimeError('模拟积分退款失败')):
                with self.assertRaises(RuntimeError):
                    admin.post(path, authorized, format='json')
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.profile.points_balance), (40000, 5000))
            self.assertFalse(OrderRefund.objects.filter(order=self.order).exists())

            admitted = Barrier(2)

            def admit_together():
                admit_wallet_write()
                admitted.wait(timeout=15)

            def send_original():
                close_old_connections()
                try:
                    client = APIClient(HTTP_HOST=self.admin_host, HTTP_AUTHORIZATION='Bearer ' + token)
                    return client.post(path, authorized, format='json')
                finally:
                    close_old_connections()

            with patch('wallet.book_write_gate.admit_wallet_write', side_effect=admit_together) as admit:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(send_original)
                    second = pool.submit(send_original)
                    result, concurrent = first.result(timeout=25), second.result(timeout=25)
            self.assertEqual(admit.call_count, 2)
            self.assertEqual(result.data['code'], 0, result.data)
            self.assertEqual(concurrent.data['code'], 0, concurrent.data)
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            self.order.refresh_from_db()
            allocation.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.profile.points_balance, self.order.payment_status,
                              allocation.refunded_amount, allocation.lot.remaining), (80000, 15000, 'REFUNDED', 4000, 80000))
            posted = OrderPointsRefund.objects.select_related('refund', 'coin_transaction').get(refund__order=self.order)
            self.assertEqual((posted.coin_units, posted.points_hundredths, posted.refund.amount,
                              posted.coin_transaction.amount, posted.coin_transaction.coin_units_per_coin),
                             (4000, 10000, 4000, 40000, 100))
            self.assertEqual(posted.refund.request_fingerprint, request_fingerprint(4000, data['reason']))
            record = result.data['data']['refund_summary']['records'][0]
            self.assertEqual((record['amount'], record['wallet_credit'], record['points_return_hundredths']),
                             (40000, {'amount': 40000, 'coin_units_per_coin': 100,
                                      'transaction_id': posted.coin_transaction_id}, 10000))
            buyer = self.client.get(f'/api/orders/orders/{self.order.pk}/')
            buyer_record = buyer.data['data']['refund_summary']['records'][0]
            self.assertEqual((buyer_record['wallet_credit'], buyer_record['points_return_hundredths']),
                             (record['wallet_credit'], 10000))
            self.assertTrue(pause_wallet_writes('assigned-points-refund-replay'))
            repeated = admin.post(path, data, format='json')
            self.assertEqual(repeated.data['code'], 0, repeated.data)
            self.assertEqual(repeated.data['data']['refund_summary']['records'][0], record)
            effects = posted.refund.benefit_effects
            OrderRefund.objects.filter(pk=posted.refund_id).update(
                benefit_effects={key: value for key, value in effects.items() if key != ASSIGNED_CUTOVER_KEY})
            no_marker = self.client.get(f'/api/orders/orders/{self.order.pk}/').data['data']['refund_summary']['records'][0]
            self.assertEqual((no_marker['wallet_credit'], no_marker['points_return_hundredths']), (None, None))
            self.assertEqual(admin.post(path, data, format='json').data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
            OrderRefund.objects.filter(pk=posted.refund_id).update(benefit_effects=effects)
            Transaction.objects.filter(pk=posted.coin_transaction_id).update(coin_units_per_coin=10)
            damaged = admin.post(path, data, format='json')
            self.assertEqual(damaged.data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE', damaged.data)
            self.assertEqual(OrderPointsRefund.objects.filter(refund__order=self.order).count(), 1)
            self.assertEqual(PointLedger.objects.filter(order=self.order, kind='ORDER_POINTS_RETURN').count(), 1)
            corrupted = self.client.get(f'/api/orders/orders/{self.order.pk}/')
            damaged_record = corrupted.data['data']['refund_summary']['records'][0]
            self.assertEqual((damaged_record['wallet_credit'], damaged_record['points_return_hundredths']), (None, None))

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
        GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False, GRAB_COMMITTED_OPENING_ENABLED=True,
        GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
        PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, ORDER_TIMEOUT_NOTICE_RECOVERY_ENABLED=True)
    def test_legacy_points_single_grab_timeout_returns_original_principal_after_conversion(self):
        self.exercise_legacy_points_grab_timeout()

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True, GRAB_TEAM_WINDOW_ENABLED=True,
        GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False, GRAB_COMMITTED_OPENING_ENABLED=True,
        GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
        PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, ORDER_TIMEOUT_NOTICE_RECOVERY_ENABLED=True)
    def test_legacy_points_team_grab_timeout_returns_original_principal_after_conversion(self):
        self.exercise_legacy_points_grab_timeout(team=True)

    def exercise_legacy_points_grab_timeout(self, *, team=False):
        from datetime import timedelta

        from common.mysql_test_support import mysql_settlement_time
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import period_revenue
        from orders.models import OrderGrabSingleRoundState, OrderGrabTeamRoundState
        from orders.points_service_refund import GRAB_TIMEOUT_KEYS, verify_refund_history_locked
        from orders.settlement import SettlementError
        from orders.tasks import finalize_single_grab, finalize_team_grab, open_committed_grab_order
        from site_messages.models import OrderTimeoutNotice
        from stores.db import transaction
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        resolver = finalize_team_grab if team else finalize_single_grab
        state_model = OrderGrabTeamRoundState if team else OrderGrabSingleRoundState
        with patch.object(open_committed_grab_order, 'delay') as enqueue:
            self.create_paid_order(auto_grab=True, team_grab=team)
        enqueue.assert_called_once_with(self.order.pk)
        with store_context(self.second):
            self.assertEqual(open_committed_grab_order.run(self.order.pk), 'OPENED')
            state = state_model.objects.get(round__pool__order=self.order)
            self.assertEqual(state.round.pool.required_provider_count, 2 if team else 1)
            payment = self.order.transactions.get(tx_type='PAY')
            self.assertEqual((payment.amount, payment.coin_units_per_coin), (-4000, 10))
            self.assertTrue(pause_wallet_writes('single-grab-timeout-points-conversion'))
            due = state.round.total_deadline + timedelta(seconds=1)
            with mysql_settlement_time(due):
                self.assertEqual(resolver.run(self.order.pk, state.round_id), 'WALLET_BOOK_WRITE_PAUSED')
            self.assertFalse(self.order.refund_records.exists())
            self.assertFalse(OrderTimeoutNotice.objects.filter(order=self.order).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='single-grab-timeout-points-conversion')['changed'])
            self.assertTrue(resume_wallet_writes('single-grab-timeout-points-conversion', expected_coin_units=100))
            with mysql_settlement_time(due), patch('django.utils.timezone.now', return_value=due - timedelta(seconds=1)):
                with self.assertRaisesRegex(SettlementError, '数据库与应用时钟'):
                    resolver.run(self.order.pk, state.round_id)
            self.assertFalse(self.order.refund_records.exists())
            with mysql_settlement_time(due):
                self.assertEqual(resolver.run(self.order.pk, state.round_id), 'CANCELLED')
                self.assertEqual(resolver.run(self.order.pk, state.round_id), 'CANCELLED')
            self.order.refresh_from_db()
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            self.assertEqual((self.order.status, self.order.payment_status, self.wallet.balance, self.profile.points_balance),
                             ('CANCELLED', 'REFUNDED', 80000, 15000))
            returned = OrderPointsRefund.objects.get(refund__order=self.order)
            credit = returned.coin_transaction
            self.assertEqual((returned.coin_units, credit.amount, credit.coin_units_per_coin, returned.points_hundredths),
                             (4000, 40000, 100, 10000))
            notice = OrderTimeoutNotice.objects.get(order=self.order)
            self.assertEqual((notice.refund_id, notice.refunded_to_wallet, notice.refunded_points),
                             (returned.refund_id, True, True))
            self.assertIsNotNone(notice.message_id)
            self.assertEqual(self.order.status_logs.filter(action='AUTO_CANCEL').count(), 1)
            self.assertEqual(PointLedger.objects.filter(order=self.order, kind='ORDER_POINTS_RETURN').count(), 1)
            source = self.order.funding_allocations.get()
            self.assertEqual((source.amount, source.refunded_amount, source.lot.remaining), (4000, 4000, 80000))
            with transaction.atomic():
                self.assertEqual(verify_refund_history_locked(returned.refund_id).pk, returned.pk)
            self.assertEqual(verify_refund_wallet_event(returned.refund).pk, credit.pk)
            report = period_revenue(payment.created_at, due + timedelta(seconds=1))
            self.assertEqual((report['paid_units'], report['refunded_units'], report['refunded_points_hundredths']),
                             (4000, 4000, 10000))

        detail = self.client.get(f'/api/orders/orders/{self.order.pk}/').data['data']['refund_summary']['records'][0]
        self.assertEqual(detail['wallet_credit'], {'amount': 40000, 'coin_units_per_coin': 100, 'transaction_id': credit.pk})
        self.assertEqual(detail['points_return_hundredths'], 10000)
        with override_settings(GRAB_SINGLE_WINDOW_ENABLED=False, GRAB_TEAM_WINDOW_ENABLED=False, GRAB_COMMITTED_OPENING_ENABLED=False):
            old_detail = self.client.get(f'/api/orders/orders/{self.order.pk}/').data['data']['refund_summary']['records'][0]
            self.assertEqual((old_detail['wallet_credit'], old_detail['points_return_hundredths']),
                             (detail['wallet_credit'], 10000))
        closed = self.client.post(f'/api/orders/orders/{self.order.pk}/cancel/',
                                  {'client_request_id': 'not-the-timeout', 'reason': '再次查看'}, format='json')
        self.assertEqual(closed.data.get('data'), {'status': 'CANCELLED'}, closed.data)
        with store_context(self.second):
            effects = dict(returned.refund.benefit_effects)
            effects.pop(GRAB_TIMEOUT_KEYS[self.order.required_provider_count])
            OrderRefund.objects.filter(pk=returned.refund_id).update(benefit_effects=effects)
            Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10, amount=4000,
                                                              balance_after=credit.balance_before + 4000)
            unknown = period_revenue(payment.created_at, due + timedelta(seconds=1))
            self.assertEqual((unknown['refunded_units'], unknown['refunded_points_hundredths']), (None, None))
        disputed = self.client.get(f'/api/orders/orders/{self.order.pk}/').data['data']['refund_summary']['records'][0]
        self.assertEqual((disputed['wallet_credit'], disputed['points_return_hundredths']), (None, None))

    def test_owner_cancels_legacy_points_single_grab_after_wallet_conversion(self):
        self.assert_owner_cancels_legacy_points_grab(team=False)

    def test_owner_cancels_legacy_points_team_grab_after_wallet_conversion(self):
        self.assert_owner_cancels_legacy_points_grab(team=True)

    def test_staff_refunds_original_points_review_application_after_wallet_conversion(self):
        self.assert_staff_points_review_refund(convert=True)

    def test_staff_refunds_original_points_review_application_in_legacy_wallet(self):
        self.assert_staff_points_review_refund(convert=False)

    def test_staff_refunds_points_review_requested_during_open_round(self):
        self.assert_staff_points_review_refund(convert=True, boundary=True)

    def test_staff_refunds_legacy_points_review_when_pool_never_opened(self):
        self.assert_staff_points_review_refund(convert=True, unopened=True)

    def test_staff_refunds_original_team_points_review_after_wallet_conversion(self):
        self.assert_staff_points_review_refund(convert=True, team=True)

    def test_staff_refunds_team_points_review_when_pool_never_opened(self):
        self.assert_staff_points_review_refund(convert=True, team=True, unopened=True)

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_TEAM_WINDOW_ENABLED=True,
        GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False, GRAB_COMMITTED_OPENING_ENABLED=True,
        GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
        PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, CUSTOMER_CANCEL_NOTICE_RECOVERY_ENABLED=True)
    def assert_staff_points_review_refund(self, *, convert, boundary=False, unopened=False, team=False):
        from datetime import timedelta
        from common.mysql_test_support import mysql_settlement_time
        from console.models import AdminAuditLog
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import period_revenue
        from orders import grab_opening_intent
        from orders.grab_review import mark_round_review
        from orders.grab_round_opening import cutoff_bounds
        from orders.models import OrderGrabReviewCancellation, OrderGrabSingleRoundState, OrderGrabTeamRoundState
        from orders.tasks import open_committed_grab_order
        from site_messages.models import CustomerCancellationNotice
        from stores.db import transaction
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        with patch.object(open_committed_grab_order, 'delay') as enqueue:
            self.create_paid_order(auto_grab=True, team_grab=team)
        enqueue.assert_called_once_with(self.order.pk)
        with store_context(self.second):
            round_states = OrderGrabTeamRoundState if team else OrderGrabSingleRoundState
            if unopened:
                grab_opening_intent.observe_committed_payment(self.order.pk)
                observed, precision, identity = grab_opening_intent._clock_observation()
                with patch.object(grab_opening_intent, '_clock_observation',
                                  return_value=(observed, precision + 1, identity)):
                    self.assertEqual(open_committed_grab_order.run(self.order.pk), 'REVIEW')
                self.assertFalse(round_states.objects.filter(round__pool__order=self.order).exists())
                state = None
            else:
                self.assertEqual(open_committed_grab_order.run(self.order.pk), 'OPENED')
                state = round_states.objects.select_related('round').get(round__pool__order=self.order)
                if not boundary:
                    mark_round_review(state, '本轮登记时间待客服核对')
            admin = self.native_points_staff('order:dispatch', 'order:refund')
            self.assertTrue(pause_wallet_writes('staff-points-review-conversion'))
        cancel = f'/api/orders/orders/{self.order.pk}/cancel/'
        buyer_body = {'reason': '请核对并取消原抢单', 'client_request_id': 'buyer-points-grab-review'}
        review_time = None
        if boundary:
            with store_context(self.second):
                review_time = cutoff_bounds(state.round, 'PARKED')[0]
                with mysql_settlement_time(review_time), patch('django.utils.timezone.now', return_value=review_time):
                    asked = self.client.post(cancel, buyer_body, format='json')
        else:
            asked = self.client.post(cancel, buyer_body, format='json')
        self.assertEqual(asked.data.get('data'), {'status': 'PENDING'}, asked.data)
        path = f'/api/admin/grab-reviews/{self.order.pk}/actions/'
        body = {'action': 'CANCEL', 'reason': '核对原本金和积分后办理取消', 'client_request_id': 'staff-points-grab-review'}
        paused = admin.post(path, body, format='json')
        self.assertEqual(paused.data.get('errorCode'), 'WALLET_BOOK_WRITE_PAUSED', paused.data)
        with store_context(self.second):
            application = OrderGrabReviewCancellation.objects.get(order=self.order)
            if state:
                state.refresh_from_db()
                self.assertEqual(state.status, 'OPEN' if boundary else 'REVIEW')
            else:
                from orders.models import OrderGrabPoolSnapshot
                self.assertFalse(OrderGrabPoolSnapshot.objects.filter(order=self.order).exists())
            self.assertEqual((application.request_key, application.status), (buyer_body['client_request_id'], 'PENDING'))
            self.assertFalse(self.order.refund_records.exists())
            self.assertFalse(CustomerCancellationNotice.objects.filter(order=self.order).exists())
            self.assertFalse(AdminAuditLog.objects.filter(resource='grab-review', object_id=str(self.order.pk)).exists())
            units = 100 if convert else 10
            if convert:
                self.assertTrue(convert_live_wallets(pause_request_id='staff-points-review-conversion')['changed'])
            self.assertTrue(resume_wallet_writes('staff-points-review-conversion', expected_coin_units=units))
            if team and unopened:
                Order.objects.filter(pk=self.order.pk).update(required_provider_count=1)
                try:
                    wrong_seats = admin.post(path, {**body, 'client_request_id': 'staff-points-bad-seats'}, format='json')
                    self.assertEqual(wrong_seats.status_code, 409, wrong_seats.data)
                    self.assertFalse(self.order.refund_records.exists())
                finally:
                    Order.objects.filter(pk=self.order.pk).update(required_provider_count=2)
        if review_time:
            audited_at = review_time + timedelta(seconds=1)
            with store_context(self.second), mysql_settlement_time(audited_at), patch('django.utils.timezone.now', return_value=audited_at):
                result = admin.post(path, body, format='json')
        else:
            result = admin.post(path, body, format='json')
        self.assertEqual((result.status_code, result.data['code']), (200, 0), result.data)
        with store_context(self.second):
            audit = AdminAuditLog.objects.filter(resource='grab-review', object_id=str(self.order.pk)).get()
            self.assertEqual(audit.request_body, body)
            refund = OrderPointsRefund.objects.get(redemption__order=self.order)
            self.assertEqual((refund.coin_units, refund.coin_transaction.amount, refund.coin_transaction.coin_units_per_coin,
                              refund.points_hundredths), (4000, 400 * units, units, 10000))
            application.refresh_from_db()
            self.assertEqual(application.status, 'CANCELLED')
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.profile.points_balance), (800 * units, 15000))
            self.assertEqual(verify_refund_wallet_event(refund.refund).pk, refund.coin_transaction_id)
            paid_at = refund.redemption.payment.created_at
            revenue = period_revenue(paid_at, refund.coin_transaction.created_at + timedelta(seconds=1))
            self.assertEqual((revenue['paid_units'], revenue['refunded_units'], revenue['refunded_points_hundredths']),
                             (4000, 4000, 10000))
            notice = CustomerCancellationNotice.objects.get(order=self.order)
            self.assertEqual((notice.review_audit_id, notice.wallet_transaction_id, notice.message.recipient_account_id),
                             (audit.pk, refund.coin_transaction_id, self.account.pk))
            if convert:
                self.assertTrue(pause_wallet_writes('staff-points-review-replay'))
        repeated = admin.post(path, body, format='json')
        self.assertEqual(repeated.data, result.data)
        changed = admin.post(path, {**body, 'reason': '改用其他退款原因'}, format='json')
        self.assertEqual(changed.status_code, 409, changed.data)
        if convert:
            with self.settings(WALLET_BOOK_WRITE_GATE_ENABLED=False, GRAB_SINGLE_WINDOW_ENABLED=False,
                               GRAB_TEAM_WINDOW_ENABLED=False):
                self.assertEqual(admin.post(path, body, format='json').data, result.data)
            with store_context(self.second), transaction.atomic():
                if state:
                    state.refresh_from_db()
                    state.ranking_snapshot['review_phase'] = 'PARKED'
                    state.save(update_fields=['ranking_snapshot'])
                else:
                    from orders.models import OrderGrabPoolOpeningIntent
                    OrderGrabPoolOpeningIntent.objects.filter(order=self.order).update(reason='已损坏的原未开池原因')
                damaged_phase = admin.post(path, body, format='json')
                self.assertEqual(damaged_phase.data['errorCode'], 'REFUND_RECEIPT_REVIEW', damaged_phase.data)
                transaction.set_rollback(True)
            with store_context(self.second), transaction.atomic():
                OrderGrabReviewCancellation.objects.filter(pk=application.pk).update(request_key='other-buyer-application')
                damaged = admin.post(path, body, format='json')
                self.assertEqual(damaged.data['errorCode'], 'REFUND_RECEIPT_REVIEW', damaged.data)
                detail = self.client.get(f'/api/orders/orders/{self.order.pk}/').data['data']
                self.assertIsNone(detail['refund_summary']['records'][0]['wallet_credit'])
                transaction.set_rollback(True)
            with store_context(self.second), transaction.atomic():
                audit.request_body = {**body, 'reason': '已损坏的原审计'}
                audit.save(update_fields=['request_body'])
                damaged_audit = admin.post(path, body, format='json')
                self.assertEqual(damaged_audit.data['errorCode'], 'REFUND_RECEIPT_REVIEW', damaged_audit.data)
                transaction.set_rollback(True)
            if unopened:
                from orders.points_grab_review_refund import MARKER
                with store_context(self.second), transaction.atomic():
                    original_refund = refund.refund
                    original_refund.benefit_effects.pop(MARKER)
                    original_refund.save(update_fields=['benefit_effects'])
                    credit = refund.coin_transaction
                    Transaction.objects.filter(pk=credit.pk).update(amount=4000, coin_units_per_coin=10,
                        balance_after=credit.balance_before + 4000)
                    misclassified = admin.post(path, body, format='json')
                    self.assertEqual(misclassified.data['errorCode'], 'REFUND_RECEIPT_REVIEW', misclassified.data)
                    transaction.set_rollback(True)
            with store_context(self.second), transaction.atomic():
                from console.models import AdminMembership
                membership = AdminMembership.objects.get(account_id=audit.operator_account_id)
                role = membership.roles.get()
                role.permissions = ['order:dispatch']
                role.save(update_fields=['permissions'])
                self.assertEqual(admin.post(path, body, format='json').status_code, 403)
                transaction.set_rollback(True)

    @override_settings(GAME_COMMISSION_PAYMENT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_TEAM_WINDOW_ENABLED=True,
        GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False, GRAB_COMMITTED_OPENING_ENABLED=True,
        GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
        PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, CUSTOMER_CANCEL_NOTICE_RECOVERY_ENABLED=True)
    def assert_owner_cancels_legacy_points_grab(self, *, team):
        from datetime import timedelta
        from time import sleep

        from common.mysql_test_support import mysql_settlement_time
        from console.payroll_refund_performance import verify_refund_wallet_event
        from console.roi_period import period_revenue
        from orders.models import OrderGrabReceiptProbe, OrderGrabSingleRoundState, OrderGrabTeamRoundState
        from orders.points_service_refund import GRAB_CANCEL_KEYS
        from orders.tasks import open_committed_grab_order
        from site_messages.models import CustomerCancellationNotice, OrderTimeoutNotice
        from wallet.models import get_platform_wallet
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        with patch.object(open_committed_grab_order, 'delay') as enqueue:
            self.create_paid_order(auto_grab=True, team_grab=team)
        enqueue.assert_called_once_with(self.order.pk)
        with store_context(self.second):
            self.assertTrue(self.order.commission_allocation_pending)
            self.assertEqual(open_committed_grab_order.run(self.order.pk), 'OPENED')
            state_class = OrderGrabTeamRoundState if team else OrderGrabSingleRoundState
            round_state = state_class.objects.select_related('round').get(round__pool__order=self.order)
            self.assertEqual(round_state.status, 'OPEN')
            original = Transaction.objects.get(order=self.order, tx_type='PAY')
            self.assertEqual((original.amount, original.coin_units_per_coin), (-4000, 10))
            pause_id = 'points-grab-owner-conversion'
            self.assertTrue(pause_wallet_writes(pause_id))
        # Let the receipt's conservative clock bound follow the observed opening.
        sleep(.15)
        path = f'/api/orders/orders/{self.order.pk}/cancel/'
        payload = {'reason': '等待中取消并退回原付款', 'client_request_id': 'points-grab-owner-cancel'}
        blocked = self.client.post(path, payload, format='json')
        self.assertEqual((blocked.status_code, blocked.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        with store_context(self.second):
            receipt = OrderGrabReceiptProbe.objects.get(round_id=round_state.round_id, kind='BOSS_CANCEL')
            self.assertEqual((receipt.request_key, receipt.state), (payload['client_request_id'], 'BEFORE'))
            self.assertFalse(self.order.refund_records.exists())
            self.assertFalse(CustomerCancellationNotice.objects.filter(order=self.order).exists())
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            self.assertEqual((self.wallet.balance, self.profile.points_balance), (4000, 5000))
            self.assertTrue(convert_live_wallets(pause_request_id=pause_id)['changed'])
            self.assertTrue(resume_wallet_writes(pause_id, expected_coin_units=100))
            orphan = Transaction.objects.create(order=self.order, wallet=get_platform_wallet(), tx_type='REFUND',
                amount=1, balance_before=0, balance_after=1, coin_units_per_coin=100)
        inconsistent = self.client.post(path, payload, format='json')
        self.assertEqual((inconsistent.status_code, inconsistent.data.get('errorCode')), (409, 'REFUND_LEDGER_INCOMPLETE'))
        with store_context(self.second):
            self.assertFalse(self.order.refund_records.exists())
            Transaction.objects.filter(pk=orphan.pk).update(status=Transaction.Status.FAILED)
        if team:
            overdue = round_state.round.total_deadline + timedelta(seconds=1)
            with store_context(self.second), mysql_settlement_time(overdue), patch('django.utils.timezone.now', return_value=overdue):
                result = self.client.post(path, payload, format='json')
        else:
            result = self.client.post(path, payload, format='json')
        self.assertEqual((result.status_code, result.data['code']), (200, 0), result.data)
        with store_context(self.second):
            self.order.refresh_from_db()
            self.wallet.refresh_from_db()
            self.profile.refresh_from_db()
            self.assertEqual((self.order.status, self.order.payment_status, self.wallet.balance, self.profile.points_balance),
                             ('CANCELLED', 'REFUNDED', 80000, 15000), result.data)
            refund = OrderPointsRefund.objects.select_related('coin_transaction').get(refund__order=self.order)
            self.assertEqual((refund.coin_units, refund.coin_transaction.amount,
                              refund.coin_transaction.coin_units_per_coin, refund.points_hundredths),
                             (4000, 40000, 100, 10000))
            source = self.order.funding_allocations.select_related('lot').get()
            self.assertEqual((source.amount, source.refunded_amount, source.lot.remaining), (4000, 4000, 80000))
            self.assertEqual(verify_refund_wallet_event(refund.refund).pk, refund.coin_transaction_id)
            revenue = period_revenue(original.created_at, refund.coin_transaction.created_at + timedelta(seconds=1))
            self.assertEqual((revenue['paid_units'], revenue['refunded_units'], revenue['refunded_points_hundredths']),
                             (4000, 4000, 10000))
            self.assertFalse(OrderTimeoutNotice.objects.filter(order=self.order).exists())
            notice = CustomerCancellationNotice.objects.get(order=self.order)
            self.assertEqual((notice.receipt_id, notice.wallet_transaction_id, notice.message.recipient_account_id),
                             (receipt.pk, refund.coin_transaction_id, self.account.pk))
            self.assertTrue(notice.refunded_points)
            self.assertEqual(result.data['data']['wallet_credit'], {'amount': 40000, 'coin_units_per_coin': 100,
                                                                 'transaction_id': refund.coin_transaction_id})
            self.assertEqual(result.data['data']['points_return_hundredths'], 10000)
            self.assertTrue(pause_wallet_writes('points-grab-owner-replay'))
            if team:
                round_state.refresh_from_db()
                key = GRAB_CANCEL_KEYS[2]
                self.assertEqual(round_state.ranking_snapshot[key], refund.refund_id)
                round_state.ranking_snapshot[key] = refund.refund_id + 1
                round_state.save(update_fields=['ranking_snapshot'])
                try:
                    bad_round = self.client.post(path, payload, format='json')
                    self.assertEqual(bad_round.data['errorCode'], 'REFUND_RECEIPT_REVIEW', bad_round.data)
                finally:
                    round_state.ranking_snapshot[key] = refund.refund_id
                    round_state.save(update_fields=['ranking_snapshot'])
                Transaction.objects.filter(pk=original.pk).update(created_at=refund.coin_transaction.created_at + timedelta(seconds=1))
                try:
                    bad_payment = self.client.post(path, payload, format='json')
                    self.assertEqual(bad_payment.data['errorCode'], 'REFUND_RECEIPT_REVIEW', bad_payment.data)
                finally:
                    Transaction.objects.filter(pk=original.pk).update(created_at=original.created_at)
                from orders.tests.factories import make_order
                unrelated = make_order(self.order.customer, service=self.order.service)
                OrderRefund.objects.filter(pk=refund.refund_id).update(order=unrelated)
                try:
                    missing = self.client.post(path, payload, format='json')
                    self.assertEqual(missing.data['errorCode'], 'REFUND_RECEIPT_REVIEW', missing.data)
                finally:
                    OrderRefund.objects.filter(pk=refund.refund_id).update(order=self.order)
        repeated = self.client.post(path, payload, format='json')
        self.assertEqual(repeated.data, result.data)
        with self.settings(GRAB_SINGLE_WINDOW_ENABLED=False, GRAB_TEAM_WINDOW_ENABLED=False):
            self.assertEqual(self.client.post(path, payload, format='json').data, result.data)
        wrong_reason = self.client.post(path, {**payload, 'reason': '改变原取消原因'}, format='json')
        self.assertEqual((wrong_reason.status_code, wrong_reason.data.get('errorCode')), (409, 'REQUEST_ID_CONFLICT'))
        wrong_key = self.client.post(path, {**payload, 'client_request_id': 'new-cancel-after-payment'}, format='json')
        self.assertEqual((wrong_key.status_code, wrong_key.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'))
        with store_context(self.second):
            Order.objects.filter(pk=self.order.pk).update(payment_status=Order.PaymentStatus.PAID)
        wrong_status = self.client.post(path, payload, format='json')
        self.assertEqual((wrong_status.status_code, wrong_status.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'))
        with store_context(self.second):
            Order.objects.filter(pk=self.order.pk).update(payment_status=Order.PaymentStatus.REFUNDED)
            credit = refund.coin_transaction
            effects = refund.refund.benefit_effects
            marker = GRAB_CANCEL_KEYS[self.order.required_provider_count]
            OrderRefund.objects.filter(pk=refund.refund_id).update(
                benefit_effects={key: value for key, value in effects.items() if key != marker})
            Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10, amount=4000,
                balance_after=credit.balance_before + 4000)
        misclassified = self.client.get(f'/api/orders/orders/{self.order.pk}/').data['data']['refund_summary']['records'][0]
        self.assertEqual((misclassified['wallet_credit'], misclassified['points_return_hundredths']), (None, None))
        with store_context(self.second):
            OrderRefund.objects.filter(pk=refund.refund_id).update(benefit_effects=effects)
            Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=100, amount=credit.amount,
                balance_after=credit.balance_after)
            OrderGrabReceiptProbe.objects.filter(pk=receipt.pk).update(actor_business_cycle=None)
        damaged = self.client.post(path, payload, format='json')
        self.assertEqual((damaged.status_code, damaged.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'))
        with store_context(self.second):
            self.assertEqual(self.order.refund_records.count(), 1)
            self.assertEqual(CustomerCancellationNotice.objects.filter(order=self.order).count(), 1)
