"""Read-only comparison against original credits, never against a current wallet balance."""
from dataclasses import replace

from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .payment_calculation import Share, calculate
from .platform_service_fee_points import returned_points_value
from .referral_evidence import paid_referral_credits


def money(value, units=LEGACY_COIN_UNITS):
    if type(value) is not int or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
        return None
    return convert_coin_units(value, units, COIN_HUNDREDTHS)


class Checks:
    def __init__(self):
        self.differences = []
        self.unknown = []

    def compare(self, key, expected, actual):
        if expected is None or actual is None:
            self.unknown.append(key)
        elif expected != actual:
            item = dict(key=key, expected=expected, actual=actual)
            if type(actual) is int and type(expected) is int:
                item['delta'] = actual - expected
            self.differences.append(item)

    def result(self):
        return dict(status='DIFFERENCE' if self.differences else 'UNKNOWN' if self.unknown else 'MATCH',
                    differences=self.differences, unknown=self.unknown)


def verified_returned_points(order, row):
    ledger = row.points_ledger
    if row.redemption.order_id != order.pk:
        raise ValueError('积分原付款不符')
    if not row.points_hundredths and not ledger:
        return 0
    if (not ledger or ledger.order_id != order.pk or ledger.account_id != order.customer_account_id
            or ledger.kind != 'ORDER_POINTS_RETURN' or ledger.amount != row.points_hundredths):
        raise ValueError('积分返还流水不符')
    return ledger.amount


def point_credit_value(order, row):
    points = verified_returned_points(order, row)
    return returned_points_value(row.redemption, points) if points else 0


def compare_payment(funds, report, policy):
    order = funds.order
    checks = Checks()
    if (order.is_gift_snapshot or order.required_provider_count != 1 or not order.provider_account_id
            or len(report['segments']) > 1 or report['addons'] or not report['original']
            or not report['sources'] or report['ledger']['differences']):
        return {'status': 'UNKNOWN', 'unknown': ['payment.scope_or_evidence']}
    cancelled = order.status == 'CANCELLED' and not order.in_service_at
    if not cancelled and not order.settled_at:
        return {'status': 'UNKNOWN', 'unknown': ['payment.not_settled']}
    sources = dict.fromkeys(policy.restore_order, 0)
    restored = sources.copy()
    for row in report['sources']:
        kind = 'PREPAID' if 'card' in row else row['kind']
        if kind not in sources or row['amount'] is None:
            return {'status': 'UNKNOWN', 'unknown': ['payment.source']}
        sources[kind] += row['amount']
        if 'card' in row:
            restored[kind] = report['returned']
        elif row['returned'] is not None:
            restored[kind] += row['returned']
        else:
            checks.unknown.append('source.returned')
    if sum(sources.values()) != report['paid'] or report['returned'] is None:
        return {'status': 'UNKNOWN', 'unknown': ['payment.total']}
    if not order.inviter_account_id:
        if order.inviter_id or order.inviter_commission:
            return {'status': 'UNKNOWN', 'unknown': ['referral.identity']}
        policy = replace(policy, referral_bps=0)
    provider = order.provider_account_id
    redemption = getattr(order, 'points_redemption', None)
    refunds = []
    records = sorted(funds.refunds, key=lambda row: (row.created_at, row.pk))
    for refund in records:
        if refund.negotiated_allocation:
            return {'status': 'UNKNOWN', 'unknown': ['refund.agreement']}
        point_return = getattr(refund, 'points_refund', None)
        if redemption and not point_return:
            return {'status': 'UNKNOWN', 'unknown': ['refund.points']}
        coins = point_return.coin_units if point_return else refund.amount
        try:
            equivalent = point_credit_value(order, point_return) if point_return else 0
        except ValueError:
            return {'status': 'UNKNOWN', 'unknown': ['refund.points_ledger']}
        refunds.append((money(coins), equivalent, {provider: 1}))
    if sum(r[0] for r in refunds) != report['returned']:
        return {'status': 'UNKNOWN', 'unknown': ['refund.credits']}
    if any(t['amount'] is None for t in report['postings']):
        return {'status': 'UNKNOWN', 'unknown': ['payment.units']}
    transactions = [tx for tx in funds.transactions if tx.reversal_of_id is None and tx.tx_type == 'INCOME']
    try:
        referral = paid_referral_credits(order, transactions)
        if len(referral) > 1 or any(tx.created_at == r.created_at for tx in referral for r in records):
            return {'status': 'UNKNOWN', 'unknown': ['referral.timing']}
        paid = sum(money(tx.amount, tx.coin_units_per_coin) for tx in referral) if referral else None
        cut = money(order.commission_fixed) if order.commission_type == 'FIXED' else order.commission_rate
        share = Share(provider, report['original'], order.commission_type, cut)
        facts = dict(original=report['original'], sources=sources, shares=[share],
                     points_discount=money(redemption.discount_units) if redemption else 0)
        before_posting = sum(r.created_at < order.settled_at for r in records) if order.settled_at else 0
        if before_posting:
            checks.unknown.append('refund.pending_vs_collected')
        initial = calculate(policy, **facts)
        at_referral = (calculate(policy, **facts, refunds=refunds[:sum(
            r.created_at < referral[0].created_at for r in records)]) if referral else initial)
        candidate = calculate(policy, **facts, refunds=refunds, cancelled=cancelled, referral_paid=paid)
    except ValueError:
        return {'status': 'UNKNOWN', 'unknown': ['payment.terms']}
    if report['ledger']['unknown']:
        checks.unknown.extend(report['ledger']['unknown'])
    if candidate['compensation_unverified']:
        checks.unknown.append('compensation.collection')
    if candidate['funding_required']:
        checks.unknown.append('funding.receipts')
    if not cancelled:
        checks.compare('referral.original', at_referral['referral'], paid if paid is not None else
                       (0 if order.settled_at and not order.inviter_commission else None))
    uncollected = None
    if not cancelled and not before_posting:
        checks.compare('provider.gross', initial['gross_by_account'][provider], report['settlement']['gross'])
        checks.compare('shop.gross', initial['shop_posting'], sum(
            t['amount'] for t in report['postings'] if t['kind'] == 'SHOP_INCOME' and not t['reversal_of']))
        if refunds and not any(k.endswith(('.adjustments', '.recovery')) for k in checks.unknown):
            service = {t.pk for t in transactions if t not in referral and t.wallet.account_id == provider}
            approvals = {r.approved_recovery_id for r in records if r.approved_recovery_id}
            recovered = sum(-t['amount'] for t in report['postings'] if t['reversal_of'] in service)
            recovered += sum(item['collected'] for item in report['adjustments']
                             if item['id'] in approvals and item['income'] in service and item['collected'])
            checks.compare('provider.recovered', candidate['liability'][provider], recovered)
            uncollected = max(candidate['liability'][provider] - recovered, 0)
            if uncollected:
                candidate['referral_due'] = None
    checks.compare('sources.restored', candidate['restored'], restored)
    platform = [f for f in policy.fees if f.basis == 'PLATFORM']
    if platform or report['fees']:
        entry = next((f for f in candidate['fees'] if platform and f['code'] == platform[0].code), None)
        observed = report['fees'][0]['retained'] if len(report['fees']) == 1 else None
        checks.compare('platform.retained', entry['amount'] if entry else None, observed)
    if len(policy.fees) != len(platform):
        checks.unknown.append('other_fee.postings')
    return dict(**checks.result(), candidate=candidate, uncollected=uncollected)
