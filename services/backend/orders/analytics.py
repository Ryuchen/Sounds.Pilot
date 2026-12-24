"""Read-only net turnover and actual provider income for partially refunded orders."""
from collections import defaultdict
from django.db.models import BigIntegerField, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import OrderRefund
from .referral_evidence import REFERRAL_REMARK_PREFIXES
from .refund_math import proportional_targets


def with_net_amount(qs):
    # 独立汇总每笔订单的退款，避免多人履约等关联查询把退款重复相加。
    sums = (OrderRefund.objects.filter(order_id=OuterRef('pk')).order_by()
            .values('order_id').annotate(total=Sum('amount')).values('total'))
    returned = Coalesce(Subquery(sums, output_field=BigIntegerField()), Value(0), output_field=BigIntegerField())
    return qs.annotate(_net_paid_amount=F('amount') - returned)


def _service_totals(credits, account_id, user_id):
    """原入账、净入账均折回原订单单位。归属矛盾或无法精确换算时不猜测。"""
    original = net = 0
    for tx in credits:
        wallet = tx.wallet
        if not ((account_id and wallet.account_id == account_id) or (user_id and wallet.user_id == user_id)):
            continue
        if (tx.status != 'SUCCESS' or (account_id and wallet.account_id and wallet.account_id != account_id)
                or (user_id and wallet.user_id and wallet.user_id != user_id)
                or tx.balance_after != tx.balance_before + tx.amount):
            return None
        try:
            amount = convert_coin_units(tx.amount, tx.coin_units_per_coin, COIN_HUNDREDTHS)
            remaining = amount
            for row in tx.reversals.all():
                if row.status == 'FAILED':
                    continue
                if (row.status != 'SUCCESS' or row.wallet_id != tx.wallet_id or row.order_id != tx.order_id
                        or row.tx_type != tx.tx_type
                        or row.amount >= 0 or row.balance_after != row.balance_before + row.amount):
                    return None
                remaining += convert_coin_units(row.amount, row.coin_units_per_coin, COIN_HUNDREDTHS)
            if remaining < 0:
                return None
            original += convert_coin_units(amount, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
            net += convert_coin_units(remaining, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
        except ValueError:
            return None
    return original, net


def provider_share_entries(order, members):
    """Keep the original attribution and the net turnover from each share."""
    if not members:
        return [(order.provider_account_id, order.provider_id, order._net_paid_amount,
                 order.provider_income, order.grabbed_at or order.created_at)]
    refunded = {}
    if order._net_paid_amount != order.amount and order.amount:
        weights = {row.pk: row.settlement_base for row in members if row.settlement_base > 0}
        total_base = sum(weights.values())
        refund_base = (order.amount - order._net_paid_amount) * total_base // order.amount
        refunded = proportional_targets(weights, refund_base)
    return [(row.provider_account_id, row.provider_id, row.settlement_base - refunded.get(row.pk, 0),
             row.provider_income, row.created_at) for row in members]


def partial_shares_by_order(queryset, *, include_refunded=False):
    states = ('PARTIALLY_REFUNDED', 'REFUNDED') if include_refunded else ('PARTIALLY_REFUNDED',)
    orders = with_net_amount(queryset.filter(payment_status__in=states, amount__gt=0)).prefetch_related(
        'providers', 'transactions__wallet', 'transactions__reversals', 'refund_records')
    result = defaultdict(list)
    for order in orders.iterator(chunk_size=200):
        members = [row for row in order.providers.all() if not row.released_at or row.settlement_base > 0 or row.provider_income > 0]
        entries = provider_share_entries(order, members)
        credits = [tx for tx in order.transactions.all() if tx.status != 'FAILED' and not tx.reversal_of_id
                   and tx.amount > 0 and tx.tx_type in ('INCOME', 'GIFT')
                   and not tx.remark.startswith(REFERRAL_REMARK_PREFIXES)]
        refunds = list(order.refund_records.all())
        allocations = refunds[0].negotiated_allocation if len(refunds) == 1 else []
        negotiated = {row['share_id']: row for row in allocations
                      if row.get('role') == 'PROVIDER' and row.get('share_id')}
        # A negotiated termination credits an unsettled share only after its
        # agreed burden is deducted. Validate the retained totals against the
        # actual wallet entries, including reversals of earlier settlements.
        negotiated_income = {}
        if negotiated and members and all(row.pk in negotiated for row in members):
            groups = defaultdict(list)
            for row in members:
                groups[(row.provider_account_id, row.provider_id)].append(row)
            for (account_id, user_id), shares in groups.items():
                totals = _service_totals(credits, account_id, user_id)
                allocated = [negotiated[row.pk] for row in shares]
                expected_original = sum(item['entitlement'] if item['settled'] else item['retained'] for item in allocated)
                if (all(item['entitlement'] == row.provider_income for item, row in zip(allocated, shares))
                        and totals == (expected_original, sum(item['retained'] for item in allocated))):
                    negotiated_income.update({row.pk: item['retained'] for item, row in zip(allocated, shares)})
        for index, (account_id,user_id,amount,snapshot,accepted_at) in enumerate(entries):
            if negotiated:
                income = negotiated_income.get(members[index].pk) if members else None
            else:
                totals = _service_totals(credits, account_id, user_id)
                income = totals[1] if totals and totals[0] == snapshot else None
            result[order.pk].append({'provider_account_id':account_id,'provider_id':user_id,'amount':amount,
                'income':income,'income_review_order_id':order.pk if income is None else None,
                'count':1,'accepted_at':accepted_at,'is_gift':order.is_gift_snapshot})
    return result
