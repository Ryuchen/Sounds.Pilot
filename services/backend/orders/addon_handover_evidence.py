"""加购接替只改变当前履约段。创建方案与历史核验共用同一份拆分规则。"""
from typing import NamedTuple

from rest_framework.exceptions import ValidationError


class Share(NamedTuple):
    segment_id: int
    basis: int
    income: int
    commission_snapshot: dict
    is_current: bool


def income(basis, snapshot):
    if snapshot.get('type') == 'PERCENT':
        rate = snapshot.get('rate')
        if type(rate) is not int or not 0 <= rate <= 100:
            raise ValidationError('陪玩抽成快照无效')
        fee = basis * rate // 100
    elif snapshot.get('type') == 'FIXED':
        fixed, original = snapshot.get('fixed_rule_total'), snapshot.get('order_deal_amount')
        if type(fixed) is not int or fixed < 0 or type(original) is not int or original <= 0:
            raise ValidationError('陪玩固定抽成快照无效')
        fee = min(basis, basis * fixed // original)
    else:
        raise ValidationError('陪玩抽成快照无效')
    return basis - fee


def retained_income(basis, available, terms, retained):
    # 已发生收益扣减时，仅按剩余收益分摊，不能重新套抽成恢复被扣的部分。
    if available == income(basis, terms):
        return income(retained, terms)
    return available * retained // basis


def initial_share(payment, basis, available):
    intent = payment.intent
    return {'segment_id': intent.segment_id, 'provider_id': intent.provider_id, 'basis': basis,
            'income': available, 'commission_snapshot': intent.commission_snapshot, 'is_current': True}


def split(handover, source, target_terms, previous=()):
    rows = [Share(row['segment_id'], row['basis'], row['income'], row['commission_snapshot'], False)
            for row in previous if not row['is_current']]
    retained = handover.retained_basis
    if retained:
        terms = source['commission_snapshot']
        amount = retained_income(source['basis'], source['income'], terms, retained)
        rows.append(Share(handover.source_segment_id, retained, amount, terms, False))
    transfer = handover.transferred_basis
    rows.append(Share(handover.target_segment_id, transfer, income(transfer, target_terms), target_terms, True))
    return rows


def matches(rows, expected):
    return len(rows) == len(expected) and all(
        row.position == i and (row.segment_id, row.basis, row.income, row.commission_snapshot, row.is_current) == expected[i]
        for i, row in enumerate(rows))


def approvals(payment, handover):
    decisions = list(handover.decisions.order_by('account_id').values_list('account_id', 'role', 'accepted', 'decided_at'))
    expected = {(payment.intent.buyer_id, 'BOSS', True),
                (handover.source_segment.provider_account_id, 'PROVIDER', True),
                (handover.target_segment.provider_account_id, 'PROVIDER', True)}
    if (len(expected) != 3 or len(decisions) != 3
            or {(a, role, answer) for a, role, answer, _ in decisions} != expected
            or any(not at or at < handover.created_at for _, _, _, at in decisions)
            or max(at for _, _, _, at in decisions) != handover.accepted_at):
        return []
    return decisions


def audit_body(payment, handover):
    return {'order_id': payment.intent.order_id, 'payment_id': payment.pk,
            'source_provider': handover.source_segment.provider_account_id,
            'target_provider': handover.target_segment.provider_account_id,
            'retained_basis': handover.retained_basis, 'completed_work': handover.completed_work,
            'remaining_work': handover.remaining_work}


def creation_audit_body(handover):
    from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
    body = audit_body(handover.payment, handover)
    if handover.request_coin_units_per_coin == COIN_HUNDREDTHS:
        body.update(coin_units_per_coin=COIN_HUNDREDTHS,
                    retained_basis_raw=convert_coin_units(handover.retained_basis, LEGACY_COIN_UNITS, COIN_HUNDREDTHS))
    return body


def audits(payment, handover):
    from console.models import AdminAuditLog
    return list(AdminAuditLog.objects.filter(resource='addon-handover', object_id=str(handover.pk),
        path=f'/api/admin/orders/{payment.intent.order_id}/addons/payments/{payment.pk}/handovers/',
        method='POST', status_code=200)[:2])


def matches_audit(payment, handover):
    rows = audits(payment, handover)
    return (len(rows) == 1 and rows[0].operator_account_id == handover.created_by_id
            and rows[0].request_body == audit_body(payment, handover))
