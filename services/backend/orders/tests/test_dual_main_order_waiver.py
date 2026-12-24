import json
from contextlib import ExitStack
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from console.models import AdminAuditLog
from engagement.confirmation import aftersale_deadline, process_order
from engagement.models import DefaultPaymentSource, RechargePackage
from orders.main_order_waiver import SCOPE, read_waiver_credit, verify_waiver_deposit_origin
from orders.models import Order
from orders.services import _settle_order
from orders.state_machine import log_only
from orders.tests import test_main_order_waiver as fixture
from orders.tests.factories import make_escort_level, make_provider
from stores.context import resolve_store, store_context
from stores.db import transaction
from stores.models import Store
from stores.tests_hosts import xinan_store
from wallet.club_rules import DEPOSIT_TARGET_KEY
from wallet.models import (
    IdempotencyKey, ProviderReport, SystemConfig, Transaction, WALLET_COIN_UNITS_KEY, Wallet, get_platform_wallet,
)
from wallet.services import get_wallet


class DualMainOrderWaiverFixture:
    databases = fixture.WaiverFixture.databases
    route = fixture.WaiverFixture.route
    order_id = 890031
    login = fixture.flow.ReleaseFlowTest.login
    ok = fixture.flow.ReleaseFlowTest.ok
    operating_roi = fixture.WaiverFixture.operating_roi

    def setUp(self):
        super().setUp()
        from common.mysql_test_support import require_disposable_mysql

        for alias in self.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])
        Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪', 'status': Store.Status.ACTIVE, 'database_alias': fixture.STORE_ALIAS,
        })
        self.shenglang = resolve_store('shenglang', publish_snapshot=False)
        self.xinan = xinan_store()

    def fund_wallet(self, wallet, coins, key):
        self.login(self.admin)
        units = wallet.coin_units_per_coin
        self.ok(self.client.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {
            'amount': coins * units, 'coin_units_per_coin': units,
            'remark': '双陪免单隔离入账', 'client_request_id': key,
        }, format='json'))

    def paid_team(self, host, *, coins=100, units=10, available=(6, 15), complete=True):
        self.client = APIClient(HTTP_HOST=host)
        fixture.flow.ReleaseFlowTest.setUp(self)
        role = self.admin.admin_membership.roles.get()
        role.permissions += ['aftersale:waive_order', 'wallet:adjust', 'escort:view', 'escort:deposit_topup',
                             'roi:view', 'order:platform_fee_view', 'support:edit']
        role.save(update_fields=['permissions'])
        self.buyer = self.accounts[self.boss.pk]
        second = make_provider(wechat_avatar_legacy_exempt=True)
        self.accounts[second.pk] = get_or_create_account_for_legacy_user(second)
        self.team = (self.provider, second)
        self.profiles, self.wallets = [], []
        SystemConfig.objects.update_or_create(key=DEPOSIT_TARGET_KEY, defaults={
            'value': json.dumps({'cash_target': 100, 'earnings_target': 100, 'version': 0}),
        })
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': str(units)})
        for person, rate in zip(self.team, (20, 50)):
            account = self.accounts[person.pk]
            profile = person.escort_profile
            profile.account = account
            profile.level = make_escort_level(commission_rate=rate)
            profile.deposit_mode, profile.deposit_paid = 'CASH', 0
            profile.save(update_fields=['account', 'level', 'deposit_mode', 'deposit_paid'])
            wallet = get_wallet(account=account, user=person)
            self.profiles.append(profile)
            self.wallets.append(wallet)

        for wallet in [get_wallet(account=self.buyer, user=self.boss), get_platform_wallet(), *self.wallets]:
            self.assertFalse(wallet.transactions.exists())
            wallet.coin_units_per_coin = units
            wallet.save(update_fields=['coin_units_per_coin'])
        for seat, (wallet, profile, cash) in enumerate(zip(self.wallets, self.profiles, available), start=1):
            if cash:
                self.fund_wallet(wallet, cash, f'dual-wallet-{seat}')
            self.login(self.admin)
            self.ok(self.client.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                'amount': 100, 'reason': '双陪隔离押金收据', 'reference': f'DUAL-CASH-{seat}',
                'client_request_id': f'dual-deposit-{seat}',
            }, format='json'))
        RechargePackage.objects.create(amount=5000, gift_amount=0, active=True)
        self.ok(self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.buyer.pk, 'amount': 500 * units, 'gift_amount': 0, 'coin_units_per_coin': units,
            'trade_no': 'DUAL-BUYER-PAY', 'proof_image': fixture.flow.screenshot(), 'client_request_id': 'dual-recharge',
        }, format='multipart'))
        self.service.price = 5 * coins
        self.service.billing_provider_count = self.service.fulfillment_provider_count = 2
        self.service.price_unit, self.service.commission_policy = '局', 'REGULAR'
        self.service.save(update_fields=['price', 'price_unit', 'commission_policy',
                                         'billing_provider_count', 'fulfillment_provider_count'])
        self.login(self.boss)
        # Both stores pay through the API with the same order ID even under --keepdb.
        with patch.object(Order._meta.pk, 'get_pk_value_on_save', return_value=self.order_id):
            created = self.ok(self.client.post('/api/orders/create/', {
                'service_id': self.service.pk, 'provider_ids': [self.accounts[person.pk].pk for person in self.team],
                'support_contact_id': self.card.pk, 'client_request_id': 'dual-original-pay',
                'expected_amount': coins * units, 'coin_units_per_coin': units,
            }, format='json'))
        self.assertEqual(created['id'], self.order_id)
        order = Order.objects.get(pk=created['id'])
        if complete:
            self.finish_team(order)
        order.refresh_from_db()
        self.assertEqual((order.amount, order.required_provider_count, order.status, order.payment_status),
                         (coins * 10, 2, 'COMPLETED' if complete else 'GRABBED', 'PAID'))
        self.assertEqual(list(order.providers.values_list('commission_rate', flat=True)), [20, 50])
        return order

    def finish_team(self, order):
        for action, field in (('start', 'entry_image'), ('complete', 'completion_image')):
            for person in self.team:
                self.login(person)
                self.ok(self.client.post(f'/api/orders/orders/{order.pk}/{action}/',
                    {field: fixture.flow.screenshot()}, format='multipart'))

    def body(self, order, *, units=10, key='dual-waiver-original'):
        return {'order_id': order.pk, 'refund_amount': order.amount * units // 10, 'coin_units_per_coin': units,
                'client_request_id': key, 'reason': '第一席责任，审批原双陪主单全免'}

    def approve(self, body):
        self.login(self.admin)
        return self.client.post(self.route, body, format='json')

    def first_seat_case(self, order):
        self.login(self.boss)
        return self.ok(self.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
            'reason': '只反馈第一席但申请退清', 'client_request_id': 'dual-scoped-case',
            'affected_provider_account_ids': [self.accounts[self.team[0].pk].pk],
        }, format='json'))

    def approve_report(self, order, person):
        self.login(person)
        report = order.provider_reports.get(provider=person)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': fixture.flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        report.refresh_from_db()
        self.assertEqual(report.status, ProviderReport.Status.APPROVED)
        return report

    def assert_posted(self, order, posted, *, units, pending, wallet, deposit, burden=50, rounding=0):
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'REFUNDED'))
        self.assertEqual((posted['status'], posted['rounding_to_store']), ('POSTED', rounding))
        refund = order.refund_records.get()
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((posted['payment_id'], posted['refund_id'], refund.customer_transaction.wallet_id),
                         (payment.pk, refund.pk, payment.wallet_id))
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual((source.refunded_amount, source.allocation.lot.remaining),
                         (-payment.amount, 500 * units))
        self.assertEqual(Wallet.objects.get(pk=payment.wallet_id).balance, 500 * units)
        by_account = {row['provider_account_id']: row for row in posted['providers']}
        for person, expected_income, from_wallet, from_deposit in zip(self.team, pending, wallet, deposit):
            account = self.accounts[person.pk]
            evidence = by_account[account.pk]
            self.assertEqual((evidence['burden'], evidence['pending_deduction'], evidence['wallet_deduction'],
                              evidence['deposit_deduction']), (burden * units, expected_income, from_wallet, from_deposit))
            debits = order.transactions.filter(tx_type='REFUND', wallet__account=account).values_list('amount', flat=True)
            self.assertEqual(list(debits), [-from_wallet] if from_wallet else [])
            gaps = refund.deposit_deficits.filter(account=account).values_list('amount', 'source_store_transaction__amount')
            self.assertEqual(list(gaps), [(from_deposit, -from_deposit)] if from_deposit else [])
            if from_deposit:
                verify_waiver_deposit_origin(refund.deposit_deficits.get(account=account))
        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
        self.assertTrue(all(report.completion_image for report in order.provider_reports.all()))
        self.assertEqual(order.provider_reports.count(), 2)
        self.assertEqual(sum(order.transactions.values_list('amount', flat=True)), 0)
        self.login(self.boss)
        row = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
        self.assertEqual((row['status'], row['fully_waived']), ('COMPLETED', True))
        credit = row['refund_summary']['records'][0]['wallet_credit']
        self.assertEqual((credit['transaction_id'], credit['amount'], credit['coin_units_per_coin']),
                         (refund.customer_transaction_id, -payment.amount, units))
        for person in self.team:
            self.login(person)
            self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 0)


