"""Exact source restoration for first-release default wallet payments."""
from collections import defaultdict

from django.db.models import Q
from rest_framework.exceptions import ValidationError
from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.models import Transaction

from .funding_plan import FundingPlanError, RefundablePart, refund_deltas
from .funding_wallet import restore_source_locked
from .models import DefaultPaymentPointsSnapshot, DefaultPaymentSource, OrderPointAllocation, PointFundingLot


def verify_default_principal_posting(order, wallet):
    """Check the original posting in its saved unit before crediting an upgraded wallet."""
    snapshot = DefaultPaymentPointsSnapshot.objects.filter(order=order).first()
    if not snapshot or snapshot.coin_units_per_coin > wallet.coin_units_per_coin:
        raise ValidationError('原付款资金单位待核对')
    units = snapshot.coin_units_per_coin
    payments = list(Transaction.objects.filter(order=order, tx_type=Transaction.TxType.PAY,
        status=Transaction.Status.SUCCESS, reversal_of__isnull=True).order_by('pk')[:2])
    if len(payments) != 1:
        raise ValidationError('订单原付款流水待核对')
    payment = payments[0]
    if (payment.wallet_id != wallet.pk or wallet.account_id != order.customer_account_id
            or payment.coin_units_per_coin != units
            or payment.amount != -convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
            or payment.balance_after != payment.balance_before + payment.amount or payment.reversals.exists()):
        raise ValidationError('订单原付款流水待核对')
    return snapshot


def verified_sources(order, snapshot, *, lock=True):
    """Verify all original sources. Refunds also lock the rows they update."""
    allocations = OrderPointAllocation.objects.filter(order=order).select_related('lot').order_by('pk')
    sources = DefaultPaymentSource.objects.filter(snapshot=snapshot).order_by('allocation_id', 'pk')
    if lock:
        allocations = allocations.select_for_update()
        sources = sources.select_for_update()
    allocations, sources = list(allocations), list(sources)
    by_allocation = defaultdict(list)
    for source in sources:
        by_allocation[source.allocation_id].append(source)
    units = snapshot.coin_units_per_coin
    order_units = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
    if (snapshot.order_id != order.pk or not allocations or len(by_allocation) != len(allocations)
            or sum(row.amount for row in allocations) != order_units):
        raise ValidationError('订单付款来源不完整，请先核对')
    for allocation in allocations:
        rows = by_allocation.get(allocation.pk, [])
        lot = allocation.lot
        if (not rows or lot.account_id != order.customer_account_id or sum(row.amount for row in rows) != allocation.amount
                or sum(row.refunded_amount for row in rows) != allocation.refunded_amount
                or allocation.released != (allocation.refunded_amount == allocation.amount)):
            raise ValidationError('订单付款来源或退款记录不一致，请先核对')
        # 同一充值批次可能拆成本金、赠送两行。复用已核对的分配与批次，避免后写覆盖前写。
        for row in rows:
            row.allocation = allocation
        kinds = {row.kind: row.amount for row in rows}
        if lot.kind == PointFundingLot.Kind.RECHARGE:
            gift = allocation.source_gift_amount
            if (lot.gift_remaining is None or gift is None or kinds.get('GIFT', 0) != gift
                    or kinds.get('PREPAID', 0) != allocation.amount - gift or kinds.get('COMPENSATION', 0)):
                raise ValidationError('充值支付来源快照不一致，请先核对')
        elif kinds != {lot.kind: allocation.amount}:
            raise ValidationError('支付来源类型不一致，请先核对')
    principal = sum(row.amount for row in sources if row.kind == 'PREPAID')
    expected_points = principal * snapshot.points_rate * snapshot.birthday_multiplier // (10 * units)
    if (snapshot.points_rate > 1000 or snapshot.birthday_multiplier > 10
            or sum(row.points_amount for row in allocations) != expected_points):
        raise ValidationError('付款积分倍率快照不一致，请先核对')
    return sources


