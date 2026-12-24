"""Prove and terminate unpaid safety-box shares before any service starts."""
from stores.db import transaction
from .models import Order, OrderPlatformSubsidy, OrderPlatformSubsidyShare
from .refunds import RefundError


def capture_locked(order):
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('安全箱服务前取消须在订单事务内执行')
    from .financial_lock import lock_order_money
    lock_order_money()
    from coupons.benefits import used_safety_box
    from wallet.models import Transaction
    from .models import OrderOriginalAttribution, OrderSegmentFinancialCoverage
    subsidy = OrderPlatformSubsidy.objects.select_for_update().filter(order=order).first()
    if (order.status != Order.Status.GRABBED or order.payment_status != Order.PaymentStatus.PAID
            or order.amount != 0 or order.in_service_at or order.settled_at or not subsidy
            or not order.customer_account_id or not order.provider_account_id
            or order.refund_records.exists() or order.aftersales.filter(status='OPEN').exists()):
        raise RefundError('安全箱取消的订单或售后状态待核对')
    owned = used_safety_box(order, subsidy.coupon_id_snapshot, lock=True)
    payments = list(Transaction.objects.select_for_update().select_related('wallet').filter(order=order,
        tx_type='PAY', status='SUCCESS').order_by('pk')[:2])
    attribution = OrderOriginalAttribution.objects.select_for_update().filter(order=order).first()
    coverage = OrderSegmentFinancialCoverage.objects.select_for_update().filter(attribution=attribution).first() if attribution else None
    shares = list(OrderPlatformSubsidyShare.objects.select_for_update().filter(subsidy=subsidy)
                  .select_related('assignment').order_by('pk'))
    assignments = list(order.providers.select_for_update().order_by('pk'))
    if (not owned or not owned.restore_on_refund or subsidy.basis != order.original_amount or subsidy.basis <= 0
            or len(payments) != 1 or payments[0].wallet.account_id != order.customer_account_id
            or payments[0].amount != 0 or payments[0].balance_before != payments[0].balance_after
            or payments[0].reversal_of_id or payments[0].reversals.exists()
            or not attribution or not coverage or coverage.source != 'PLATFORM_SUBSIDY'
            or {s.assignment_id for s in shares} != {a.pk for a in assignments}
            or any(s.paid_at or s.income_transaction_id or s.expense_transaction_id or s.retained_amount
                   or s.assignment.settled_at for s in shares)
            or attribution.segments.filter(started_at__isnull=False).exists()):
        raise RefundError('安全箱原付款、券或未履约补贴凭证待核对')
    from .subsidy_segment_capture import verify_entry_capture
    from .settlement import SettlementError
    try:
        verify_entry_capture(order, shares)
    except SettlementError as exc:
        raise RefundError('安全箱本人抽成或补贴分段凭证待核对') from exc
    if not shares or sum(s.assignment.released_at is None for s in shares) != 1:
        raise RefundError('安全箱陪玩份额待核对')
    active = next(s for s in shares if s.assignment.released_at is None)
    if (active.assignment.provider_account_id != order.provider_account_id
            or active.assignment.provider_id != order.provider_id):
        raise RefundError('安全箱当前陪玩身份待核对')
    from .subsidy_wallet import requires_native_subsidy, subsidy_amount_hundredths, subsidy_postings
    precise = {}
    if requires_native_subsidy(order, active):
        amount = subsidy_amount_hundredths(order, active)
        if amount is None or subsidy_postings(order).exists():
            raise RefundError('安全箱精确应付或取消流水待核对')
        precise = {'precise_entitlement_id': active.precise_entitlement.pk, 'amount_hundredths': amount}
    return {'subsidy_id': subsidy.pk, 'coupon_id': owned.pk, 'payment_id': payments[0].pk,
            'provider_cycle': active.assignment.provider_business_cycle,
            'shares': [{'id': s.pk, 'amount': s.amount} for s in shares], **precise}


