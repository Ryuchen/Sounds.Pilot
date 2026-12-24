"""Transaction-scoped funding version for a real post-third add-on refund."""
from contextlib import contextmanager
from contextvars import ContextVar
from rest_framework.exceptions import ValidationError
from stores.db import transaction

_scope = ContextVar('points_third_addon_refund_preflight', default=None)


def active(order, payment):
    value = _scope.get()
    return bool(transaction.get_connection().in_atomic_block and value
                and value[0] == payment.pk and value[1].order_id == order.pk
                and value[1].alias == transaction.get_connection().alias)


@contextmanager
def preflight_locked(order, payment):
    from .points_round_funding import capture_change_locked
    if payment.intent.order_id != order.pk:
        raise ValidationError('第三轮后加购退款资金范围尚未接通')
    token = _scope.set((payment.pk, capture_change_locked(order)))
    try:
        yield
    finally:
        _scope.reset(token)


def record_locked(order, refund):
    from .addon_refund_cross_plan import verify_posted
    from .points_round_funding import check_change_locked
    from .points_round_refund_release import record_addon_change_locked
    if not active(order, refund.payment) or refund.order_id != order.pk:
        raise ValidationError('第三轮后退款缺少同一订单付款的锁内预核')
    capture = _scope.get()[1]
    versions = check_change_locked(order, capture, refund.created_at)
    verify_posted(refund)
    proposal = refund.proposal
    sources = proposal.source_plan
    returned, participants, _, _ = refund_facts(refund, sources, refund.payment.allocations.all(), ValidationError)
    snapshot = {'kind': 'POINTS_THIRD_ADDON_REFUND_V1',
        'refund_id': refund.pk, 'payment_id': refund.payment_id, 'buyer_transaction_id': refund.buyer_transaction_id,
        'proposal_id': proposal.pk, 'source_plan': sources, 'participants': participants,
        'rounding_surplus': refund.rounding_surplus, 'rounding_transaction_id': refund.rounding_transaction_id}
    from .compensation import returned_addon_collection
    return record_addon_change_locked(order, capture, versions, snapshot, refund=refund,
        collected_delta=-returned_addon_collection(refund.payment, sources),
        coin_delta=-refund.amount, principal_delta=-returned['PREPAID'], gift_delta=-returned['GIFT'],
        compensation_delta=-returned['COMPENSATION'], external_delta=refund.wallet_deduction + refund.deposit_deduction,
        rounding_delta=refund.rounding_surplus, provider_delta=-refund.addon_pending_deduction - refund.main_pending_deduction)


def refund_facts(refund, source_plan, sources, error):
    """写入和结算均从原件生成同一份明细，结算另与签认快照逐字段比对。"""
    by_id = {row.pk: row for row in sources}
    if not isinstance(source_plan, list) or any(
            not isinstance(entry, dict) or set(entry) != {'allocation_id', 'kind', 'amount_raw'}
            or entry['kind'] not in ('PREPAID', 'GIFT', 'COMPENSATION')
            or type(entry['allocation_id']) is not int or entry['allocation_id'] <= 0
            or entry['allocation_id'] not in by_id or by_id[entry['allocation_id']].kind != entry['kind']
            or type(entry['amount_raw']) is not int or entry['amount_raw'] <= 0 for entry in source_plan):
        raise error('加购退款原付款来源异常')
    if ([e['allocation_id'] for e in source_plan] != sorted(set(e['allocation_id'] for e in source_plan))
            or sum(e['amount_raw'] for e in source_plan) != refund.amount):
        raise error('加购退款原付款来源不守恒')
    amounts = {kind: sum(e['amount_raw'] for e in source_plan if e['kind'] == kind)
               for kind in ('PREPAID', 'GIFT', 'COMPENSATION')}
    participants = []
    people = list(refund.proposal.participants.order_by('account_id'))
    deductions = {}
    for part in refund.earning_deductions.order_by('pk'):
        deductions.setdefault(part.participant_id, []).append(part)
    if deductions.keys() - {person.pk for person in people}:
        raise error('加购退款扣减不属于本次责任人')
    for person in people:
        participants.append({'id': person.pk, 'account_id': person.account_id, 'basis': person.basis,
            'burden': person.burden, 'share_plan': person.share_plan,
            'addon_pending': person.addon_pending_deduction, 'main_pending': person.main_pending_deduction,
            'wallet': person.wallet_deduction, 'deposit': person.deposit_deduction,
            'provider_transaction_id': person.provider_transaction_id,
            'earning_deductions': [[part.pk, part.payment_id, part.segment_id, part.amount]
                                   for part in deductions.get(person.pk, ())],
            'main_deductions': [list(x) for x in person.main_segment_deductions.order_by('pk').values_list('pk','segment_id','amount')],
            'share_allocations': [list(x) for x in refund.share_allocations.filter(participant=person).order_by('pk').values_list('pk','payment_id','share_id','refund_basis','earning_deduction')],
            'deposit_deficit_ids': list(refund.deposit_deficits.filter(account_id=person.account_id).order_by('pk').values_list('pk',flat=True))})
    return amounts, participants, people, deductions
