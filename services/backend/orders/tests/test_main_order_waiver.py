import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from importlib import import_module
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from console.models import AdminAuditLog, AdminRole
from console.payroll_calculation import fingerprint
from console.payroll_models import PayrollRun
from console.payroll_refund_performance import monthly_payment_refund_events
from engagement.confirmation import aftersale_deadline, process_order
from engagement.models import DefaultPaymentSource, RechargePackage
from orders.models import Order, PlatformServiceFeeAccrual
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_console_user, make_wallet
from site_messages.models import OrderRefundNotice
from stores.context import resolve_store, store_context
from stores.db import transaction
from stores.models import Store
from wallet.club_rules import DEPOSIT_TARGET_KEY
from wallet.models import IdempotencyKey, SystemConfig, WALLET_COIN_UNITS_KEY, Wallet, get_platform_wallet
from wallet.services import get_wallet


STORE_ALIAS = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'


WAIVER_SETTINGS = dict(
    LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True,
    REFUND_DEPOSIT_DEFICIT_ENABLED=True, STORE_DATABASE_ALIASES=tuple(
        alias for alias in (STORE_ALIAS, 'store_b') if alias != 'default'
    ),
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
)


def waiver_store(slug, alias):
    Store.objects.using('default').update_or_create(
        slug=slug, defaults={'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE},
    )
    return resolve_store(slug, publish_snapshot=False)


class WaiverFixture:
    databases = {'default', STORE_ALIAS, 'store_b'}
    route = '/api/admin/aftersales/waive/'
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok

    def setUp(self):
        super().setUp()
        for alias in self.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])

    def prepare_store(self, host):
        self.client = APIClient(HTTP_HOST=host)
        flow.ReleaseFlowTest.setUp(self)
        role = self.admin.admin_membership.roles.get()
        role.permissions += ['aftersale:waive_order', 'wallet:adjust', 'escort:view', 'escort:deposit_topup', 'roi:view']
        role.save(update_fields=['permissions'])
        self.buyer = self.accounts[self.boss.pk]
        self.escort = self.accounts[self.provider.pk]
        self.profile = self.provider.escort_profile
        self.profile.deposit_mode = 'CASH'
        self.profile.deposit_paid = 0
        self.profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.provider_wallet = make_wallet(self.provider)
        self.provider_wallet.account = self.escort
        self.provider_wallet.save(update_fields=['account'])
        SystemConfig.objects.update_or_create(key=DEPOSIT_TARGET_KEY, defaults={
            'value': json.dumps({'cash_target': 100, 'earnings_target': 100, 'version': 0}),
        })
        self.service.price, self.service.commission_rate = 1000, 30
        self.service.save(update_fields=['price', 'commission_rate'])
        RechargePackage.objects.create(amount=5000, gift_amount=0, active=True)

    def fund_provider(self, amount, request_id):
        self.login(self.admin)
        units = self.provider_wallet.coin_units_per_coin
        self.ok(self.client.post(f'/api/admin/wallets/{self.provider_wallet.pk}/adjust/', {
            'amount': amount * units // 10, 'coin_units_per_coin': units,
            'remark': '免单回归隔离余额', 'client_request_id': request_id,
        }, format='json'))

    def seeded_approver(self, code):
        AdminRole.objects.get_or_create(code='super_admin', defaults={'name': '超级管理员'})
        migration = import_module('console.migrations.0044_main_order_waiver_permission')
        migration.grant_waiver_permission(apps, SimpleNamespace(connection=transaction.get_connection()))
        user = make_console_user([])
        account = get_or_create_account_for_legacy_user(user)
        member = user.admin_membership
        member.account = account
        member.save(update_fields=['account'])
        member.roles.set([AdminRole.objects.get(code=code)])
        self.accounts[user.pk] = account
        return user

    def paid_order(self, *, available=200):
        self.fund_provider(available, 'waiver-provider-funds')
        units = self.provider_wallet.coin_units_per_coin
        self.ok(self.client.post(f'/api/admin/escorts/{self.profile.pk}/deposit-topups/', {
            'amount': 100, 'reason': '隔离现金押金收据', 'reference': 'WAIVER-DEPOSIT-1',
            'client_request_id': 'waiver-deposit',
        }, format='json'))
        self.ok(self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.buyer.pk, 'amount': 5000 * units // 10, 'gift_amount': 0, 'coin_units_per_coin': units,
            'trade_no': 'WAIVER-RECHARGE-1', 'proof_image': flow.screenshot(),
            'client_request_id': 'waiver-buyer-cash',
        }, format='multipart'))
        self.login(self.boss)
        result = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.escort.pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'waiver-original-pay',
            'expected_amount': self.service.price * units // 10, 'coin_units_per_coin': units,
        }, format='json'))
        return Order.objects.get(pk=result['id'])

    def completed_order(self, *, available=200):
        order = self.paid_order(available=available)
        flow.ReleaseFlowTest.finish(self, order)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.amount, order.provider_income),
                         ('COMPLETED', 'PAID', self.service.price,
                          self.service.price - self.service.price * self.service.commission_rate // 100))
        return order

    def payload(self, order, **changes):
        return {'order_id': order.pk, 'refund_amount': 1000, 'coin_units_per_coin': 10,
                'reason': '门店批准主单全额免单', 'client_request_id': 'waiver-approval-one', **changes}

    def operating_roi(self, start, end):
        return self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': start, 'end_date': end,
        }))['operating']

    def assert_unposted(self, order, *, available):
        order.refresh_from_db()
        self.profile.refresh_from_db()
        self.provider_wallet.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'PAID'))
        self.assertEqual((self.provider_wallet.balance, self.profile.deposit_paid), (available, 100))
        self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -1000)])
        self.assertFalse(order.refund_records.exists())
        self.assertEqual(DefaultPaymentSource.objects.get(snapshot__order=order).refunded_amount, 0)

    def pending_waiver(self):
        order = self.completed_order(available=190)
        self.login(self.admin)
        body = self.payload(order)
        pending = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((pending['status'], pending['shortfall']), ('PENDING_FUNDS', 10))
        self.assert_pending_waiver(order, body, pending, available=190)
        return order, body, pending

    def ordinary_request(self, order, body, request_id):
        return f'/api/admin/orders/{order.pk}/refund/', {
            'refund_amount': body['refund_amount'], 'coin_units_per_coin': body['coin_units_per_coin'],
            'reason': body['reason'], 'client_request_id': request_id,
        }

    def assert_refund_conflict(self, response):
        self.assertEqual((response.data['code'], response.data['errorCode']), (409, 'REFUND_REQUEST_CONFLICT'))

    def approval_receipt(self, order, body, pending):
        actor = self.accounts[self.admin.pk]
        approval = AdminAuditLog.objects.get(resource='main-order-waiver-approval', object_id=str(order.pk))
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual(
            (approval.pk, approval.operator_account_id, approval.request_body['payment_id'],
             approval.request_body['request_id'], approval.request_body['approved_amount']),
            (pending['approval_id'], actor.pk, payment.pk, body['client_request_id'], 1000),
        )
        receipt = IdempotencyKey.objects.get(account=actor, request_id=body['client_request_id'])
        self.assertEqual(receipt.scope, 'order.main_waiver')
        return receipt

    def assert_pending_waiver(self, order, body, pending, *, available):
        self.assert_unposted(order, available=available)
        self.assertEqual((Wallet.objects.get(account=self.buyer).balance, get_platform_wallet().balance), (4000, 100))
        self.assertEqual(self.approval_receipt(order, body, pending).response, pending)
        self.assertEqual(order.aftersales.get(pk=pending['case_id']).status, 'OPEN')

    def assert_single_posted_waiver(self, order, body, pending, posted):
        self.assertEqual((posted['status'], posted['approval_id']), ('POSTED', pending['approval_id']))
        self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
        self.assertEqual(self.approval_receipt(order, body, pending).response, posted)
        case = order.aftersales.get(pk=pending['case_id'])
        self.assertEqual((case.status, case.operator_id), ('REFUNDED', self.accounts[self.admin.pk].pk))
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'REFUNDED'))
        refund = order.refund_records.get()
        self.assertEqual((refund.pk, refund.client_request_id, refund.amount, refund.benefit_effects['source']),
                         (posted['refund_id'], body['client_request_id'], 1000, 'FREE_ORDER'))
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((posted['payment_id'], refund.customer_transaction.wallet_id, refund.customer_transaction.amount),
                         (payment.pk, payment.wallet_id, 1000))
        self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'),
                              [('PAY', -1000), ('REFUND', 1000), ('REFUND', -200),
                               ('DEPOSIT_INCOME', -100), ('SHOP_INCOME', 300)])
        self.assertEqual(refund.deposit_deficits.get().amount, 100)
        self.provider_wallet.refresh_from_db()
        self.profile.refresh_from_db()
        self.assertEqual((self.provider_wallet.balance, self.profile.deposit_paid, get_platform_wallet().balance),
                         (0, 0, 300))
        self.assertEqual(Wallet.objects.get(pk=payment.wallet_id).balance, 5000)
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual((source.refunded_amount, source.allocation.refunded_amount, source.allocation.lot.remaining),
                         (1000, 1000, 5000))
        self.login(self.boss)
        detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((detail['status'], detail['payment_status'], detail['fully_waived']),
                         ('COMPLETED', 'REFUNDED', True))
        rows = self.ok(self.client.get('/api/orders/orders/', {'status': 'completed'}))
        self.assertEqual([(row['id'], row['fully_waived']) for row in rows], [(order.pk, True)])


