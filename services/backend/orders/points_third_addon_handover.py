"""Funding capture for a confirmed add-on handover after the third refund.

The authorized voluntary and transfer handover paths capture and post under
the existing order, funding and receipt locks in one transaction. Receipt
replay and final settlement consume the same recorded event.
"""
from rest_framework.exceptions import ValidationError
from stores.db import transaction

from . import addon_handover_evidence as handover_facts


def _shares(rows):
    return [[row.get('share_id'), row['segment_id'], row['provider_id'], row['basis'],
             row['income'], row['commission_snapshot'], row['is_current']] for row in rows]


def capture_locked(order, payment):
    from .points_third_addon_responsibilities import current
    from .points_business_access import _bind, permits
    from .points_round_funding import capture_change_locked

    if (not transaction.get_connection().in_atomic_block or payment.intent.order_id != order.pk
            or order.status != order.Status.IN_SERVICE or not permits(order, phase='handover', kind='transfer_addon')):
        raise ValidationError('第三轮后加购接替资金范围尚未接通')
    with _bind(phase='refund', kind='transfer_addon', order_id=order.pk,
               account_id=order.customer_account_id, service_id=order.service_id):
        funding = capture_change_locked(order)
        prior, shares = current(payment, lock=True, with_share_id=True)
    return {'payment_id': payment.pk, 'prior_handover_id': prior.pk if prior else None,
            'before_shares': _shares(shares), 'funding': funding}


def record_locked(order, handover, capture):
    from .points_round_funding import check_change_locked
    from .points_round_refund_release import record_addon_change_locked
    from .points_business_access import _bind, permits
    if (capture['payment_id'] != handover.payment_id or handover.payment.intent.order_id != order.pk
            or handover.status != 'ACCEPTED' or not handover.accepted_at
            or handover.previous_id != capture['prior_handover_id']
            or not permits(order, phase='handover', kind='transfer_addon')):
        raise ValidationError('加购接替缺少同一事务的真实资金预核')
    funding = capture['funding']
    versions = check_change_locked(order, funding, handover.accepted_at)
    decisions = list(handover.decisions.order_by('pk'))
    expected = {(handover.payment.intent.buyer_id, 'BOSS'),
                (handover.source_segment.provider_account_id, 'PROVIDER'),
                (handover.target_segment.provider_account_id, 'PROVIDER')}
    if (len(decisions) != 3 or {(d.account_id, d.role) for d in decisions} != expected
            or any(d.accepted is not True or not d.decided_at or d.decided_at < handover.created_at for d in decisions)
            or max(d.decided_at for d in decisions) != handover.accepted_at):
        raise ValidationError('加购接替缺少真实各方确认')
    after_shares = [[s.pk, s.segment_id, s.segment.provider_account_id, s.basis, s.income,
                     s.commission_snapshot, s.is_current]
                    for s in handover.shares.select_related('segment').order_by('position')]
    before_shares = capture['before_shares']
    from .addon_handover import _target_commission
    current = [s for s in before_shares if s[6]]
    if (len(current) != 1 or current[0][1] != handover.source_segment_id
            or current[0][3] != handover.source_basis_before or handover.retained_basis < 0
            or handover.transferred_basis <= 0
            or handover.retained_basis + handover.transferred_basis != current[0][3]):
        raise ValidationError('加购接替原责任已变化')
    source = current[0]
    expected_shares = [s[1:] for s in before_shares if not s[6]]
    if handover.retained_basis:
        retained_income = handover_facts.retained_income(source[3], source[4], source[5], handover.retained_basis)
        expected_shares.append([source[1], source[2], handover.retained_basis, retained_income, source[5], False])
    target_snapshot = _target_commission(handover.target_segment, pending_handover=handover)
    expected_shares.append([handover.target_segment_id, handover.target_segment.provider_account_id,
        handover.transferred_basis, handover_facts.income(handover.transferred_basis, target_snapshot), target_snapshot, True])
    if ([s[1:] for s in after_shares] != expected_shares
            or sum(s[3] for s in before_shares) != sum(s[3] for s in after_shares)):
        raise ValidationError('加购接替份额不守恒')
    snapshot = {'kind': 'POINTS_THIRD_ADDON_HANDOVER_V1',
        'handover_id': handover.pk, 'payment_id': handover.payment_id, 'accepted_at': handover.accepted_at.isoformat(),
        'decisions': [[d.pk, d.account_id, d.role, d.accepted, d.decided_at.isoformat()] for d in decisions],
        'before_shares': before_shares, 'after_shares': after_shares}
    with _bind(phase='refund', kind='transfer_addon', order_id=order.pk,
               account_id=order.customer_account_id, service_id=order.service_id):
        return record_addon_change_locked(order, funding, versions, snapshot, handover=handover,
            provider_delta=sum(s[4] for s in after_shares) - sum(s[4] for s in before_shares))
