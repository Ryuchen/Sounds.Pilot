"""Only a paired aftersale debit makes a compensation lot spendable as settlement cash."""
from rest_framework.exceptions import ValidationError

from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
from .aftersale_income_adjustment import AdjustmentConflict, verify_adjustment_transaction
from .models import AfterSaleIncomeAdjustment


def verified_award(lot, wallet_id):
    try:
        award = AfterSaleIncomeAdjustment.objects.select_related(
            'case__order', 'original_income__wallet', 'adjustment', 'compensation_credit__wallet',
            'compensation_lot').get(compensation_lot_id=lot.pk, status='APPROVED')
    except AfterSaleIncomeAdjustment.DoesNotExist:
        if lot.source_key.startswith('compensation:'):
            raise ValidationError('赔付批次缺少审批和扣收凭证')
        return None
    try:
        verify_adjustment_transaction(award)
    except AdjustmentConflict as exc:
        raise ValidationError('赔付发放与实扣凭证待核对') from exc
    if award.compensation_credit.wallet_id != wallet_id:
        raise ValidationError('赔付与原收款钱包不一致')
    from engagement.models import OrderFundingAllocation
    from .addon_payment_models import OrderAddonFundingAllocation

    used = convert_coin_units(lot.remaining, lot.coin_units_per_coin, 100)
    for row in OrderFundingAllocation.objects.filter(lot=lot).select_related('order'):
        terms = row.order.funding_terms or {}
        if row.kind != 'COMPENSATION' or row.order.customer_account_id != lot.account_id or not isinstance(terms, dict):
            raise ValidationError('赔付主单分配待核对')
        used += convert_coin_units(row.amount - row.refunded_amount, terms.get('coin_units_per_coin', LEGACY_COIN_UNITS), 100)
    for row in OrderAddonFundingAllocation.objects.filter(lot=lot).select_related('payment__intent'):
        if row.kind != 'COMPENSATION' or row.payment.intent.buyer_id != lot.account_id:
            raise ValidationError('赔付加购分配待核对')
        used += convert_coin_units(row.amount - row.refunded_amount, row.payment.coin_units_per_coin, 100)
    if used > award.amount_hundredths:
        raise ValidationError('赔付批次余额与累计使用超过实际扣收')
    return award


def promotion_sources(rows, wallet_id):
    return {row.pk for row in rows if row.kind == 'GIFT' or
            (row.kind == 'COMPENSATION' and not verified_award(row.lot, wallet_id))}


def checkout_cash(wallet, amount):
    """Match the FIFO compensation selection before allocating the payment."""
    if not amount or not wallet:
        return 0
    from engagement.models import PointFundingLot

    covered = 0
    for lot in PointFundingLot.objects.filter(account_id=wallet.account_id, kind='COMPENSATION',
                                               remaining__gt=0).order_by('pk'):
        used = min(amount, convert_coin_units(lot.remaining, lot.coin_units_per_coin, wallet.coin_units_per_coin))
        if verified_award(lot, wallet.pk):
            covered += used
        amount -= used
        if not amount:
            break
    return covered


def collected(order, retained, *, payment=None, units=LEGACY_COIN_UNITS):
    """Refunds restore earlier lots first. Replay the retained tail at the requested boundary."""
    if not retained or order is None:
        return 0
    allocations = order.funding_allocations if payment is None else payment.allocations
    wallet_id = payment.buyer_transaction.wallet_id if payment else None
    raw_units = payment.coin_units_per_coin if payment else (order.funding_terms or {}).get(
        'coin_units_per_coin', LEGACY_COIN_UNITS)
    remaining = convert_coin_units(retained, units, raw_units)
    covered = 0
    for row in allocations.filter(kind='COMPENSATION').select_related('lot').order_by('-pk'):
        if row.lot.account_id != order.customer_account_id or row.lot.kind != row.kind:
            raise ValidationError('赔付批次归属不符')
        if wallet_id is None:
            wallets = list(order.transactions.filter(tx_type='PAY', status='SUCCESS', reversal_of__isnull=True,
                wallet__account_id=order.customer_account_id,
            ).order_by().values_list('wallet_id', flat=True).distinct()[:2])
            if len(wallets) != 1:
                raise ValidationError('赔付使用与原付款钱包不一致')
            wallet_id = wallets[0]
        award = verified_award(row.lot, wallet_id)
        used = min(remaining, row.amount)
        if award:
            if convert_coin_units(row.amount, raw_units, 100) > award.amount_hundredths:
                raise ValidationError('赔付使用超过实际扣收')
            covered += used
        remaining -= used
        if not remaining:
            try:
                return convert_coin_units(covered, raw_units, units)
            except ValueError as exc:
                raise ValidationError('赔付实扣合计超出结算账本精度') from exc
    raise ValidationError('赔付使用缺少原付款分配')


def returned_addon_collection(payment, source_plan):
    """Only allocations actually restored by this refund reduce its cash backing."""
    returned = {item['allocation_id']: item['amount_raw'] for item in source_plan if item['kind'] == 'COMPENSATION'}
    if not returned:
        return 0
    rows = list(payment.allocations.filter(kind='COMPENSATION', pk__in=returned).select_related('lot'))
    if len(rows) != len(returned) or any(not 0 < returned[row.pk] <= row.amount for row in rows):
        raise ValidationError('加购赔付返还与原分配不符')
    return sum(returned[row.pk] for row in rows if verified_award(row.lot, payment.buyer_transaction.wallet_id))


def after_main_return(order, prior, returned, through):
    """A new main refund cannot consume an add-on's compensation."""
    if not returned:
        return prior
    refunds = order.points_redemption.refunds.all()
    if through:
        refunds = refunds.filter(pk__lt=through.pk)
    remaining = (sum(order.funding_allocations.filter(kind='COMPENSATION').values_list('amount', flat=True))
                 - sum(refunds.values_list('compensation_units', flat=True)))
    if not 0 <= returned <= remaining:
        raise ValidationError('主单赔付返还超过原分配')
    return prior - collected(order, remaining) + collected(order, remaining - returned)
