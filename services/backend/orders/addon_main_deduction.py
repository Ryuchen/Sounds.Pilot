"""Verified add-on refund deductions from each person's unpaid main income."""
from collections import defaultdict

from rest_framework.exceptions import ValidationError

from .models import OrderAddonRefund, OrderAddonRefundParticipant


def deductions_at(order, *, before=None):
    from .verification_cache import verification_scope
    key = (deductions_at, order.pk, before)
    with verification_scope() as run:
        if run is not None and run.active() and order._state.db == run.alias and key in run.cache:
            return dict(run.cache[key])
        result = _deductions_at(order, before=before)
        if run is not None and run.active() and order._state.db == run.alias:
            run.cache[key] = dict(result)
        return result


def _deductions_at(order, *, before=None):
    refunds = OrderAddonRefund.objects.filter(order=order, main_pending_deduction__gt=0).select_related('payment__intent__order', 'payment__buyer_transaction__wallet')
    if before is not None:
        if refunds.filter(created_at=before).exists():
            raise ValidationError('加购退款与主单退款时序无法区分')
        refunds = refunds.filter(created_at__lt=before)
    refunds = list(refunds.order_by('pk'))
    from .addon_payment import verify_receipt
    for payment in {row.payment_id: row.payment for row in refunds}.values():
        verify_receipt(payment)
    participants = defaultdict(list)
    for person in OrderAddonRefundParticipant.objects.filter(
            proposal_id__in=[row.proposal_id for row in refunds], main_pending_deduction__gt=0):
        participants[person.proposal_id].append(person)
    amounts = defaultdict(int)
    for refund in refunds:
        people = participants[refund.proposal_id]
        if sum(person.main_pending_deduction for person in people) != refund.main_pending_deduction:
            raise ValidationError('加购退款的主单收益扣减凭证不一致')
        for person in people:
            amounts[person.account_id] += person.main_pending_deduction
    return dict(amounts)