def finish_locked(order, refund, facts):
    from coupons.models import UserCoupon
    if (not refund or refund.order_id != order.pk or refund.amount != 0
            or not UserCoupon.objects.filter(pk=facts['coupon_id'], account_id=order.customer_account_id,
                business_cycle=order.business_cycle, status=UserCoupon.Status.UNUSED,
                order__isnull=True, used_at__isnull=True).exists()):
        raise RefundError('安全箱零额取消或原券返还结果待核对')
    shares = list(OrderPlatformSubsidyShare.objects.select_for_update().filter(subsidy_id=facts['subsidy_id']).order_by('pk'))
    if ([{'id': s.pk, 'amount': s.amount} for s in shares] != facts['shares']
            or any(s.paid_at or s.income_transaction_id or s.expense_transaction_id or s.retained_amount for s in shares)):
        raise RefundError('安全箱未支付补贴份额已变化')
    for share in shares:
        share.amount = 0
        share.save(update_fields=['amount'])
    refund.benefit_effects = {**refund.benefit_effects,
        'safety_box_prestart_cancel': {**facts, 'coupon_returned': True}}
    refund.save(update_fields=['benefit_effects'])


def verify_native_cancellation(refund):
    """Verify the original cancellation even after the returned coupon is reused."""
    from coupons.models import UserCoupon
    from wallet.money import COIN_HUNDREDTHS
    from .models import OrderPreciseSubsidyEntitlement
    from .subsidy_wallet import _computed_precise_amount, subsidy_postings

    order = refund.order
    effects = refund.benefit_effects
    facts = effects.get('safety_box_prestart_cancel') if isinstance(effects, dict) else None
    coupons = effects.get('order_coupon_results') if isinstance(effects, dict) else None
    if (not isinstance(facts, dict) or facts.get('coupon_returned') is not True or refund.amount != 0
            or not isinstance(coupons, list) or not any(isinstance(item, dict) and item.get('outcome') == 'RETURNED'
                                                       for item in coupons)
            or order.status != Order.Status.CANCELLED or order.payment_status != Order.PaymentStatus.REFUNDED
            or subsidy_postings(order).exists()):
        raise RefundError('安全箱原取消凭证待核对', code='REFUND_LEDGER_INCOMPLETE')
    row = OrderPreciseSubsidyEntitlement.objects.filter(share__subsidy__order=order).select_related(
        'share__subsidy', 'share__assignment', 'payment__wallet', 'entry__segment__attribution').first()
    if not row:
        raise RefundError('安全箱原精确应付待核对', code='REFUND_LEDGER_INCOMPLETE')
    share, payment, entry = row.share, row.payment, row.entry
    if (facts.get('precise_entitlement_id') != row.pk or facts.get('subsidy_id') != share.subsidy_id
            or facts.get('coupon_id') != share.subsidy.coupon_id_snapshot
            or facts.get('shares') != [{'id': share.pk, 'amount': entry.income_at_entry}]
            or facts.get('provider_cycle') != share.assignment.provider_business_cycle
            or facts.get('payment_id') != payment.pk or facts.get('amount_hundredths') != row.amount_hundredths
            or row.amount_hundredths != _computed_precise_amount(entry)
            or entry.incoming_basis != share.subsidy.basis or share.subsidy.basis != order.original_amount
            or entry.segment.attribution.order_id != order.pk or entry.segment.started_at
            or entry.segment.provider_account_id != share.assignment.provider_account_id
            or share.amount or share.retained_amount or share.paid_at or share.assignment.settled_at
            or not payment.created_at <= row.created_at <= refund.created_at
            or payment.order_id != order.pk or payment.tx_type != 'PAY' or payment.status != 'SUCCESS'
            or payment.amount or payment.balance_before != payment.balance_after
            or payment.coin_units_per_coin != COIN_HUNDREDTHS
            or payment.wallet.account_id != order.customer_account_id or payment.wallet.user_id != order.customer_id
            or payment.reversal_of_id or payment.reversals.exists()
            or order.transactions.filter(tx_type='PAY').count() != 1
            or not UserCoupon.objects.filter(pk=share.subsidy.coupon_id_snapshot,
                account_id=order.customer_account_id, business_cycle=order.business_cycle).exists()):
        raise RefundError('安全箱原取消凭证待核对', code='REFUND_LEDGER_INCOMPLETE')