@override_settings(**fixture.WAIVER_SETTINGS)
class DualMainOrderWaiverTest(DualMainOrderWaiverFixture, APITestCase):
    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True)
    def test_two_store_books_and_one_pending_seat_do_not_share_money_or_receipts(self):
        with store_context(self.shenglang):
            first = self.paid_team('sl.esports.club')
            case = self.first_seat_case(first)
            first_body = self.body(first)
            a = self.ok(self.approve(first_body))
            self.assertEqual(a['case_id'], case['id'])
            self.assert_posted(first, a, units=10, pending=(400, 250), wallet=(60, 150), deposit=(40, 100))
            self.assertEqual(get_platform_wallet().balance, 410)
            self.assertEqual(first.platform_service_fees.get().status, 'NOT_DUE')
            self.login(self.admin)
            day = timezone.localdate(first.refunded_at).isoformat()
            roi = self.operating_roi(day, day)
            self.assertEqual((roi['net_consumption_fen'], roi['provider_cost_fen'], roi['realized_shop_income_fen']),
                             (0, -350, 350))
            self.assertEqual(roi['platform_service_fee']['status'], 'VERIFIED')
            self.assertEqual(self.ok(self.approve(first_body)), a)
            first_client = self.client
        with store_context(self.xinan):
            second = self.paid_team('xa.esports.club', units=100, available=(20, 14))
            self.assertEqual(second.pk, first.pk)
            second_body = self.body(second, units=100)
            wrong_store = first_client.post(self.route, second_body, format='json', HTTP_HOST='xa.esports.club')
            self.assertEqual(wrong_store.status_code, 401)
            case = self.first_seat_case(second)
            pending = self.ok(self.approve(second_body))
            self.assertEqual((pending['status'], pending['shortfall']), ('PENDING_FUNDS', 100))
            self.assertEqual([row['shortfall'] for row in pending['providers']], [0, 100])
            self.assertEqual(self.ok(self.approve(second_body)), pending)
            self.assertEqual(self.approve({**second_body, 'refund_amount': 9900}).status_code, 409)
            self.assertFalse(second.refund_records.exists())
            self.assertEqual(list(second.transactions.values_list('tx_type', 'amount')), [('PAY', -10000)])
            self.assertEqual([Wallet.objects.get(pk=w.pk).balance for w in self.wallets], [2000, 1400])
            self.assertEqual(get_platform_wallet().balance, 2000)
            self.assertEqual(self.approve({**second_body, 'client_request_id': 'other-dual-waiver'}).status_code, 409)
            ordinary = self.client.post(f'/api/admin/orders/{second.pk}/refund/', {
                'refund_amount': 10000, 'reason': '核对同一原付款', 'client_request_id': second_body['client_request_id'],
            }, format='json')
            self.assertEqual(ordinary.data['errorCode'], 'REFUND_REQUEST_CONFLICT')
            competing = self.client.post(f"/api/admin/aftersales/{case['id']}/negotiation-proposal/", {
                'request_id': 'dual-competing-proposal', 'expected_version': 0, 'refund_units': 1000,
                'provider_terms': [{'account_id': self.accounts[self.team[0].pk].pk, 'retained_units': 3000}],
                'explanation': '核对同一原付款', 'coin_units_per_coin': 100,
            }, format='json')
            self.assertEqual(competing.status_code, 409, competing.data)
            report = self.approve_report(second, self.team[1])
            mature_at = max(aftersale_deadline(second),
                            report.submitted_at + timedelta(hours=second.service_freeze_hours)) + timedelta(seconds=1)
            with fixture.flow.settlement_time(mature_at):
                with patch('orders.services._settle_order', wraps=_settle_order) as settle:
                    self.assertFalse(process_order(second.pk))
                    settle.assert_called_once()
                self.assertFalse(second.transactions.filter(tx_type='INCOME').exists())
                self.fund_wallet(self.wallets[1], 1, 'dual-shortfall-one')
                b = self.ok(self.approve(second_body))
            self.assertEqual(b['approval_id'], pending['approval_id'])
            self.assert_posted(second, b, units=100, pending=(4000, 2500), wallet=(1000, 1500), deposit=(0, 1000))
            self.assertEqual(get_platform_wallet().balance, 4500)
            self.assertEqual([Wallet.objects.get(pk=w.pk).balance for w in self.wallets], [1000, 0])
            self.assertEqual(self.ok(self.approve(second_body)), b)
            self.assertEqual(second.refund_records.count(), 1)
        with store_context(self.shenglang):
            self.assertEqual(first.refund_records.count(), 1)
            self.assertEqual(get_platform_wallet().balance, 410)

    @override_settings(ORIGINAL_ATTRIBUTION_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_rounding_and_failed_final_check_undo_both_seats(self):
        with store_context(self.shenglang):
            order = self.paid_team('sl.esports.club', coins=101, units=100, available=(12, 26))
            segments = dict(order.original_attribution.segments.values_list('provider_account_id', 'pk'))
            reports = [self.approve_report(order, person) for person in self.team]
            body = self.body(order, units=100)
            with patch('orders.main_order_waiver.verify_posted_waiver', side_effect=ValueError('测试免单终校失败')):
                self.assertEqual(self.approve(body).status_code, 400)
            self.assertFalse(IdempotencyKey.objects.filter(request_id=body['client_request_id']).exists())
            self.assertFalse(AdminAuditLog.objects.filter(resource='main-order-waiver-approval').exists())
            self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -10100)])
            self.assertEqual([Wallet.objects.get(pk=w.pk).balance for w in self.wallets], [1200, 2600])
            source = DefaultPaymentSource.objects.get(snapshot__order=order)
            self.assertEqual(source.refunded_amount, 0)
            posted = self.ok(self.approve(body))
            self.assert_posted(order, posted, units=100, pending=(4040, 2525), wallet=(1060, 2575),
                               deposit=(0, 0), burden=51, rounding=100)
            self.assertEqual(list(order.transactions.filter(tx_type='SHOP_INCOME').values_list('amount', flat=True)),
                             [3535, 100])
            self.assertEqual(self.ok(self.approve(body)), posted)
            refund = order.refund_records.get()
            payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
            credit = read_waiver_credit(refund)
            self.assertIsNotNone(credit)
            self.assertEqual((payment.amount, credit.amount, credit.coin_units_per_coin), (-10100, 10100, 100))
            rounding = order.transactions.get(pk=posted['shop_credit_ids'][-1])
            self.assertEqual((rounding.wallet_id, rounding.tx_type, rounding.amount),
                             (get_platform_wallet().pk, Transaction.TxType.SHOP_INCOME, 100))
            self.assertEqual(sum(seat['burden'] for seat in posted['providers']), credit.amount + rounding.amount)
            ledger = list(order.transactions.order_by('pk').values())

            self.assert_odd_waiver_reads(order, segments, reports, amount=0)
            with transaction.atomic():
                approval = AdminAuditLog.objects.get(pk=posted['approval_id'])
                approval.request_body = {**approval.request_body, 'order_amount': 1}
                approval.save(update_fields=['request_body'])
                self.assertIsNone(read_waiver_credit(refund))
                self.assert_odd_waiver_reads(order, segments, reports, amount=None)
                transaction.set_rollback(True)
            self.assertEqual(list(order.transactions.order_by('pk').values()), ledger)

    def assert_odd_waiver_reads(self, order, segments, reports, *, amount):
        def capture(execute, sql, params, many, context):
            self.assertNotIn(sql.lstrip().split()[0].upper(), {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'})
            return execute(sql, params, many, context)

        def read(path, query=None):
            with ExitStack() as stack:
                for alias in self.databases:
                    stack.enter_context(connections[alias].execute_wrapper(capture))
                return self.ok(self.client.get(path, query))

        def assert_income(row):
            self.assertEqual(row['expected_income'], amount)
            self.assertIsNone(row['settled_at'])
            self.assertEqual(row['precise_income'], {
                'coin_units_per_coin': 100, 'expected_income': amount, 'posted_income': amount, 'posted_at': None,
            })

        self.login(self.admin)
        staff_order = f'/api/admin/orders/{order.pk}/'
        seats = {row['provider']: row for row in read(staff_order)['providers']}
        staff_segments = {row['current_provider']['account_id']: row
                          for row in read(staff_order + 'settlement-breakdown/')['providers']}
        self.assertEqual(set(seats), set(segments))
        self.assertEqual(set(staff_segments), set(segments))
        staff_reports = {row['id']: row for row in read('/api/admin/reports/', {'status': 'APPROVED'})['list']}
        for person, report in zip(self.team, reports):
            account_id = self.accounts[person.pk].pk
            assert_income(seats[account_id])
            self.login(person)
            own_order = f'/api/orders/orders/{order.pk}/'
            own = read(own_order)
            assert_income(own)
            self.assertEqual(own['refund_summary']['net_income'], amount)
            own_reports = read('/api/wallet/reports/', {'order_id': order.pk})
            self.assertEqual([row['id'] for row in own_reports], [report.pk])
            for row in (staff_reports[report.pk], own_reports[0]):
                assert_income(row)
                self.assertEqual((row['status'], row['original_payout_amount']),
                                 ('APPROVED', report.payout_amount * 10))
            own_segment = read(own_order + 'settlement-breakdown/')
            for breakdown in (staff_segments[account_id], own_segment):
                self.assertEqual([row['segment_id'] for row in breakdown['main_segments']], [segments[account_id]])
                self.assertEqual(breakdown['status'], 'POSTED' if amount == 0 else 'REVIEW')
                self.assertEqual(breakdown['transaction_refs'], [])
                self.assertIsNone(breakdown['person_settlement']['income_transaction'])
                for row in (breakdown['totals'], breakdown['main_segments'][0]):
                    self.assertEqual((row['net_income_raw'], row['pending_income_raw'], row['posted_income_raw']),
                                     (amount, amount, amount))

    def test_reports_distinguish_verified_zero_from_damaged_waivers_in_both_stores(self):
        def capture(execute, sql, params, many, context):
            if sql.lstrip().split()[0].upper() in {'INSERT', 'UPDATE', 'DELETE', 'REPLACE'}:
                mutations.append((context['connection'].alias, sql))
            return execute(sql, params, many, context)

        def get_readonly(path, params=None):
            with ExitStack() as stack:
                for alias in self.databases:
                    stack.enter_context(connections[alias].execute_wrapper(capture))
                data = self.ok(self.client.get(path, params))
            self.assertEqual(mutations, [])
            return data

        def assert_report(row, report, units, *, verified):
            income = 0 if verified else None
            original = report.payout_amount * units // 10
            self.assertEqual((row['id'], row['status'], row['amount'], row['commission_rate'],
                              row['original_payout_amount'], row['expected_income'], row['payout_amount']),
                             (report.pk, 'APPROVED', report.amount * units // 10, report.commission_rate,
                              original, income, original if verified and units == 10 else income))
            self.assertEqual((row['settlement_status'], row['settled_at']),
                             ('SETTLED' if verified else 'REVIEW', None))
            self.assertEqual(row['precise_income'], {
                'coin_units_per_coin': 100, 'expected_income': income, 'posted_income': income, 'posted_at': None,
            })
            self.assertTrue(row['submitted_at'] and row['audited_at'] and row['entry_image_url']
                            and row['completion_image_url'] and row['result_image_urls'])

        mutations = []
        for store, host, units in ((self.shenglang, 'sl.esports.club', 10), (self.xinan, 'xa.esports.club', 100)):
            with self.subTest(store=store.slug), store_context(store), override_settings(
                    WALLET_HUNDREDTHS_API_ENABLED=units == 100):
                order = self.paid_team(host, units=units)
                reports = [self.approve_report(order, person) for person in self.team]
                body = self.body(order, units=units)
                if units == 10:
                    with transaction.atomic():
                        self.login(self.admin)
                        ordinary = fixture.WaiverFixture.ordinary_request(self, order, body, 'ordinary-dual-report-refund')
                        self.ok(self.client.post(*ordinary, format='json'))
                        row = get_readonly(f'/api/admin/reports/{reports[0].pk}/')
                        self.assertEqual((row['order_payment_status'], row['payout_amount']), ('REFUNDED', 400))
                        self.assertNotIn('original_payout_amount', row)
                        transaction.set_rollback(True)
                posted = self.ok(self.approve(body))
                refund = order.refund_records.get()
                before = list(order.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount'))

                with patch('orders.main_order_waiver.read_waiver_credit', wraps=read_waiver_credit) as read_credit:
                    rows = get_readonly('/api/admin/reports/', {'status': 'APPROVED'})['list']
                    read_credit.assert_called_once()
                self.assertEqual({row['id'] for row in rows}, {report.pk for report in reports})
                first_detail = get_readonly(f'/api/admin/reports/{reports[0].pk}/')
                assert_report(first_detail, reports[0], units, verified=True)
                for person, report in zip(self.team, reports):
                    assert_report(next(row for row in rows if row['id'] == report.pk), report, units, verified=True)
                    self.login(person)
                    mine = get_readonly('/api/wallet/reports/', {'order_id': order.pk})
                    self.assertEqual([row['id'] for row in mine], [report.pk])
                    assert_report(mine[0], report, units, verified=True)
                    summary = mine[0]['refund_summary']
                    self.assertEqual((summary['net_income'], summary['income_coin_units_per_coin'],
                                      summary['income_breakdown_unavailable'], summary['remaining_frozen_amount']),
                                     (0, units, False, 0))

                with transaction.atomic():
                    if units == 10:
                        refund.benefit_effects = {}
                        refund.save(update_fields=['benefit_effects'])
                    else:
                        approval = AdminAuditLog.objects.get(pk=posted['approval_id'])
                        approval.request_body = {**approval.request_body, 'order_amount': 1}
                        approval.save(update_fields=['request_body'])
                    self.login(self.admin)
                    report = reports[0]
                    row = get_readonly(f'/api/admin/reports/{report.pk}/')
                    assert_report(row, report, units, verified=False)
                    self.login(self.team[0])
                    mine = get_readonly('/api/wallet/reports/', {'order_id': order.pk})[0]
                    assert_report(mine, report, units, verified=False)
                    summary = mine['refund_summary']
                    self.assertEqual((summary['net_income'], summary['income_coin_units_per_coin'],
                                      summary['income_breakdown_unavailable'], summary['remaining_frozen_amount']),
                                     (None, None, True, None))
                    transaction.set_rollback(True)
                self.assertEqual(list(order.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')), before)
                self.assertFalse(order.transactions.filter(tx_type=Transaction.TxType.INCOME).exists())
                for report, amount in zip(reports, (400, 250)):
                    report.refresh_from_db()
                    self.assertEqual((report.status, report.payout_amount, report.transaction_id),
                                     (ProviderReport.Status.APPROVED, amount, None))

    def test_candidate_rejections_leave_original_pay_and_no_approval(self):
        with store_context(self.shenglang):
            order = self.paid_team('sl.esports.club', complete=False)
            body = self.body(order)
            self.assertEqual(self.approve(body).status_code, 400)
            self.finish_team(order)
            order.refresh_from_db()
            self.assertEqual(self.approve({**body, 'refund_amount': 500}).status_code, 400)
            with fixture.flow.settlement_time(aftersale_deadline(order) + timedelta(seconds=1)):
                self.assertEqual(self.approve(body).status_code, 400)
            with transaction.atomic():
                log_only(order, action='TRANSFER', operator=self.admin, operator_account=self.accounts[self.admin.pk])
                transferred = self.approve(body)
                self.assertEqual(transferred.status_code, 400)
                self.assertIn('转单记录', str(transferred.data))
                transaction.set_rollback(True)
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(settled_at=timezone.now())
                self.assertEqual(self.approve(body).status_code, 400)
                transaction.set_rollback(True)
            original_fact = order.provider_completion_facts.order_by('pk').first()
            order.provider_completion_facts.filter(pk=original_fact.pk).update(evidence='')
            rejected = self.approve(body)
            self.assertIn('履约', str(rejected.data))
            self.assertEqual(rejected.status_code, 400)
            self.assertFalse(order.aftersales.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=body['client_request_id']).exists())
            self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -1000)])


@skipUnless(settings.SETTINGS_MODULE in {'config.multitenant_mysql_test_settings',
                                         'config.certificate_mysql_test_settings'}
            and settings.ISOLATED_CONTROL_PLANE and connections['default'].vendor == 'mysql',
            'Requires the registered isolated two-store MySQL test runner')
@override_settings(**fixture.WAIVER_SETTINGS)
class DualMainOrderWaiverMySQLRaceTest(DualMainOrderWaiverFixture, APITransactionTestCase):
    post_in_order = fixture.MainOrderWaiverMySQLRaceTest.post_in_order
    ordinary_request = fixture.WaiverFixture.ordinary_request
    assert_refund_conflict = fixture.WaiverFixture.assert_refund_conflict

    def assert_original_refund(self, order, payment, source, request_id):
        refund = order.refund_records.get()
        credit = order.transactions.get(tx_type=Transaction.TxType.REFUND, amount__gt=0)
        amount, units = -payment.amount, payment.coin_units_per_coin
        self.assertEqual((refund.client_request_id, refund.customer_transaction_id, refund.amount),
                         (request_id, credit.pk, order.amount))
        self.assertEqual((credit.wallet_id, credit.amount, credit.coin_units_per_coin, credit.status),
                         (payment.wallet_id, amount, units, Transaction.Status.SUCCESS))
        self.assertEqual(credit.balance_after - credit.balance_before, amount)
        lot_id = source.allocation.lot_id
        source.refresh_from_db()
        allocation = source.allocation
        self.assertEqual((source.refunded_amount, allocation.refunded_amount, allocation.lot_id,
                          allocation.lot.remaining, Wallet.objects.get(pk=payment.wallet_id).balance),
                         (amount, amount, lot_id, 500 * units, 500 * units))
        return refund

    def test_both_stores_serialize_dual_waiver_and_ordinary_refund(self):
        host = 'sl.esports.club'
        with store_context(self.shenglang):
            order = self.paid_team(host)
            self.assertEqual(order._state.db, self.shenglang.database_alias)
            payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
            source = DefaultPaymentSource.objects.select_related('allocation').get(snapshot__order=order)
            body = self.body(order)
            ordinary = self.ordinary_request(order, body, body['client_request_id'])
            self.login(self.admin)
            first, second = self.post_in_order(self.shenglang, host, order, ordinary, (self.route, body))
            self.ok(first)
            self.assertEqual(second.status_code, 409, second.data)
            self.assertEqual(second.data['code'], 409)
            self.assertEqual(second.data['msg'], '此操作编号已用于其他请求')
            detail = second.data['errors']['detail']
            self.assertEqual(detail, '此操作编号已用于其他请求')
            self.assertEqual(detail.code, 'MAIN_ORDER_WAIVER_CONFLICT')
            fresh = self.body(order, key='dual-waiver-fresh')
            third = self.client.post(self.route, fresh, format='json')
            self.assertEqual(third.status_code, 400, third.data)
            self.assertIn('未结算和未退款', str(third.data))
            order.refresh_from_db()
            self.assertEqual((order.status, order.payment_status), ('CANCELLED', 'REFUNDED'))
            self.assertFalse(IdempotencyKey.objects.filter(scope=SCOPE, request_id=body['client_request_id']).exists())
            self.assertFalse(IdempotencyKey.objects.filter(scope=SCOPE, request_id=fresh['client_request_id']).exists())
            self.assertFalse(AdminAuditLog.objects.filter(resource='main-order-waiver-approval').exists())
            refund = self.assert_original_refund(order, payment, source, body['client_request_id'])
            self.assertNotEqual(refund.benefit_effects.get('source'), 'FREE_ORDER')
            self.ok(self.client.post(*ordinary, format='json'))
            replayed = order.refund_records.get()
            self.assertEqual((replayed.pk, replayed.customer_transaction_id), (refund.pk, refund.customer_transaction_id))
            self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'),
                                  [('PAY', -1000), ('REFUND', 1000)])

        host = 'xa.esports.club'
        with store_context(self.xinan):
            order = self.paid_team(host, units=100, available=(20, 14))
            self.assertEqual(order._state.db, self.xinan.database_alias)
            payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
            source = DefaultPaymentSource.objects.select_related('allocation').get(snapshot__order=order)
            body = self.body(order, units=100)
            pending = self.ok(self.approve(body))
            self.assertEqual((pending['status'], pending['shortfall']), ('PENDING_FUNDS', 100))
            self.fund_wallet(self.wallets[1], 1, 'dual-race-shortfall')
            ordinary = self.ordinary_request(order, body, body['client_request_id'])
            first, second = self.post_in_order(self.xinan, host, order, (self.route, body), ordinary)
            posted = self.ok(first)
            self.assert_refund_conflict(second)
            self.assertEqual(posted['approval_id'], pending['approval_id'])
            self.assertEqual(self.ok(self.approve(body)), posted)
            refund = self.assert_original_refund(order, payment, source, body['client_request_id'])
            self.assertEqual((refund.pk, refund.benefit_effects['source']), (posted['refund_id'], 'FREE_ORDER'))
            self.assert_posted(order, posted, units=100, pending=(4000, 2500), wallet=(1000, 1500), deposit=(0, 1000))