@override_settings(**WAIVER_SETTINGS)
class MainOrderWaiverTest(WaiverFixture, APITestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(store_context(waiver_store('shenglang', STORE_ALIAS)))
        self.prepare_store('sl.esports.club')

    def test_completed_service_uses_original_funding_and_all_three_sources(self):
        order = self.completed_order()
        completion = order.completed_at
        original_pay = order.transactions.get(tx_type='PAY')
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        lot_id = source.allocation.lot_id
        self.login(self.provider)
        self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 1)

        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '隔离样本原售后申请', 'client_request_id': 'waiver-original-case',
        }, format='json'))
        approver = self.seeded_approver('super_admin')
        self.login(approver)
        request = self.payload(order)
        response = self.ok(self.client.post(self.route, request, format='json'))
        self.assertEqual((response['status'], response['case_id']), ('POSTED', case['id']))
        self.assertEqual(self.ok(self.client.post(self.route, request, format='json')), response)
        changed = self.client.post(self.route, {**request, 'refund_amount': 990}, format='json')
        self.assertEqual(changed.status_code, 409)

        order.refresh_from_db()
        source.refresh_from_db()
        self.profile.refresh_from_db()
        self.provider_wallet.refresh_from_db()
        refund = order.refund_records.get()
        self.assertEqual((order.status, order.payment_status, order.completed_at), ('COMPLETED', 'REFUNDED', completion))
        self.assertEqual((refund.benefit_effects['source'], refund.amount, refund.recovered_amount),
                         ('FREE_ORDER', 1000, 300))
        self.assertEqual((refund.customer_transaction.wallet_id, refund.customer_transaction.amount),
                         (original_pay.wallet_id, 1000))
        self.assertEqual((source.allocation.lot_id, source.refunded_amount, source.allocation.refunded_amount,
                          source.allocation.lot.remaining, Wallet.objects.get(pk=original_pay.wallet_id).balance),
                         (lot_id, 1000, 1000, 5000, 5000))
        self.assertEqual((self.provider_wallet.balance, self.profile.deposit_paid), (0, 0))
        gap = refund.deposit_deficits.get()
        self.assertEqual((gap.amount, gap.remaining, gap.source_store_transaction.amount), (100, 100, -100))
        self.assertEqual((response['pending_deduction'], response['wallet_deduction'], response['deposit_deduction']),
                         (700, 200, 100))
        self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'),
                              [('PAY', -1000), ('REFUND', 1000), ('REFUND', -200),
                               ('DEPOSIT_INCOME', -100), ('SHOP_INCOME', 300)])
        self.assertEqual(get_platform_wallet().balance, 300)
        self.assertEqual(order.aftersales.get().operator_id, self.accounts[approver.pk].pk)
        self.assertCountEqual(OrderRefundNotice.objects.filter(refund=refund).values_list('wallet_transaction_id', flat=True),
                              [refund.customer_transaction_id, refund.customer_transaction_id])
        self.login(self.boss)
        rows = self.ok(self.client.get('/api/orders/orders/'))
        result = next(row for row in rows if row['id'] == order.pk)
        self.assertEqual((result['status'], result['fully_waived']), ('COMPLETED', True))
        self.login(self.provider)
        self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 0)
        with flow.settlement_time(aftersale_deadline(order) + timedelta(days=1)):
            self.assertFalse(process_order(order.pk))
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.completed_order_count, 0)
        self.assertTrue(order.provider_reports.get().completion_image)
        self.assertEqual(order.transactions.count(), 5)

        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/escorts/{self.profile.pk}/deposit-topups/', {
            'amount': 100, 'reason': '隔离现金押金补差', 'reference': 'WAIVER-DEPOSIT-2',
            'client_request_id': 'waiver-deposit-repay',
        }, format='json'))
        gap.refresh_from_db()
        self.assertEqual(gap.remaining, 0)
        self.login(approver)
        self.assertEqual(self.ok(self.client.post(self.route, request, format='json')), response)

    def test_shortfall_keeps_approval_and_original_request_can_resume(self):
        order = self.completed_order(available=190)
        approver = self.seeded_approver('aftersale')
        self.assertEqual(list(approver.admin_membership.roles.get().permissions), ['aftersale:waive_order', 'order:view'])
        self.login(approver)
        body = self.payload(order)
        pending = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((pending['status'], pending['shortfall']), ('PENDING_FUNDS', 10))
        self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), pending)
        self.assert_unposted(order, available=190)

        with flow.settlement_time(aftersale_deadline(order) + timedelta(seconds=1)):
            self.fund_provider(10, 'waiver-provider-supplement')
            self.login(approver)
            posted = self.ok(self.client.post(self.route, body, format='json'))
        self.assertEqual((posted['status'], posted['approval_id']), ('POSTED', pending['approval_id']))
        self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
        self.assertEqual(order.refund_records.count(), 1)

    def test_pending_waiver_reserves_the_original_payment_and_case(self):
        with store_context(waiver_store('xinan', 'store_b')):
            self.prepare_store('xa.esports.club')
            order, body, pending = self.pending_waiver()
            self.assertEqual(order._state.db, 'store_b')
            ordinary_id = 'independent-ordinary-refund'
            order_path, ordinary = self.ordinary_request(order, body, ordinary_id)
            case_path = f"/api/admin/aftersales/{pending['case_id']}/"
            for endpoint in (order_path, case_path + 'refund/'):
                for key in (body['client_request_id'], ordinary_id):
                    response = self.client.post(endpoint, {
                        **ordinary, 'resolution': body['reason'], 'client_request_id': key,
                    }, format='json')
                    self.assert_refund_conflict(response)
            resolution = {'resolution': '未核清原退款'}
            self.assertEqual(self.client.post(case_path + 'resolve/', resolution, format='json').status_code, 409)
            self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), pending)
            self.assert_pending_waiver(order, body, pending, available=190)

            self.fund_provider(10, 'waiver-reserved-provider-supplement')
            self.assert_refund_conflict(self.client.post(order_path, ordinary, format='json'))
            self.assert_pending_waiver(order, body, pending, available=200)
            posted = self.ok(self.client.post(self.route, body, format='json'))
            same_key = {**ordinary, 'client_request_id': body['client_request_id']}
            self.assert_refund_conflict(self.client.post(order_path, same_key, format='json'))
            response = self.client.post(order_path, ordinary, format='json')
            self.assertEqual((response.status_code, response.data['code'], response.data['errorCode'], response.data['msg']),
                             (400, 400, 'REFUND_NOT_ALLOWED', '订单当前没有可退余额'))
            self.assertEqual(self.client.post(case_path + 'resolve/', resolution, format='json').status_code, 400)
            self.assert_single_posted_waiver(order, body, pending, posted)

    def test_ordinary_full_refund_can_post_before_an_original_waiver_is_approved(self):
        order = self.completed_order()
        self.login(self.admin)
        body = self.payload(order)
        url, ordinary = self.ordinary_request(order, body, 'ordinary-before-waiver')
        self.ok(self.client.post(url, ordinary, format='json'))
        self.assertEqual(self.client.post(self.route, body, format='json').status_code, 400)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('CANCELLED', 'REFUNDED'))
        self.assertEqual(order.refund_records.get().client_request_id, 'ordinary-before-waiver')
        self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'), [('PAY', -1000), ('REFUND', 1000)])
        self.assertFalse(AdminAuditLog.objects.filter(resource='main-order-waiver-approval', object_id=str(order.pk)).exists())

    def test_wrong_pending_approval_amount_cannot_post_when_funds_are_added(self):
        order, body, pending = self.pending_waiver()
        approval = AdminAuditLog.objects.get(pk=pending['approval_id'])
        original_terms = approval.request_body
        approval.request_body = {**original_terms, 'approved_amount': body['refund_amount'] - 10}
        approval.save(update_fields=['request_body'])
        self.fund_provider(10, 'waiver-bad-approval-supplement')
        response = self.client.post(self.route, body, format='json')
        self.assertIn(response.status_code, (400, 409), response.data)
        self.assertIn('原审批', str(response.data))
        self.assert_unposted(order, available=200)
        self.assertEqual((Wallet.objects.get(account=self.buyer).balance, get_platform_wallet().balance), (4000, 100))
        actor = self.accounts[self.admin.pk]
        self.assertEqual(IdempotencyKey.objects.get(account=actor, request_id=body['client_request_id']).response, pending)
        self.assertEqual(order.aftersales.get(pk=pending['case_id']).status, 'OPEN')
        self.assertFalse(OrderRefundNotice.objects.filter(refund__order=order).exists())
        approval.request_body = original_terms
        approval.save(update_fields=['request_body'])
        posted = self.ok(self.client.post(self.route, body, format='json'))
        self.assert_single_posted_waiver(order, body, pending, posted)

    def use_hundredth_wallets(self):
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        buyer = get_wallet(account=self.buyer, user=self.boss)
        for wallet in (self.provider_wallet, buyer, get_platform_wallet()):
            self.assertFalse(wallet.transactions.exists())
            wallet.coin_units_per_coin = 100
            wallet.save(update_fields=['coin_units_per_coin'])

    def test_hundredth_wallets_use_their_own_posting_unit(self):
        self.use_hundredth_wallets()
        order = self.completed_order()
        self.login(self.admin)
        result = self.ok(self.client.post(self.route, self.payload(
            order, refund_amount=10000, coin_units_per_coin=100,
        ), format='json'))
        self.assertEqual((result['pending_deduction'], result['wallet_deduction'], result['deposit_deduction']),
                         (7000, 2000, 1000))
        self.assertCountEqual(order.transactions.values_list('tx_type', 'amount', 'coin_units_per_coin'),
                              [('PAY', -10000, 100), ('REFUND', 10000, 100), ('REFUND', -2000, 100),
                               ('DEPOSIT_INCOME', -1000, 100), ('SHOP_INCOME', 3000, 100)])

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_waiver_cost_follows_original_payment_and_actual_refund_months(self):
        paid_at = timezone.make_aware(datetime(2026, 11, 30, 23, 55))
        refund_at = paid_at + timedelta(minutes=10)
        self.use_hundredth_wallets()
        with flow.settlement_time(paid_at):
            order = self.completed_order()
        self.assertEqual(order.transactions.get(tx_type='PAY').created_at, paid_at)
        self.login(self.provider)
        self.assertEqual(self.ok(self.client.get('/api/orders/stats/'))['completed'], 1)

        self.login(self.admin)
        role = self.admin.admin_membership.roles.get()
        role.permissions += ['order:platform_fee_view']
        role.save(update_fields=['permissions'])
        snapshot = {'month': paid_at.strftime('%Y-%m'), 'can_confirm': True,
                    'lines': [{'account': self.escort.pk, 'total_fen': 1200}], 'totals': {'total_fen': 1200}}
        snapshot['fingerprint'] = fingerprint(snapshot)
        with flow.settlement_time(refund_at - timedelta(minutes=2)):
            payroll = PayrollRun.objects.create(month=paid_at.date().replace(day=1),
                confirmed_by=self.accounts[self.admin.pk], snapshot=snapshot, fingerprint=snapshot['fingerprint'])
        body = self.payload(order, refund_amount=10000, coin_units_per_coin=100)
        with flow.settlement_time(refund_at):
            posted = self.ok(self.client.post(self.route, body, format='json'))
        refund = order.refund_records.get()
        self.assertEqual((posted['status'], posted['refund_id'], refund.customer_transaction.created_at),
                         ('POSTED', refund.pk, refund_at))
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.payment_id, fee.settled_at, fee.status, fee.original_coin_hundredths,
                          fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                         (posted['payment_id'], refund_at, PlatformServiceFeeAccrual.Status.NOT_DUE, 10000, 0, 0))
        self.assertFalse(fee.reversals.exists())
        original_month = ('2026-11-01', '2026-11-30')
        refund_month = ('2026-12-01', '2026-12-31')
        prior = self.operating_roi(*original_month)
        later = self.operating_roi(*refund_month)
        fields = ('paid_consumption_fen', 'refunded_consumption_fen', 'net_consumption_fen',
                  'provider_cost_fen', 'realized_shop_income_fen', 'unknown_cost_order_ids')
        self.assertEqual(tuple(prior[key] for key in fields), (1000, 0, 1000, 700, 0, []))
        self.assertEqual(tuple(later[key] for key in fields), (0, 1000, -1000, -1000, 300, []))
        for period in (prior, later):
            fees = period['platform_service_fee']
            self.assertEqual((fees['status'], fees['net_coin_hundredths'], fees['pending_accrual_order_ids']),
                             ('VERIFIED', 0, []))
        old_events = monthly_payment_refund_events(paid_at.date().replace(day=1))
        new_events = monthly_payment_refund_events(refund_at.date().replace(day=1))
        self.assertEqual([(event['kind'], event['occurred_at'], event['amount_fen']) for event in old_events],
                         [('PAYMENT', paid_at, 1000)])
        self.assertEqual([(event['kind'], event['occurred_at'], event['amount_fen'], event['id']) for event in new_events],
                         [('REFUND', refund_at, -1000, refund.pk)])
        both = self.operating_roi(original_month[0], refund_month[1])
        self.assertEqual(tuple(both[key] for key in fields), (1000, 1000, 0, -300, 300, []))
        self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
        self.assertEqual(self.operating_roi(*refund_month), later)
        self.assertEqual(prior['salary_cost_fen'], 1200)
        payroll.refresh_from_db()
        self.assertEqual((payroll.snapshot, payroll.fingerprint), (snapshot, snapshot['fingerprint']))
        self.assertEqual((order.refund_records.count(), order.transactions.count()), (1, 5))
        self.assertEqual(order.platform_service_fees.count(), 1)

        self.login(self.provider)
        self.assertEqual(self.ok(self.client.get('/api/orders/stats/'))['completed'], 0)
        self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 0)
        self.login(self.boss)
        rows = self.ok(self.client.get('/api/orders/orders/', {'status': 'completed'}))
        self.assertEqual([(row['id'], row['status'], row['fully_waived']) for row in rows],
                         [(order.pk, 'COMPLETED', True)])
        self.assertEqual(self.ok(self.client.get('/api/orders/stats/'))['completed'], 1)

    def test_waiver_read_requires_the_original_approval_and_wallet_proof(self):
        order = self.completed_order()
        self.login(self.admin)
        result = self.ok(self.client.post(self.route, self.payload(order), format='json'))
        refund = order.refund_records.get()
        day = timezone.localdate(refund.customer_transaction.created_at).isoformat()
        self.assertEqual(self.operating_roi(day, day)['provider_cost_fen'], -300)
        approval = AdminAuditLog.objects.get(pk=result['approval_id'])
        approval.request_body = {**approval.request_body, 'approved_amount': refund.amount - 10}
        approval.save(update_fields=['request_body'])
        report = self.operating_roi(day, day)
        self.assertEqual(report['revenue_review_order_ids'], [order.pk])
        self.assertIsNone(report['net_consumption_fen'])
        self.assertIsNone(report['provider_cost_fen'])
        self.assertIsNone(report['realized_shop_income_fen'])
        self.assertEqual(self.client.post(self.route, self.payload(order), format='json').status_code, 409)
        with self.assertRaisesMessage(ValidationError, '主单免单原返款凭证待核对'):
            monthly_payment_refund_events(timezone.localdate(refund.created_at).replace(day=1))
        self.login(self.boss)
        order_row = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((order_row['status'], order_row['fully_waived']), ('COMPLETED', False))
        listed = self.ok(self.client.get('/api/orders/orders/'))
        self.assertFalse(next(row for row in listed if row['id'] == order.pk)['fully_waived'])
        # 免单凭证失效须复核，但已退清的普通单不恢复完成单数。
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.REFUNDED)
        self.login(self.provider)
        self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 0)
        self.assertEqual((order.refund_records.count(), order.transactions.count()), (1, 5))
        self.assertEqual(refund.customer_transaction.amount, 1000)

    def test_new_approval_after_deadline_is_refused(self):
        order = self.completed_order()
        self.login(self.admin)
        with flow.settlement_time(aftersale_deadline(order)):
            reply = self.client.post(self.route, self.payload(order), format='json')
        self.assertEqual(reply.status_code, 400)
        self.assertFalse(order.aftersales.exists())
        self.assertFalse(IdempotencyKey.objects.filter(request_id='waiver-approval-one').exists())
        self.assert_unposted(order, available=200)

    def test_failed_final_verification_rolls_back_approval_and_all_postings(self):
        order = self.completed_order()
        self.login(self.admin)
        body = self.payload(order)
        with patch('orders.main_order_waiver.verify_posted_waiver', side_effect=ValueError('隔离落账复核失败')):
            reply = self.client.post(self.route, body, format='json')
        self.assertEqual(reply.status_code, 400)
        self.assert_unposted(order, available=200)
        self.assertEqual(get_platform_wallet().balance, 100)
        self.assertEqual(Wallet.objects.get(account=self.buyer).balance, 4000)
        self.assertFalse(order.aftersales.exists())
        self.assertFalse(AdminAuditLog.objects.filter(resource='main-order-waiver-approval').exists())
        self.assertFalse(IdempotencyKey.objects.filter(request_id=body['client_request_id']).exists())
        self.assertEqual(self.ok(self.client.post(self.route, body, format='json'))['status'], 'POSTED')

    def test_refund_only_role_and_other_store_cannot_approve(self):
        order = self.completed_order()
        role = self.admin.admin_membership.roles.get()
        role.permissions.remove('aftersale:waive_order')
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        reply = self.client.post(self.route, self.payload(order), format='json')
        self.assertEqual(reply.status_code, 403)

        with store_context(waiver_store('xinan', 'store_b')):
            other_staff = make_console_user(['aftersale:waive_order'])
            other_account = get_or_create_account_for_legacy_user(other_staff)
            member = other_staff.admin_membership
            member.account = other_account
            member.save(update_fields=['account'])
            token, _ = issue_account_tokens(other_account)
        other_client = APIClient()
        other_client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        reply = other_client.post(self.route, self.payload(order), format='json', HTTP_HOST='sl.esports.club')
        self.assertEqual(reply.status_code, 401)
        isolated = other_client.post(self.route, self.payload(order), format='json', HTTP_HOST='xa.esports.club')
        self.assertEqual(isolated.status_code, 404)
        self.assertFalse(order.aftersales.exists())
        self.assert_unposted(order, available=200)


