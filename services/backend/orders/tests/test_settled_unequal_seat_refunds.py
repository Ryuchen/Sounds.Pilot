"""Settled unequal-seat refunds reconcile every credit and fail atomically on one shortfall."""
from datetime import timedelta
from django.db import transaction
from django.db.models import Sum
from django.test import override_settings
from rest_framework.test import APITestCase
from engagement.services import allocate_order_points
from orders.models import OrderProvider, OrderRefund
from orders.refund_math import proportional_targets
from orders.tests import test_settled_refunds as fixtures
from orders.tests.factories import make_order, make_service
from orders.tests.test_partial_refunds import RefundFixture
from wallet.models import IncomeHold, ProviderReport, ProviderReportImage, Transaction
from wallet.services import get_wallet


@override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', LEGACY_FORCE_AUTH_COMPAT=False, REQUIRE_ORDER_EVIDENCE_IMAGES=False)
class UnequalSeatSettledRefundTest(RefundFixture, APITestCase):
    def settled_unequal(self, *, amount=30000, bases=(20000, 10000), hold=0):
        # 两个原价份额不等的席位（转单或固定抽成后的形态），仍按各自报单结算入账。
        service = make_service(price=amount, commission_rate=20)
        net = amount * 80 // 100
        incomes = [base * 80 // 100 for base in bases]
        self.assertEqual(sum(bases), amount)
        self.assertEqual(sum(incomes), net)
        order = make_order(self.boss, service, self.provider, customer_account=self.boss_account,
            provider_account=self.provider_account, status='COMPLETED', payment_status='PAID', amount=amount,
            provider_income=net, shop_income=amount - net, commission_rate=20,
            completed_at=self.now - timedelta(hours=75), settlement_mode='REPORT_APPROVAL',
            inviter=None, inviter_account=None, inviter_commission=0, escort_mode='DOUBLE')
        order.income_hold_hours = hold
        order.save(update_fields=['income_hold_hours'])
        providers = (self.provider, self.other)
        for user, base, income in zip(providers, bases, incomes):
            OrderProvider.objects.create(order=order, provider=user, provider_account=self.accounts[user.pk],
                provider_business_cycle=self.accounts[user.pk].business_cycle,
                settlement_base=base, provider_income=income, commission_rate=20)
        from orders.service_settlement import legacy_report_next_subject_id
        from orders.tests.test_release_flow import settlement_time
        from wallet.settlement_clocks import record, sample
        submitted = self.now - timedelta(hours=74)
        for user, base, income in zip(providers, bases, incomes):
            report = ProviderReport.objects.create(auditor=self.admin_user, order=order, provider=user,
                provider_account=self.accounts[user.pk], amount=base, payout_amount=income,
                status='APPROVED', game_name='隔离不等额席位样例', entry_image='test/entry.png',
                completion_image='test/completion.png', commission_rate=20,
                submitted_at=submitted, audited_at=submitted)
            ProviderReportImage.objects.create(report=report, image='test/result.png')
            with transaction.atomic(), settlement_time(submitted):
                subject = legacy_report_next_subject_id(order, report.pk)
                clock = sample()
                record(order, 'SUBMISSION', subject, 'SUBMIT', clock)
                record(order, 'SUBMISSION', subject, 'REVIEW', clock)
        with transaction.atomic():
            self.boss_wallet.refresh_from_db()
            before = self.boss_wallet.balance
            self.boss_wallet.balance -= amount
            self.boss_wallet.save(update_fields=['balance'])
            Transaction.objects.create(wallet=self.boss_wallet, order=order, tx_type='PAY', amount=-amount,
                balance_before=before, balance_after=self.boss_wallet.balance)
            allocate_order_points(order, self.boss_wallet, before)
        with transaction.atomic():
            from orders.services import settle_order
            settle_order(order)
            if hold:
                fixtures.hold_settled_income(order, providers, hold)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        fixtures.open_timely_case(self, order, submitted)
        return order

    def wallet_of(self, user):
        return get_wallet(user=user, account=self.accounts[user.pk])

    def test_unequal_seat_partial_refunds_match_exact_credit_targets(self):
        profiles = (self.provider.escort_profile, self.other.escort_profile)
        for profile in profiles:
            profile.completed_order_count = 2
            profile.save(update_fields=['completed_order_count'])
        order = self.settled_unequal(amount=30000, bases=(20000, 10000))
        credits = list(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME'], amount__gt=0).order_by('pk'))
        weights = {row.pk: row.amount for row in credits}
        # 样本必须真是不等额份额，否则退化成既有等座双陪用例。
        self.assertEqual(sorted(weights.values()), [6000, 8000, 16000])
        clocks = order.completed_at, order.settled_at

        def counts():
            for profile in profiles:
                profile.refresh_from_db()
            return [profile.completed_order_count for profile in profiles]

        self.assertEqual(counts(), [3, 3])
        cumulative = 0
        for amount in (999, 1, 29000):
            preview = self.preview_amount(order, amount)
            self.assertEqual(preview['recovery_total'], amount)
            self.assertEqual(sum(row['income_amount'] for row in preview['recoveries']), amount)
            self.assertTrue(preview['eligible'])
            self.assertEqual(preview['shortfalls'], [])
            cumulative += amount
            expected = proportional_targets(weights, cumulative)
            self.ok(self.pay_refund(order, amount, token=preview['plan_token']))
            order.refresh_from_db()
            # 逐笔冲正等于累计精确份额：多人多轮既不少收也不多扣，方向只增不减。
            for credit in credits:
                actual = -(credit.reversals.aggregate(v=Sum('amount'))['v'] or 0)
                self.assertEqual(actual, expected[credit.pk])
            if cumulative < order.amount:
                self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'PARTIALLY_REFUNDED'))
                self.assertEqual((order.completed_at, order.settled_at), clocks)
                self.assertEqual(counts(), [3, 3])
        self.assertEqual((order.status, order.payment_status), ('CANCELLED', 'REFUNDED'))
        self.assertEqual(counts(), [2, 2])
        provider_wallet, other_wallet = self.wallet_of(self.provider), self.wallet_of(self.other)
        provider_wallet.refresh_from_db(); other_wallet.refresh_from_db()
        self.platform.refresh_from_db(); self.boss_wallet.refresh_from_db()
        self.assertEqual((provider_wallet.balance, other_wallet.balance), (0, 0))
        self.assertEqual((self.platform.balance, self.boss_wallet.balance), (0, 100000))
        self.assertEqual(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME']).aggregate(v=Sum('amount'))['v'], 0)
        self.assertEqual([row.amount for row in OrderRefund.objects.filter(order=order).order_by('pk')], [999, 1, 29000])

    def test_unequal_seats_recover_own_frozen_income_before_available_balance(self):
        order = self.settled_unequal(amount=30000, bases=(20000, 10000), hold=72)
        provider_wallet, other_wallet = self.wallet_of(self.provider), self.wallet_of(self.other)
        income_a = order.transactions.get(wallet__user=self.provider, tx_type='INCOME', remark=f'订单收入：{order.order_no}')
        income_b = order.transactions.get(wallet__user=self.other, tx_type='INCOME', remark=f'订单收入：{order.order_no}')
        hold_a = IncomeHold.objects.get(income_transaction=income_a)
        hold_b = IncomeHold.objects.get(income_transaction=income_b)
        self.assertEqual((hold_a.amount, hold_b.amount), (16000, 8000))
        provider_wallet.refresh_from_db(); other_wallet.refresh_from_db()
        # 结算即全额冻结：两个席位可用余额都是零，承担只能先冲各自本单待结。
        self.assertEqual((provider_wallet.balance, provider_wallet.frozen_amount), (0, 16000))
        self.assertEqual((other_wallet.balance, other_wallet.frozen_amount), (0, 8000))
        credits = {row.pk: row for row in order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME'], amount__gt=0)}
        weights = {pk: row.amount for pk, row in credits.items()}
        shop_pk = next(pk for pk, row in credits.items() if row.tx_type == 'SHOP_INCOME')
        cumulative = 0
        prev = proportional_targets(weights, 0)
        for amount in (999, 30000 - 999):
            preview = self.preview_amount(order, amount)
            cumulative += amount
            expected = proportional_targets(weights, cumulative)
            rows = {row['wallet_id']: row for row in preview['recoveries']}
            # 试算按本轮增量列来源：席位先冲各自本单待结，门店份额仍走可用余额。
            self.assertEqual(rows[provider_wallet.pk]['held_amount'], expected[income_a.pk] - prev[income_a.pk])
            self.assertEqual(rows[provider_wallet.pk]['available_required'], 0)
            self.assertEqual(rows[other_wallet.pk]['held_amount'], expected[income_b.pk] - prev[income_b.pk])
            self.assertEqual(rows[other_wallet.pk]['available_required'], 0)
            self.assertEqual(rows[self.platform.pk]['held_amount'], 0)
            self.assertEqual(rows[self.platform.pk]['available_required'], expected[shop_pk] - prev[shop_pk])
            self.assertTrue(preview['eligible'])
            self.assertEqual(preview['shortfalls'], [])
            self.ok(self.pay_refund(order, amount, token=preview['plan_token']))
            hold_a.refresh_from_db(); hold_b.refresh_from_db()
            self.assertEqual(hold_a.recovered_amount, expected[income_a.pk])
            self.assertEqual(hold_b.recovered_amount, expected[income_b.pk])
            if cumulative < order.amount:
                self.assertIsNone(hold_a.cancelled_at)
                self.assertIsNone(hold_b.cancelled_at)
            prev = expected
        provider_wallet.refresh_from_db(); other_wallet.refresh_from_db()
        self.platform.refresh_from_db(); self.boss_wallet.refresh_from_db()
        self.assertEqual((provider_wallet.balance, provider_wallet.frozen_amount), (0, 0))
        self.assertEqual((other_wallet.balance, other_wallet.frozen_amount), (0, 0))
        self.assertEqual(self.platform.balance, 0)
        self.assertEqual(self.boss_wallet.balance, 100000)
        for hold in (hold_a, hold_b):
            # 各自冻结恰好收回本人本单份额后一次性取消，不互相挤占。
            self.assertEqual(hold.recovered_amount, hold.amount)
            self.assertIsNotNone(hold.cancelled_at)

    def test_one_seat_shortfall_blocks_whole_refund_until_funds_are_complete(self):
        order = self.settled(double=True, timely_case=True)
        other_wallet = self.wallet_of(self.other)
        other_wallet.balance = 0
        other_wallet.save(update_fields=['balance'])
        before = self.snapshot()
        preview = self.preview_amount(order, 2500)
        # 试算不先扣任何人：不足席位列为缺口，充足席位保留整份份额待同一笔执行。
        self.assertFalse(preview['eligible'])
        self.assertEqual(len(preview['shortfalls']), 1)
        self.assertEqual(preview['shortfalls'][0]['wallet_id'], other_wallet.pk)
        self.assertEqual((preview['shortfalls'][0]['required'], preview['shortfalls'][0]['available'],
                          preview['shortfalls'][0]['shortfall']), (1000, 0, 1000))
        funded = next(row for row in preview['recoveries'] if row['wallet_id'] == self.provider_wallet.pk)
        self.assertEqual((funded['income_amount'], funded['available_required'], funded['shortfall']), (1000, 1000, 0))
        response = self.pay_refund(order, 2500, key='shortfall-blocked', token=preview['plan_token'])
        self.assertEqual(response.data['errorCode'], 'REFUND_RECOVERY_INSUFFICIENT')
        self.assertNotEqual(response.data['code'], 0)
        self.assertEqual(before, self.snapshot())
        # 补足后旧试算指纹已变，必须先重新试算；锁内重算只执行一次，不沿用旧结论多发。
        stale = preview['plan_token']
        other_wallet.refresh_from_db()
        other_wallet.balance = 4000
        other_wallet.save(update_fields=['balance'])
        after_topup = self.snapshot()
        response = self.pay_refund(order, 2500, key='stale-token', token=stale)
        self.assertEqual(response.data['errorCode'], 'REFUND_PLAN_CHANGED')
        self.assertEqual(after_topup, self.snapshot())
        token = self.preview_amount(order, 2500)['plan_token']
        self.ok(self.pay_refund(order, 2500, key='after-topup', token=token))
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'PARTIALLY_REFUNDED'))
        self.assertEqual([row.amount for row in OrderRefund.objects.filter(order=order).order_by('pk')], [2500])
        credits = list(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME'], amount__gt=0).order_by('pk'))
        weights = {row.pk: row.amount for row in credits}
        expected = proportional_targets(weights, 2500)
        for credit in credits:
            actual = -(credit.reversals.aggregate(v=Sum('amount'))['v'] or 0)
            self.assertEqual(actual, expected[credit.pk])
