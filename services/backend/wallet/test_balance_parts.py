"""老板钱包三类可用余额必须来自真实资金批次，而非累计充值字段。"""
from io import BytesIO
from tempfile import TemporaryDirectory
from unittest import skipUnless

from django.db import connection
from django.test import TransactionTestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from common import integration_gates
from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import PointFundingLot, RechargePackage
from orders.tests.factories import make_console_user, make_provider, make_service
from wallet.models import IdempotencyKey, RechargeRecord, Transaction, Wallet
from wallet.services import get_wallet


@override_settings(
    LEGACY_FORCE_AUTH_COMPAT=False,
    REQUIRE_RECHARGE_PROOF=True,
    REQUIRE_ORDER_EVIDENCE_IMAGES=True,
    KOOK_ENABLED=False,
    WECOM_DISPATCH_ENABLED=False,
)
class WalletBalancePartsTest(TransactionTestCase):
    def setUp(self):
        from engagement.services import config as membership_config
        membership_config()
        self.media = TemporaryDirectory(prefix='pilot-wallet-parts-')
        self.addCleanup(self.media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=self.media.name))
        self.boss = ClubAccount.objects.create_account(
            username='isolated-wallet-parts-boss', account_type='BOSS',
        )
        self.staff = make_console_user([
            'wallet:view', 'wallet:recharge', 'wallet:adjust',
            'order:view', 'order:cancel', 'order:refund',
        ])
        self.staff_account = get_or_create_account_for_legacy_user(self.staff)
        self.staff.admin_membership.account = self.staff_account
        self.staff.admin_membership.save(update_fields=['account'])
        self.owner = APIClient()
        self.owner.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.boss)[0])
        self.operator = APIClient()
        self.operator.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.staff_account)[0])
        self.provider = make_provider(deposit_mode='CASH', deposit_paid=40000)
        self.provider_account = get_or_create_account_for_legacy_user(self.provider)
        self.provider.escort_profile.account = self.provider_account
        self.provider.escort_profile.save(update_fields=['account'])
        self.wallet = get_wallet(account=self.boss)
        RechargePackage.objects.create(amount=1000, gift_amount=100, active=True)
        self.sequence = 0

    def next_id(self, label):
        self.sequence += 1
        return f'wallet-parts-{label}-{self.sequence}'

    def recharge(self, amount=1000, gift=100):
        image = BytesIO()
        Image.new('RGB', (2, 2), 'white').save(image, format='PNG')
        from django.core.files.uploadedfile import SimpleUploadedFile
        response = self.operator.post('/api/admin/wallets/recharge/', {
            'account_id': self.boss.pk,
            'amount': amount,
            'gift_amount': gift,
            'trade_no': self.next_id('receipt'),
            'client_request_id': self.next_id('recharge'),
            'proof_image': SimpleUploadedFile('receipt.png', image.getvalue(), content_type='image/png'),
        }, format='multipart')
        self.assertEqual(response.data['code'], 0, response.data)

    def adjust(self, amount, kind):
        response = self.operator.post(f'/api/admin/wallets/{self.wallet.pk}/adjust/', {
            'amount': amount,
            'balance_kind': kind,
            'remark': '隔离资金批次调账',
            'client_request_id': self.next_id('adjust'),
        }, format='json')
        self.assertEqual(response.data['code'], 0, response.data)

    def pay(self, amount):
        service = make_service(name='隔离三类余额服务', price=amount)
        response = self.owner.post('/api/orders/create/', {
            'service_id': service.pk,
            'provider_id': self.provider_account.pk,
            'client_request_id': self.next_id('order'),
        }, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']['id']

    def assertParts(self, balance, prepaid, gift, compensation):
        expected = {
            'balance': balance,
            'prepaid_balance': prepaid,
            'gift_balance': gift,
            'compensation_balance': compensation,
        }
        info_response = self.owner.get('/api/wallet/info/')
        history_response = self.owner.get('/api/wallet/transactions/')
        self.assertEqual(info_response.data['code'], 0, info_response.data)
        self.assertEqual(history_response.data['code'], 0, history_response.data)
        for response in (info_response, history_response):
            actual = {key: response.data['data'][key] for key in expected}
            self.assertEqual(actual, expected)
            self.assertEqual(
                sum(actual[key] for key in ('prepaid_balance', 'gift_balance', 'compensation_balance')),
                actual['balance'],
            )

    def test_recharge_payment_and_cancel_refund_restore_original_parts(self):
        self.recharge(amount=1000, gift=100)
        self.assertParts(1100, 1000, 100, 0)
        order_id = self.pay(500)
        self.assertParts(600, 500, 100, 0)
        preview = self.operator.get(f'/api/admin/orders/{order_id}/refund-preview/')
        self.assertEqual(preview.data['code'], 0, preview.data)
        refunded = self.operator.post(f'/api/admin/orders/{order_id}/refund/', {
            'reason': '隔离三类余额退款',
            'plan_token': preview.data['data']['plan_token'],
            'client_request_id': self.next_id('refund'),
        }, format='json')
        self.assertEqual(refunded.data['code'], 0, refunded.data)
        self.assertParts(1100, 1000, 100, 0)

    @integration_gates.ordinary_settlement
    def test_compensation_and_gift_share_the_existing_fifo_and_refund_ledger(self):
        self.recharge(amount=1000, gift=100)
        self.adjust(300, PointFundingLot.Kind.COMPENSATION)
        self.adjust(50, PointFundingLot.Kind.GIFT)
        self.assertParts(1450, 1000, 150, 300)
        order_id = self.pay(1200)
        self.assertParts(250, 0, 50, 200)
        preview = self.operator.get(f'/api/admin/orders/{order_id}/refund-preview/')
        self.assertEqual(preview.data['code'], 0, preview.data)
        refunded = self.operator.post(f'/api/admin/orders/{order_id}/refund/', {
            'reason': '隔离三类余额退款',
            'plan_token': preview.data['data']['plan_token'],
            'client_request_id': self.next_id('refund'),
        }, format='json')
        self.assertEqual(refunded.data['code'], 0, refunded.data)
        self.assertParts(1450, 1000, 150, 300)

    def test_negative_adjustment_reconciles_tracked_lots_immediately(self):
        self.recharge(amount=1000, gift=100)
        self.adjust(300, PointFundingLot.Kind.COMPENSATION)
        self.adjust(-250, PointFundingLot.Kind.PREPAID)
        self.assertParts(1150, 750, 100, 300)

    def test_hundredths_adjustment_debits_a_legacy_lot_and_recovers_the_original_receipt(self):
        self.recharge()
        original = RechargeRecord.objects.get(account=self.boss)
        lot = PointFundingLot.objects.get(account=self.boss, source_key=f'recharge:{original.pk}')
        Wallet.objects.filter(pk=self.wallet.pk).update(coin_units_per_coin=100, balance=11000,
                                                         total_recharge=10000, total_gift=1000)
        endpoint = f'/api/admin/wallets/{self.wallet.pk}/adjust/'
        intent = {'amount': -1, 'balance_kind': 'PREPAID', 'remark': '核对旧批次差额',
                  'client_request_id': self.next_id('hundredths-adjust')}

        mismatch = self.operator.post(endpoint, intent, format='json')
        self.assertEqual(mismatch.status_code, 409, mismatch.data)
        self.assertFalse(IdempotencyKey.objects.filter(request_id=intent['client_request_id']).exists())
        intent['coin_units_per_coin'] = 100
        response = self.operator.post(endpoint, intent, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        receipt = response.data['data']
        self.assertEqual((receipt['balance'], receipt['coin_units_per_coin']), (10999, 100))
        self.assertParts(10999, 9999, 1000, 0)
        lot.refresh_from_db()
        self.assertEqual((lot.remaining, lot.gift_remaining, lot.coin_units_per_coin), (10999, 1000, 100))
        self.assertEqual((original.recharge_tx.amount, original.recharge_tx.coin_units_per_coin), (1000, 10))

        credit = {**intent, 'amount': 7, 'balance_kind': 'COMPENSATION', 'client_request_id': self.next_id('credit-tail')}
        posted = self.operator.post(endpoint, credit, format='json')
        self.assertEqual(posted.data['code'], 0, posted.data)
        self.assertParts(11006, 9999, 1000, 7)
        compensating = PointFundingLot.objects.get(account=self.boss, kind=PointFundingLot.Kind.COMPENSATION)
        self.assertEqual((compensating.remaining, compensating.coin_units_per_coin), (7, 100))
        exact_retry = self.operator.post(endpoint, intent, format='json')
        self.assertTrue(exact_retry.data['replayed'], exact_retry.data)
        self.assertEqual(exact_retry.data['data'], receipt)
        duplicate = self.operator.post(endpoint, {**intent, 'amount': -2}, format='json')
        self.assertEqual(duplicate.status_code, 409, duplicate.data)
        self.assertEqual(list(Transaction.objects.filter(wallet=self.wallet, tx_type='ADJUST').order_by('pk').values_list(
            'amount', 'balance_before', 'balance_after', 'coin_units_per_coin')), [(-1, 11000, 10999, 100), (7, 10999, 11006, 100)])

    def test_hundredths_default_payment_and_refund_restore_each_original_lot(self):
        from django.utils import timezone
        from console.dispatch_original_facts import main_order_original_net
        from engagement.models import ClubOperationConfig, DefaultPaymentPointsSnapshot, DefaultPaymentSource
        from orders.models import Order, OrderRefund

        self.recharge(amount=1, gift=0)
        self.recharge(amount=10, gift=0)
        old_lot, second_lot = list(PointFundingLot.objects.filter(account=self.boss).order_by('pk'))
        Wallet.objects.filter(pk=self.wallet.pk).update(coin_units_per_coin=100, balance=110, total_recharge=110)
        adjusted = self.operator.post(f'/api/admin/wallets/{self.wallet.pk}/adjust/', {
            'amount': -9, 'coin_units_per_coin': 100, 'remark': '隔离核对旧批次零头', 'client_request_id': self.next_id('trim'),
        }, format='json')
        self.assertEqual(adjusted.data['code'], 0, adjusted.data)

        ClubOperationConfig.objects.update_or_create(pk=1, defaults={'points_enabled': True, 'base_points_rate': 100})
        service = make_service(name='核对百分位默认付款', price=10)
        purchase = {'service_id': service.pk, 'provider_id': self.provider_account.pk,
                    'client_request_id': self.next_id('hundredths-order')}
        PointFundingLot.objects.filter(pk=second_lot.pk).update(gift_remaining=None)
        unknown = self.owner.post('/api/orders/quote/', purchase, format='json')
        self.assertEqual(unknown.status_code, 400, unknown.data)
        PointFundingLot.objects.filter(pk=second_lot.pk).update(gift_remaining=0)
        quote = self.owner.post('/api/orders/quote/', purchase, format='json')
        self.assertEqual(quote.data['code'], 0, quote.data)
        quoted = quote.data['data']
        self.assertEqual((quoted['amount'], quoted['original_amount'], quoted['wallet_balance'],
                          quoted['coin_units_per_coin'], quoted['balance_sufficient']), (100, 100, 101, 100, True))
        purchase.update(coin_units_per_coin=quoted['coin_units_per_coin'], expected_amount=quoted['amount'],
            expected_quote={field: quoted[field] for field in ('original_amount', 'boss_discount', 'promo_discount', 'coupon_discount')})
        changed = {**purchase, 'expected_quote': {**purchase['expected_quote'], 'boss_discount': 1}}
        stale_breakdown = self.owner.post('/api/orders/create/', changed, format='json')
        self.assertEqual(stale_breakdown.data['errorCode'], 'PRICE_CHANGED', stale_breakdown.data)
        paid = self.owner.post('/api/orders/create/', purchase, format='json')
        self.assertEqual(paid.data['code'], 0, paid.data)
        order_id = paid.data['data']['id']
        replay = self.owner.post('/api/orders/create/', purchase, format='json')
        self.assertEqual(replay.data['errorCode'], 'FUND_ALREADY_PROCESSED', replay.data)
        self.assertEqual(replay.data['fundResult'], paid.data)
        lookup = self.owner.post('/api/orders/create/resolve/', {
            'client_request_id': purchase['client_request_id'], 'payload': purchase,
        }, format='json')
        self.assertEqual(lookup.data['data']['fundResult'], paid.data)
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.original_amount, order.amount), (10, 10))
        self.assertParts(1, 1, 0, 0)
        snapshot = DefaultPaymentPointsSnapshot.objects.get(order_id=order_id)
        self.assertEqual(snapshot.coin_units_per_coin, 100)
        sources = DefaultPaymentSource.objects.filter(snapshot=snapshot).order_by('allocation__lot_id')
        self.assertEqual(list(sources.values_list('allocation__lot_id', 'amount', 'refunded_amount')),
                         [(old_lot.pk, 1, 0), (second_lot.pk, 99, 0)])
        self.assertEqual(list(order.point_allocations.order_by('lot_id').values_list('points_amount', flat=True)), [0, 10])
        payment = Transaction.objects.get(wallet=self.wallet, order_id=order_id, tx_type='PAY')
        self.assertEqual(paid.data['data']['payment'],
                         {'amount': 100, 'coin_units_per_coin': 100, 'transaction_id': payment.pk})
        conflict = self.owner.post('/api/orders/create/', {**purchase, 'coin_units_per_coin': 10}, format='json')
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT', conflict.data)
        self.assertEqual((payment.amount, payment.coin_units_per_coin, payment.balance_before, payment.balance_after),
                         (-100, 100, 101, 1))
        preview_path = f'/api/admin/orders/{order_id}/refund-preview/'
        preview = self.operator.get(preview_path)
        self.assertEqual(preview.data['code'], 0, preview.data)
        refund_path = f'/api/admin/orders/{order_id}/refund/'
        request = {'reason': '隔离核对百分位原批次退款', 'plan_token': preview.data['data']['plan_token'],
                   'client_request_id': self.next_id('refund-hundredths')}
        for _ in range(2):
            returned = self.operator.post(refund_path, request, format='json')
            self.assertEqual(returned.data['code'], 0, returned.data)
        self.assertParts(101, 101, 0, 0)
        self.assertEqual(list(sources.values_list('allocation__lot_id', 'refunded_amount')),
                         [(old_lot.pk, 1), (second_lot.pk, 99)])
        self.assertEqual(list(PointFundingLot.objects.filter(pk__in=(old_lot.pk, second_lot.pk))
            .order_by('pk').values_list('remaining', 'coin_units_per_coin')), [(1, 100), (100, 100)])
        refund = Transaction.objects.get(wallet=self.wallet, order_id=order_id, tx_type='REFUND')
        self.assertEqual(OrderRefund.objects.get(order_id=order_id).amount, 10)
        self.assertEqual((refund.amount, refund.coin_units_per_coin, refund.balance_before, refund.balance_after),
                         (100, 100, 1, 101))
        order.refresh_from_db()
        fact = main_order_original_net(order, as_of=timezone.now())
        self.assertEqual((fact.original_units, fact.refunded_equivalent_units, fact.net_units), (10, 10, 0))
        Transaction.objects.filter(pk=refund.pk).update(coin_units_per_coin=10)
        invalid = self.operator.post(refund_path, request, format='json')
        self.assertEqual(invalid.status_code, 409, invalid.data)
        self.assertParts(101, 101, 0, 0)

    def test_default_payment_wallet_unit_change_refuses_old_quote_and_recovers_a_committed_request(self):
        from orders.models import Order

        self.recharge(amount=100, gift=0)
        service = make_service(name='原单位订单核对', price=10)
        path = '/api/orders/create/'
        submitted = {'service_id': service.pk, 'provider_id': self.provider_account.pk,
                     'expected_amount': 10, 'client_request_id': self.next_id('unit-10-paid')}
        old = self.owner.post(path, submitted, format='json')
        self.assertEqual(old.data['code'], 0, old.data)
        future = {**submitted, 'client_request_id': self.next_id('unit-10-quote')}
        quote = self.owner.post('/api/orders/quote/', future, format='json')
        self.assertEqual(quote.data['data']['amount'], 10)

        Wallet.objects.filter(pk=self.wallet.pk).update(coin_units_per_coin=100, balance=900, total_recharge=1000)
        denied = self.owner.post(path, future, format='json')
        self.assertEqual((denied.status_code, denied.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'), denied.data)
        self.assertFalse(IdempotencyKey.objects.filter(account=self.boss, request_id=future['client_request_id']).exists())
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Wallet.objects.get(pk=self.wallet.pk).balance, 900)

        replay = self.owner.post(path, submitted, format='json')
        self.assertEqual(replay.data['errorCode'], 'FUND_ALREADY_PROCESSED', replay.data)
        self.assertEqual(replay.data['fundResult'], old.data)
        fresh = self.owner.post(path, {**future, 'coin_units_per_coin': 100, 'expected_amount': 100}, format='json')
        self.assertEqual(fresh.data['code'], 0, fresh.data)
        self.assertEqual(list(Transaction.objects.filter(wallet=self.wallet, tx_type='PAY').order_by('pk')
            .values_list('amount', 'coin_units_per_coin')), [(-10, 10), (-100, 100)])

    @skipUnless(connection.vendor == 'mysql', 'Requires disposable MySQL row locks')
    def test_default_payment_rechecks_quote_after_waiting_for_wallet_unit_change(self):
        from concurrent.futures import ThreadPoolExecutor
        from time import monotonic, sleep
        from django.db import close_old_connections
        from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
        from orders.models import Order
        from stores.db import transaction

        require_disposable_mysql(connection)
        self.recharge(amount=100, gift=0)
        service = make_service(name='核对锁内钱包单位', price=10)
        path = '/api/orders/create/'
        body = {'service_id': service.pk, 'provider_id': self.provider_account.pk,
                'client_request_id': self.next_id('wallet-units-competing-checkout')}
        quote = self.owner.post('/api/orders/quote/', body, format='json')
        body['expected_amount'] = quote.data['data']['amount']
        token = issue_account_tokens(self.boss)[0]

        def submit():
            close_old_connections()
            try:
                return APIClient(HTTP_AUTHORIZATION='Bearer ' + token).post(path, body, format='json')
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as worker:
            with transaction.atomic():
                wallet = Wallet.objects.select_for_update().get(pk=self.wallet.pk)
                attempt = worker.submit(submit)
                deadline = monotonic() + 8
                while monotonic() < deadline and not attempt.done():
                    if mysql_locking_sessions(connection, Wallet._meta.db_table):
                        break
                    sleep(0.05)
                else:
                    self.fail('下单应等待钱包锁')
                wallet.coin_units_per_coin, wallet.balance, wallet.total_recharge = 100, 1000, 1000
                wallet.save(update_fields=['coin_units_per_coin', 'balance', 'total_recharge'])
            denied = attempt.result(timeout=15)
        self.assertEqual((denied.status_code, denied.data['errorCode']), (409, 'WALLET_UNIT_CHANGED'), denied.data)
        self.assertFalse(IdempotencyKey.objects.filter(account=self.boss, request_id=body['client_request_id']).exists())
        self.assertFalse(Order.objects.exists())
        self.assertFalse(Transaction.objects.filter(wallet=self.wallet, tx_type='PAY').exists())
        self.assertParts(1000, 1000, 0, 0)

    def test_original_tenths_payment_refunds_into_promoted_lot(self):
        from engagement.models import DefaultPaymentSource
        from orders.models import OrderRefund

        self.recharge(amount=100, gift=0)
        order_id = self.pay(10)
        source = DefaultPaymentSource.objects.get(snapshot__order_id=order_id)
        original = Transaction.objects.get(order_id=order_id, tx_type='PAY')
        Wallet.objects.filter(pk=self.wallet.pk).update(coin_units_per_coin=100, balance=900, total_recharge=1000)
        adjusted = self.operator.post(f'/api/admin/wallets/{self.wallet.pk}/adjust/', {
            'amount': -1, 'coin_units_per_coin': 100, 'remark': '隔离核对批次精度', 'client_request_id': self.next_id('promote'),
        }, format='json')
        self.assertEqual(adjusted.data['code'], 0, adjusted.data)
        preview = self.operator.get(f'/api/admin/orders/{order_id}/refund-preview/')
        self.assertEqual(preview.data['code'], 0, preview.data)
        payload = {'reason': '隔离核对旧付款退款', 'plan_token': preview.data['data']['plan_token'],
                   'client_request_id': self.next_id('refund-old-source')}
        for _ in range(2):
            returned = self.operator.post(f'/api/admin/orders/{order_id}/refund/', payload, format='json')
            self.assertEqual(returned.data['code'], 0, returned.data)
        self.assertParts(999, 999, 0, 0)
        source.refresh_from_db()
        lot = source.allocation.lot
        original.refresh_from_db()
        receipt = OrderRefund.objects.get(order_id=order_id)
        self.assertEqual((original.amount, original.coin_units_per_coin), (-10, 10))
        self.assertEqual((source.snapshot.coin_units_per_coin, source.amount, source.refunded_amount), (10, 10, 10))
        self.assertEqual((receipt.amount, receipt.customer_transaction.amount, receipt.customer_transaction.coin_units_per_coin), (10, 100, 100))
        self.assertEqual((lot.remaining, lot.coin_units_per_coin), (999, 100))

    def test_default_principal_points_evidence_uses_payment_unit_after_license_outage(self):
        from unittest.mock import patch
        from django.utils import timezone
        from engagement.default_principal_evidence import verify_locked
        from engagement.license_points_review import _principal
        from engagement.license_refund_vip_review import record_deferred_points, record_locked
        from engagement.models import ClubOperationConfig, LicenseConsumptionPointsDecision
        from orders.models import Order
        from stores.db import transaction

        self.recharge(amount=100, gift=0)
        Wallet.objects.filter(pk=self.wallet.pk).update(coin_units_per_coin=100, balance=1000, total_recharge=1000)
        ClubOperationConfig.objects.update_or_create(pk=1, defaults={
            'vip_enabled': True, 'points_enabled': True, 'base_points_rate': 100,
        })
        order_id = self.pay(10)
        with transaction.atomic(), patch('stores.license_benefits.check_new_benefits',
                                         return_value=('UNKNOWN', {'status': 'CONTROL_UNAVAILABLE'})):
            order = Order.objects.select_for_update().get(pk=order_id)
            proof = verify_locked(order)
            self.assertEqual((proof.principal, proof.coin_units_per_coin), (100, 100))
            now = timezone.now()
            order.funding_benefits_resolved_at = now
            order.save(update_fields=['funding_benefits_resolved_at'])
            snapshot = order.default_points_snapshot
            snapshot.awarded_refunded_principal = 0
            snapshot.save(update_fields=['awarded_refunded_principal'])
            decision = record_locked(order, paid_units=order.amount, refunded_units=0, payment_vip=True,
                                     confirmation_vip=True, decided_at=now)
            record_deferred_points(order, decision, principal=proof.principal, terms=proof.membership_terms,
                                   points_enabled=True, coin_units_per_coin=proof.coin_units_per_coin)
            points = LicenseConsumptionPointsDecision.objects.get(order=order)
            self.assertEqual((points.outcome, points.points_amount), ('UNKNOWN', 10))
            self.assertEqual(_principal(order, points), (10, 0, 100))

    @skipUnless(connection.vendor == 'mysql', 'Requires disposable MySQL row locks')
    def test_concurrent_hundredths_adjustment_recovers_one_posting(self):
        from concurrent.futures import ThreadPoolExecutor
        from time import monotonic, sleep
        from django.db import close_old_connections
        from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
        from stores.db import transaction

        require_disposable_mysql(connection)
        self.recharge()
        wallet_id = self.wallet.pk
        Wallet.objects.filter(pk=wallet_id).update(coin_units_per_coin=100, balance=11000,
                                                   total_recharge=10000, total_gift=1000)
        token = issue_account_tokens(self.staff_account)[0]
        path = f'/api/admin/wallets/{wallet_id}/adjust/'
        payload = {'amount': -1, 'coin_units_per_coin': 100, 'remark': '核对并发调账',
                   'client_request_id': self.next_id('concurrent-adjust')}

        def submit():
            close_old_connections()
            try:
                response = APIClient(HTTP_AUTHORIZATION='Bearer ' + token).post(path, payload, format='json')
                return response.status_code, response.data
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic():
                Wallet.objects.select_for_update().get(pk=wallet_id)
                attempts = [pool.submit(submit) for _ in range(2)]
                deadline = monotonic() + 8
                while monotonic() < deadline and not any(attempt.done() for attempt in attempts):
                    if len(mysql_locking_sessions(connection, Wallet._meta.db_table)) == 2:
                        break
                    sleep(0.05)
                else:
                    self.fail('两个调账请求都应等待同一个钱包锁')
            results = [attempt.result(timeout=15) for attempt in attempts]

        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(sum(data.get('replayed', False) for _, data in results), 1)
        self.assertEqual(results[0][1]['data'], results[1][1]['data'])
        self.assertEqual(Transaction.objects.filter(wallet_id=wallet_id, tx_type='ADJUST').count(), 1)
        self.assertParts(10999, 9999, 1000, 0)