@skipUnless(settings.SETTINGS_MODULE == 'config.multitenant_mysql_test_settings'
            and settings.ISOLATED_CONTROL_PLANE and connections['default'].vendor == 'mysql',
            'Requires the registered isolated two-store MySQL test runner')
@override_settings(**WAIVER_SETTINGS)
class MainOrderWaiverMySQLRaceTest(WaiverFixture, APITransactionTestCase):
    reset_sequences = True

    def post_in_order(self, store, host, order, first, second):
        auth = 'Bearer ' + issue_account_tokens(self.accounts[self.admin.pk])[0]

        def competing_post():
            try:
                client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=auth)
                return client.post(*second, format='json')
            finally:
                connections.close_all()

        observer = connections[store.database_alias]
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Order.objects.select_for_update().get(pk=order.pk)
                waiting = pool.submit(competing_post)
                deadline = monotonic() + 10
                while not mysql_locking_sessions(observer, Order._meta.db_table, row_id=order.pk):
                    if waiting.done():
                        self.fail(f'Refund returned before the order lock: {waiting.result().data}')
                    if monotonic() >= deadline:
                        self.fail('Competing refund did not wait for the same order row')
                    sleep(0.05)
                self.assertFalse(order.refund_records.exists())
                first_result = self.client.post(*first, format='json')
                self.assertFalse(waiting.done())
            return first_result, waiting.result(timeout=20)

    def test_both_stores_serialize_the_two_refund_paths(self):
        orders = []
        for slug, alias, host, waive_first in (
            ('shenglang', 'store_a', 'sl.esports.club', False),
            ('xinan', 'store_b', 'xa.esports.club', True),
        ):
            with self.subTest(store=slug), store_context(waiver_store(slug, alias)) as store:
                self.prepare_store(host)
                order, body, pending = self.pending_waiver()
                orders.append((store, order.pk, pending['payment_id']))
                self.assertEqual(order._state.db, alias)
                self.fund_provider(10, 'waiver-provider-supplement')
                ordinary_id = body['client_request_id'] if waive_first else 'independent-ordinary-refund'
                ordinary = self.ordinary_request(order, body, ordinary_id)
                waiver = (self.route, body)
                if waive_first:
                    waiver_response, refund_response = self.post_in_order(store, host, order, waiver, ordinary)
                else:
                    refund_response, waiver_response = self.post_in_order(store, host, order, ordinary, waiver)
                self.assert_refund_conflict(refund_response)
                self.assert_single_posted_waiver(order, body, pending, self.ok(waiver_response))
        self.assertEqual(len(orders), 2)
        self.assertEqual(orders[0][1], orders[1][1])
        for store, order_id, payment_id in orders:
            with store_context(store):
                order = Order.objects.get(pk=order_id)
                self.assertEqual(order.transactions.get(tx_type='PAY').pk, payment_id)
                self.assertEqual(order.refund_records.get().benefit_effects['source'], 'FREE_ORDER')
                self.assertEqual(order.transactions.filter(tx_type='REFUND', amount__gt=0).count(), 1)
