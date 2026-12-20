from dataclasses import asdict, replace

from django.test import SimpleTestCase

from orders.payment_calculation import Fee, Policy, Share, calculate, recovery, responsibility, seat_refunds


PLATFORM = Fee('platform', 'PLATFORM', 'BEFORE', 1, 100, 0, 0, None, 'EXACT', 'REPRICE')
FIXED = Fee('order', 'FIXED', 'BEFORE', 2, 0, 100, 0, None, 'FLOOR', 'FULL_ONLY')
BASE = Policy('store-v1', (PLATFORM,), 0, 'FLOOR', ('PENDING', 'WALLET', 'DEPOSIT'),
              ('PREPAID', 'GIFT', 'COMPENSATION'))


def payment(original, paid, cut, *, gift=0, compensation=0):
    return dict(original=original, sources=dict(PREPAID=paid-gift-compensation, GIFT=gift,
                                                COMPENSATION=compensation),
                shares=[Share(1, original, 'PERCENT', cut)])


class CalculationTests(SimpleTestCase):
    def test_mixed_seats_cap_and_cumulative_cent_residual(self):
        seats = [Share(2, 2000, 'PERCENT', 20), Share(1, 1000, 'FIXED', 53)]
        full, = seat_refunds(seats, 3000, 1000, [(3000, [1, 2])])
        self.assertEqual([(r['account_id'], r['extra_compensation'], r['shop_return']) for r in full],
                         [(1, 53, 0), (2, 200, 200)])
        parts = seat_refunds(seats[::-1], 3000, 1000, [(1, [2, 1]), (999, [1, 2]), (2000, [2, 1])])
        for row in full:
            for field in ('refunded', 'income_return', 'extra_compensation', 'provider_due', 'shop_return'):
                self.assertEqual(sum(r[field] for part in parts for r in part if r['account_id'] == row['account_id']),
                                 row[field])
        changed = seat_refunds(seats, 3000, 1000, [(900, [1]), (2099, [1, 2]), (1, [1, 2])])
        for seat in full:
            self.assertEqual(sum(r['provider_due'] for part in changed for r in part
                                 if r['account_id'] == seat['account_id']), seat['provider_due'])
        only, = seat_refunds(seats, 3000, 0, [(1000, [1])])
        self.assertEqual([(r['account_id'], r['provider_due'], r['shop_return']) for r in only], [(1, 947, 53)])
        for scope in ([], [1, 1], [3], [1]):
            with self.assertRaises(ValueError):
                seat_refunds(seats, 3000, 0, [(1001, scope)])

    def test_linear_refund_compensation_and_cumulative_rounding(self):
        facts = payment(101000, 90900, 20)
        for rate, extra in [(0, 0), (500, 2525), (1000, 5050), (1500, 7575), (2000, 10100)]:
            policy = Policy.parse(asdict(replace(BASE, refund_compensation_bps=rate)))
            single = calculate(policy, **facts, refunds=[(90900, 0, {1: 1})])
            many = calculate(policy, **facts, refunds=[(v, 0, {1: 1}) for v in (40000, 100, 50800)])
            self.assertEqual(single['liability'], {1: 80800 + extra})
            self.assertEqual(single['refund_splits'], [dict(provider_due=80800 + extra, extra_compensation=extra,
                                                           income_return=80800, shop_return=10100 - extra)])
            for key in ('liability', 'store_profit', 'provider_retained', 'rounding_surplus'):
                self.assertEqual(many[key], single[key])
            for key in single['refund_splits'][0]:
                self.assertEqual(sum(r[key] for r in many['refund_splits']), single['refund_splits'][0][key])
            self.assertEqual((single['rounding_surplus'], single['store_profit']), (0, extra))
        partial = calculate(replace(BASE, refund_compensation_bps=1000), **facts, refunds=[(40000, 0, {1: 1})])
        self.assertEqual(partial['refund_splits'], [dict(provider_due=37778, extra_compensation=2222,
                                                       income_return=35556, shop_return=2222)])
        for rate in (-1, 10001, True, 0.1):
            with self.assertRaises(ValueError):
                calculate(replace(BASE, refund_compensation_bps=rate), **facts)

    def test_half_cent_tie_preserves_original_income(self):
        # 1.00 paid, 0.99 income. Splitting the last cent cannot create a second cent.
        facts = payment(100, 100, 1)
        result = calculate(replace(BASE, refund_compensation_bps=50), **facts,
                           refunds=[(50, 0, {1: 1}), (50, 0, {1: 1})])
        parts = result['refund_splits']
        self.assertEqual(sum(r['income_return'] for r in parts), 99)
        self.assertEqual(sum(r['extra_compensation'] for r in parts), 1)
        self.assertEqual(sum(r['shop_return'] for r in parts), 0)

    def test_t37_phases_and_frozen_partial(self):
        facts = payment(20000, 17000, 30)
        for p, f, commission, profit in [('BEFORE', 'BEFORE', 270, 2430), ('BEFORE', 'AFTER', 280, 2420),
                                         ('AFTER', 'BEFORE', 290, 2410), ('AFTER', 'AFTER', 300, 2400)]:
            policy = replace(BASE, referral_bps=1000, fees=(replace(FIXED, phase=f), replace(PLATFORM, phase=p)))
            result = calculate(policy, **facts)
            self.assertEqual((result['referral'], result['store_profit']), (commission, profit))
            if commission == 270:
                snapshot = asdict(policy)
        refund = calculate(Policy.parse(snapshot), **facts, refunds=[(1000, 0, {1: 1})])
        self.assertEqual([x['amount'] for x in refund['fees']], [190, 100])
        self.assertEqual(refund['referral'], 271)
        loss = calculate(policy, **payment(20000, 15000, 20), funding_received=1000)
        self.assertEqual((loss['referral'], loss['funding_required'], loss['funding_shortfall']), (0, 1000, 0))

    def test_t64_same_account_and_repeated_recovery(self):
        result = calculate(replace(BASE, referral_bps=1000), **payment(20000, 17000, 30),
                           referral_paid=280, refunds=[(17000, 0, {1: 1})])
        self.assertEqual((result['liability'], result['referral'], result['referral_due']), ({1: 17000}, 280, 0))
        self.assertEqual(result['store_profit'], 2720)
        balances = dict(PENDING=5000, WALLET=1200, DEPOSIT=500)
        plan = recovery(BASE, 17000, 11000, balances)
        self.assertEqual(plan['deductions'], dict(PENDING=5000, WALLET=1000, DEPOSIT=0))
        self.assertFalse(recovery(BASE, 17000, 0, balances)['executable'])
        self.assertEqual(recovery(BASE, 17000, 17000, balances)['due'], 0)
        self.assertEqual(responsibility(5100, {1: 12500, 2: 12500}), {1: 2600, 2: 2600})

    def test_t76_compensation_requires_collection_not_marketing(self):
        policy = replace(BASE, fees=(), referral_bps=1000)
        self.assertEqual(calculate(policy, **payment(10000, 10000, 20, gift=2000))['store_profit'], 0)
        facts = payment(10000, 10000, 20, compensation=2000)
        pending = calculate(policy, **facts)
        self.assertIsNone(pending['referral_due'])
        self.assertEqual(pending['gift_cost'], 0)
        verified = calculate(policy, **facts, compensation_collected=2000)
        self.assertEqual((verified['referral'], verified['store_profit']), (200, 1800))
        returned = calculate(policy, **facts, compensation_collected=2000, refunds=[(9000, 0, {1: 1})])
        self.assertEqual((returned['restored']['COMPENSATION'], returned['compensation_unverified']), (1000, 0))

    def test_t242_original_basis_and_refund_deltas(self):
        from wallet.models import compute_withdraw_tax

        million = calculate(BASE, **payment(100000000, 100000000, 20))
        self.assertEqual((million['fees'][0]['amount'], million['provider_retained']), (1000000, 80000000))
        withdrawal = million['provider_retained']
        tax = compute_withdraw_tax(withdrawal, 2)
        self.assertEqual((tax, withdrawal - tax, million['store_profit']), (1600000, 78400000, 19000000))
        self.assertEqual(sum(calculate(BASE, **payment(25600, 25600, 20))['fees'][0]['amount']
                             for _ in range(2)), 512)
        facts = payment(100000, 70000, 20, gift=15000, compensation=5000)
        facts['points_discount'] = 10000
        first = [(35000, 5000, {1: 1})]
        partial = calculate(BASE, **facts, refunds=first, compensation_collected=5000)
        self.assertEqual((partial['fees'][0]['amount'], partial['fees'][0]['reversed']), (600, 400))
        self.assertEqual(partial['restored']['PREPAID'], 35000)
        full = calculate(BASE, **facts, refunds=first + first)
        self.assertEqual((full['fees'][0]['amount'], full['net_original'], full['restored']), (0, 0, facts['sources']))
        cancelled = calculate(BASE, **facts, refunds=[(70000, 10000, {})], cancelled=True)
        self.assertEqual((cancelled['fees'][0]['reversed'], cancelled['provider_retained']), (0, 0))

    def test_invalid_or_duplicate_terms_and_over_refund(self):
        for fees in [(PLATFORM, PLATFORM), (PLATFORM, replace(FIXED, position=1))]:
            with self.assertRaises(ValueError):
                replace(BASE, fees=fees)
        for change in [dict(phase=''), dict(rate_bps=1.5), dict(position=True), dict(refund='KEEP')]:
            with self.assertRaises(ValueError):
                replace(PLATFORM, **change)
        with self.assertRaises(ValueError):
            calculate(BASE, **payment(10000, 9900, 30), refunds=[(10000, 0, {1: 1})])
        with self.assertRaises(ValueError):
            calculate(BASE, **payment(10000, 9900, 30), refunds=[(500, 0, {2: 1})])

    def test_compare_points_checkout_and_negotiated_refund(self):
        from orders.points_funding_plan import plan_points_funding
        from orders.points_negotiation_preview import funding_after_refund
        from orders.settlement import build_provider_shares

        policy = replace(BASE, fees=(), referral_bps=1000)
        old = plan_points_funding(deal_units=2000, point_discount_units=300,
                                  shares=build_provider_shares(2000, [{'commission_rate': 20}]), inviter_rate=10)
        facts = payment(20000, 17000, 20)
        new = calculate(policy, **facts, points_discount=3000)
        self.assertEqual((old.inviter_income_units * 10, new['referral']), (1700, 100))
        self.assertEqual((old.additional_store_funding_units * 10, new['funding_required']), (700, 0))
        refund = funding_after_refund(principal_units=1700, gift_units=0, compensation_units=0,
            returned_prepaid_units=400, returned_gift_units=0, returned_compensation_units=0,
            provider_income_units=1600, pending_deduction_units=400, provider_external_units=0,
            inviter_rate=10, allocated_units=700)
        revised = calculate(policy, **facts, points_discount=3000, refunds=[(4000, 0, {1: 1})], funding_received=700)
        self.assertEqual((refund.inviter_income_units * 10, revised['referral']), (1300, 100))
        self.assertEqual((revised['unused_funding'], revised['store_profit']), (700, 900))

    def test_configured_fee_caps_rounding_fixed_share_and_recovery_order(self):
        fee = Fee('channel', 'NET_PAID', 'BEFORE', 1, 150, 0, 10, 100, 'HALF_UP', 'REPRICE')
        policy = replace(BASE, fees=(fee,), recovery_order=('PENDING', 'DEPOSIT', 'WALLET'))
        facts = payment(10000, 9000, 20)
        facts['shares'] = [Share(1, 10000, 'FIXED', 2100)]
        result = calculate(policy, **facts, refunds=[(4500, 0, {1: 1})])
        self.assertEqual((result['fees'][0]['amount'], result['fees'][0]['reversed']), (68, 32))
        self.assertEqual(result['provider_retained'], 3400)
        cover = recovery(policy, 200, 0, dict(PENDING=0, DEPOSIT=300, WALLET=400))
        self.assertEqual(cover['deductions']['DEPOSIT'], 200)