def refund_default_sources(order, amount, *, wallet_units=LEGACY_COIN_UNITS):
    """Restore exact original sources in principal, gift, compensation order."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('退款来源恢复必须在门店事务内执行')
    snapshot = DefaultPaymentPointsSnapshot.objects.select_for_update().filter(order=order).first()
    if snapshot is None:
        raise ValidationError('订单缺少付款来源快照，请先核对')
    units = snapshot.coin_units_per_coin
    if units > wallet_units:
        raise ValidationError('原资金来源单位高于当前钱包，请先核对')
    sources = verified_sources(order, snapshot)
    additional = convert_coin_units(amount, LEGACY_COIN_UNITS, units)
    target = sum(row.refunded_amount for row in sources) + additional
    from django.db.models import Sum
    from orders.models import OrderRefund
    posted_total = OrderRefund.objects.filter(order_id=order.pk).aggregate(total=Sum('amount'))['total'] or 0
    if (amount <= 0 or target > convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
            or target != convert_coin_units(posted_total, LEGACY_COIN_UNITS, units)):
        raise ValidationError('退款来源金额异常，请先核对')
    parts = [RefundablePart(row.pk, row.kind, row.amount, row.refunded_amount) for row in sources]
    try:
        changes = refund_deltas(parts, additional)
    except FundingPlanError as exc:
        raise ValidationError('退款来源顺序不一致，请先核对') from exc
    changed_allocations = {}
    by_id = {row.pk: row for row in sources}
    for source_id, delta in changes.items():
        if not delta:
            continue
        row = by_id[source_id]
        restore_source_locked(row, row.allocation.lot, delta, units, wallet_units)
        row.allocation.refunded_amount += delta
        changed_allocations[row.allocation_id] = row.allocation
    for allocation in changed_allocations.values():
        allocation.released = allocation.refunded_amount == allocation.amount
        allocation.save(update_fields=['refunded_amount', 'released'])


def has_precise_payment(order, funds=None):
    # 只判断原付款单位，失败或已冲正的流水也不能绕过百分位凭证核验。
    if funds is None:
        return order.transactions.filter(tx_type=Transaction.TxType.PAY, coin_units_per_coin=COIN_HUNDREDTHS).exists()
    if funds.order is not order:
        raise ValidationError('原付款凭证与本单不符')
    return COIN_HUNDREDTHS in funds.payment_units


def requires_staff_prestart_proof(refund, order=None, *, include_legacy=False, funds=None):
    """Identify the ordinary staff return even if one of its unit markers is missing."""
    order = order or refund.order
    if (order.funding_terms is not None or order.is_gift_snapshot or hasattr(order, 'points_redemption')
            or hasattr(order, 'platform_subsidy') or hasattr(order, 'direct_payment')):
        return False
    if include_legacy and ((order.status == order.Status.CANCELLED and not order.in_service_at and not order.settled_at)
            or order.status_logs.filter(Q(action='REFUND', from_status__in=['PENDING', 'GRABBED'])
                | Q(action='CANCEL', from_status='PENDING'), to_status=order.Status.CANCELLED).exists()):
        return True
    if (order.status != order.Status.CANCELLED
            or not refund.amount or not refund.operator_account_id
            or refund.operator_account.account_type != 'STAFF'):
        return False
    effects = refund.benefit_effects
    return bool((isinstance(effects, dict) and effects.get('wallet_coin_units_per_coin') == COIN_HUNDREDTHS)
        or (refund.customer_transaction_id and refund.customer_transaction.coin_units_per_coin == COIN_HUNDREDTHS)
        or has_precise_payment(order, funds))


def verify_staff_prestart_refund(refund, order=None, *, include_legacy=False):
    """Verify the completed return against the original payment and all restored principal."""
    order = order or refund.order
    tx = refund.customer_transaction
    accepted_units = (LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if include_legacy else (COIN_HUNDREDTHS,)
    if (not requires_staff_prestart_proof(refund, order, include_legacy=include_legacy) or refund.order_id != order.pk
            or order.status != order.Status.CANCELLED or order.payment_status != order.PaymentStatus.REFUNDED or not order.refunded_at
            or not refund.operator_account_id or refund.operator_account.account_type != 'STAFF'
            or order.in_service_at or order.settled_at or order.consumption_confirmed_at
            or order.status_logs.filter(action='START', to_status=order.Status.IN_SERVICE).exists()
            or order.work_stints.filter(started_at__isnull=False).exists()
            or order.addon_intents.filter(payment__isnull=False).exists()
            or not order.customer_account_id
            or refund.amount != order.amount or refund.recovered_amount or refund.negotiated_allocation
            or refund.recovery_lines.exists()
            or not tx or tx.order_id != order.pk or tx.tx_type != Transaction.TxType.REFUND
            or tx.status != Transaction.Status.SUCCESS or tx.coin_units_per_coin not in accepted_units
            or tx.amount != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, tx.coin_units_per_coin)
            or (tx.wallet.account_id, tx.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or (tx.operator_id, tx.operator_account_id) != (refund.operator_id, refund.operator_account_id)
            or tx.balance_after != tx.balance_before + tx.amount or tx.reversal_of_id or tx.reversals.exists()
            or not refund.created_at <= tx.created_at <= order.refunded_at):
        raise ValidationError('开工前主单退款及原钱包流水待核对')
    if list(order.refund_records.values_list('pk', flat=True)) != [refund.pk]:
        raise ValidationError('开工前退款须核对唯一返款记录')
    actions = list(order.status_logs.filter(
        Q(action='REFUND', from_status__in=['PENDING', 'GRABBED']) | Q(action='CANCEL', from_status='PENDING'),
        to_status=order.Status.CANCELLED, operator_id=refund.operator_id,
        operator_account_id=refund.operator_account_id).values_list('created_at', flat=True)[:2])
    if len(actions) != 1 or actions[0] < order.refunded_at:
        raise ValidationError('开工前退款缺少原取消审计')
    return verify_full_restoration(order, refund, principal_only=tx.coin_units_per_coin == COIN_HUNDREDTHS)


def verify_full_restoration(order, refund, *, principal_only):
    """Reconcile the original payment and its fully restored sources."""
    tx = refund.customer_transaction
    snapshot = verify_default_principal_posting(order, tx.wallet)
    payment = order.transactions.get(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS,
                                     reversal_of__isnull=True)
    if (payment.coin_units_per_coin > tx.coin_units_per_coin
            or payment.created_at > refund.created_at or payment.pk >= tx.pk
            or set(order.transactions.filter(status=Transaction.Status.SUCCESS).values_list('pk', flat=True))
                != {payment.pk, tx.pk}):
        raise ValidationError('开工前退款发现未核对付款、返款或收益')
    sources = verified_sources(order, snapshot, lock=False)
    if not sources or any(row.refunded_amount != row.amount or (principal_only and row.kind != 'PREPAID') for row in sources):
        raise ValidationError('开工前退款的原本金批次待核对')
    return tx
