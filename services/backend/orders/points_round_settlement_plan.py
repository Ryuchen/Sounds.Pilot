"""Final plan for verified later points-refund rounds and paid add-ons."""
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, replace

from stores.db import transaction
from .models import PointsRefundRoundEvidence
from .points_negotiation_preview import RefundedFunding
from .settlement import SettlementError


@dataclass(frozen=True)
class _FundingFacts:
    version: PointsRefundRoundEvidence
    funding: RefundedFunding
    balances: list
    items: list
    events: list
    transfer_events: list
    addon_history: list | None
    balance_error: str


def prepare_locked(order_id, *, now=None, allow_finalized=False, funding_only=False, third_only=False):
    from .models import Order, OrderAddonPayment
    from .points_transfer_refund_access import permits, verification_scope
    from .points_round_funding import current_locked
    from .financial_lock import lock_order_money
    from .points_addon_receipt_usage import locked_history
    from .points_round_receipt_usage import verify_locked
    if not transaction.get_connection().in_atomic_block:
        raise SettlementError('多轮退款须在本店订单事务内核对')
    from .points_receipt_usage import locked_order, refund_ids
    order = locked_order(order_id)
    if (not order or not any(permits(order, phase=phase) for phase in ('refund', 'settlement'))
            or order.status not in (Order.Status.IN_SERVICE, Order.Status.COMPLETED)
            or (not funding_only and (order.status != Order.Status.COMPLETED or not order.completed_at))
            or (order.settled_at and not allow_finalized)):
        raise SettlementError('多轮退款结算范围尚未接通')
    if len(refund_ids(order)) != 3:
        if third_only:
            raise SettlementError('第三轮退款结算范围尚未接通')
        with verification_scope(order):
            state = current_locked(order)
            latest, funding = state['round'], state['funding']
            if not latest.previous_id:
                raise SettlementError('多轮退款缺少上一轮结案版本')
            verify_locked(latest)
            if funding_only:
                return state['allocations'], funding
            if funding.remaining_units or funding.allocated_units != funding.required_units:
                raise SettlementError('多轮退款整单补资尚未足额')
            transfer = state['transfer'] or latest.transfer_revision
            facts = deepcopy(transfer.snapshot['facts'])
            from .models import OrderParticipationSegment
            pending = [item for item in facts['segments'] if not item.get('started_at')]
            started = OrderParticipationSegment.objects.filter(attribution__order=order, started_at__isnull=False).in_bulk(
                [item['id'] for item in pending])
            for item in pending:
                segment = started.get(item['id'])
                if segment:
                    item['started_at'], item['start_source'] = segment.started_at.isoformat(), segment.start_source
            postings = state['postings']
            events, addon_history, deductions = None, None, []
            if OrderAddonPayment.objects.filter(intent__order=order).exists():
                from .negotiation_models import PointsNegotiationAddonDeduction
                third = state['third']
                events = _third_addon_events_locked(order, third)
                addon_history = _addon_history_locked(order, third, events)
                deductions = list(PointsNegotiationAddonDeduction.objects.filter(
                    share__posting__in=postings).values_list('payment_id', 'amount'))
            items = [{'id': pk, 'receipt_id': state['receipt_ids'][pk], 'amount': amount - released}
                     for pk, amount, released in state['allocations']]
            return _manifest(order, facts, transfer, postings, funding, items, addon_history, deductions, events, now,
                error='多轮退款逐人收益与真实资金不守恒', round_posting_ids=[row.pk for row in postings],
                round_version_id=latest.pk, round_version_hash=latest.evidence_hash)

    try:
        # 预核资和结算共用同一次锁内取证，结算仍单独裁决足额、完单和履约资格。
        scope = locked_history(order.pk)
        proofs = scope.proofs if scope else None
        key = (_funding_locked, scope.receipts) if scope else None
        data = proofs.get(key) if proofs is not None else None
        if data is None:
            lock_order_money()
            data = _funding_locked(order)
            if proofs is not None and all(item['receipt_id'] in scope.receipts for item in data.items):
                proofs[key] = deepcopy(data)
        else:
            data = deepcopy(data)
        if funding_only:
            return data.balances, data.funding
        if data.balance_error:
            raise SettlementError(data.balance_error)
        if data.funding.remaining_units:
            raise SettlementError('第三轮退款后整单补资尚未足额')
        version, funding, items = data.version, data.funding, data.items
        posting, transfer = version.posting, version.transfer_revision
        events, transfer_events, addon_history = data.events, data.transfer_events, data.addon_history
        if transfer_events:
            from .points_third_addon_responsibilities import current as current_responsibilities
            for event in transfer_events:
                for payment_id, source_id, _ in event.snapshot.get('pending_handover', []):
                    payment = OrderAddonPayment.objects.filter(pk=payment_id, intent__order=order).first()
                    if not payment:
                        raise SettlementError('转单待接替加购付款缺失')
                    _, parts = current_responsibilities(payment, lock=True)
                    if any(part['is_current'] and part['segment_id'] == source_id and part['basis'] > 0 for part in parts):
                        raise SettlementError('转出加购尚待确认接替')
        latest_transfer = transfer_events[-1] if transfer_events else None
        facts = deepcopy(latest_transfer.snapshot['facts'] if latest_transfer else transfer.snapshot['facts'])
        targets = [transfer.transfer.next_segment] + [event.transfer.next_segment for event in transfer_events]
        for segment in targets:
            selected = [item for item in facts['segments'] if item.get('id') == segment.pk]
            if len(selected) != 1 or not segment.started_at:
                raise SettlementError('第三轮退款后的新履约段凭证缺失')
            selected[0]['started_at'] = segment.started_at.isoformat()
            selected[0]['start_source'] = segment.start_source
        deductions = []
        if addon_history is not None:
            shares = list(posting.shares.all()[:2])
            if len(shares) != 1:
                raise SettlementError('第三轮退款承担凭证缺失或重复')
            deductions = list(shares[0].addon_deductions.values_list('payment_id', 'amount'))
        postings = [transfer.first_posting, transfer.second_posting, posting]
        items.sort(key=lambda item: item['id'])
        extra = {'third_transfer_versions': [[e.pk, e.evidence_hash] for e in transfer_events]} if transfer_events else {}
        return _manifest(order, facts, latest_transfer or transfer, postings, funding, items, addon_history,
            deductions, events or None, now, error='第三轮退款后的补资与逐人收益不守恒',
            refund_posting_id=transfer.first_posting_id, followup_posting_id=transfer.second_posting_id,
            third_posting_id=version.posting_id, third_version_id=version.pk, **extra)
    except (KeyError, TypeError, ValueError) as exc:
        raise SettlementError('第三轮退款逐段资金版本异常') from exc


def _manifest(order, facts, transfer, postings, funding, items, history, deductions, events, now, *, error, **version):
    from .points_transfer_refund_evidence import _reconstruct_from_verified_facts
    from .points_transfer_refunded_plan import build_from_verified_evidence
    from .segment_settlement import _terms, refunded_points_terms

    original = _reconstruct_from_verified_facts(order.pk, facts,
        refund_id=postings[0].points_refund.refund_id, through_transfer_id=transfer.transfer_id)
    plan, addon_income = build_from_verified_evidence(order, facts, original, postings, funding,
        now=now, addon_history=history, deductions=deductions)
    addons = {}
    if history is not None:
        from .points_transfer_paid_addons import settlement_addons_locked
        addons = settlement_addons_locked(order, plan, history, postings, net_income=addon_income)
        addons['addon_history'] = history
    terms = refunded_points_terms(plan, funding, items, addons, error=error)
    terms.update(version)
    if events is not None:
        terms['third_addon_rounding'] = [[event.refund_id, event.refund.rounding_surplus]
                                         for event in events if event.refund_id and event.refund.rounding_surplus]
    return plan, _terms(order, plan, points_funding=terms)


def verify_prepared_manifest_locked(order, manifest, terms, *, finalized=False):
    """上游刚从锁内原始凭证重建 terms。这里只核对持久化清单和时序。"""
    from .segment_settlement import _hash
    if (not transaction.get_connection().in_atomic_block or manifest.order_id != order.pk
            or manifest.plan != terms or manifest.plan_hash != _hash(terms) or manifest.plan_hash != _hash(manifest.plan)
            or (finalized and (not manifest.finalized_at or order.settled_at != manifest.finalized_at))
            or (not finalized and manifest.finalized_at)):
        raise SettlementError('多轮退款最终清单异常')
    if 'third_posting_id' in terms.get('points_funding', {}):
        from .models import PointsRefundRoundEvidence
        version = PointsRefundRoundEvidence.objects.select_related('posting').get(order=order)
        if not version.posting.termination_processed_at or manifest.created_at < version.posting.termination_processed_at:
            raise SettlementError('第三轮结算清单时序异常')


def _funding_locked(order):
    from .models import OrderAddonPayment, OrderPointsFundingAllocation, OrderPointsFundingRelease
    from .points_refund_round_evidence import _digest
    from .points_third_refund_receipt_usage import facts as receipt_facts
    from .points_receipt_usage import locked_order_receipts
    from .points_addon_receipt_usage import reuse_history_locked

    versions = list(PointsRefundRoundEvidence.objects.select_for_update().filter(order=order)
                    .select_related('posting__proposal__case', 'posting__points_refund__refund',
                                    'transfer_revision__transfer__next_segment', 'transfer_revision__followup_revision',
                                    'transfer_revision__first_posting__points_refund',
                                    'transfer_revision__first_posting__proposal',
                                    'transfer_revision__second_posting__proposal').order_by('pk')[:2])
    if len(versions) != 1:
        raise SettlementError('第三轮退款结算来源版本缺失或重复')
    version = versions[0]
    posting, transfer = version.posting, version.transfer_revision
    rounds = version.snapshot.get('rounds') if isinstance(version.snapshot, dict) else None
    if (version.evidence_hash != _digest(version.snapshot) or not isinstance(rounds, list) or len(rounds) != 3
            or rounds[-1].get('posting_id') != posting.pk or not posting.termination_processed_at
            or not isinstance(posting.points_refund.refund.benefit_effects, dict)
            or posting.points_refund.refund.benefit_effects.get('points_third_refund_termination_version') != 1):
        raise SettlementError('第三轮退款实际结案凭证异常')
    source = rounds[-1].get('release_source')
    if not isinstance(source, list) or len(source) != 2 or source[0] != 'current' or not isinstance(source[1], dict):
        raise SettlementError('第三轮退款资金计划缺失')
    current = source[1]
    rows = list(OrderPointsFundingRelease.objects.filter(posting=posting).select_related('allocation__receipt', 'allocation__redemption')
                .order_by('allocation__receipt_id', 'pk'))
    allocation_ids = {item[0] for item in current.get('allocations', [])}
    from .points_funding_evidence import order_allocations, allocation_events
    all_allocations = order_allocations(order)
    later = [item for item in all_allocations if item.pk not in allocation_ids]
    if any(item.created_at <= posting.created_at for item in later):
        raise SettlementError('第三轮退款历史到账快照不一致')
    receipt_ids = {item.receipt_id for item in all_allocations}
    receipts = locked_order_receipts(order)
    if {row.pk for row in receipts} != receipt_ids:
        raise SettlementError('第三轮退款结算到账来源缺失')
    if any(receipt.usage_version is None for receipt in receipts):
        raise SettlementError('第三轮退款结算到账用途账本缺失')
    with reuse_history_locked(order, receipt_ids, replay_releases=True):
        from .points_funding_evidence import _verified_allocations_for_locked_order
        verified = _verified_allocations_for_locked_order(order)
        if {item.pk for item in verified} != {item.pk for item in all_allocations}:
            raise SettlementError('第三轮后续到账记录已变化')
        for row in rows:
            row.posting = posting
            receipt_facts(row)
        if not rows and all_allocations:
            from types import SimpleNamespace
            witness = OrderPointsFundingAllocation.objects.select_related('receipt').filter(
                pk__in=allocation_ids or [item.pk for item in later]).order_by('pk').first()
            if not witness:
                raise SettlementError('第三轮零释放结算缺少到账见证')
            receipt_facts(SimpleNamespace(posting=posting, allocation=witness, pk=0, amount=0))
        elif not all_allocations:
            from .points_third_refund_no_receipt import verify_locked
            verify_locked(order, posting, transfer, current)
        has_addons = OrderAddonPayment.objects.filter(intent__order=order).exists()
        events = _third_addon_events_locked(order, version)
        from .models import PointsThirdTransferRevision
        transfer_events = list(PointsThirdTransferRevision.objects.select_for_update().filter(order=order)
            .select_related('transfer__next_segment', 'third').order_by('created_at', 'pk'))
        if transfer_events:
            from .points_third_addon_receipt_usage import verify_third_transfer_run_locked
            for transfer_event in transfer_events:
                verify_third_transfer_run_locked(transfer_event)
    mixed = sorted([*events, *transfer_events], key=lambda event: (event.created_at, event.pk))
    funding = RefundedFunding.from_snapshot((mixed[-1].snapshot['after'] if mixed else current['funding']))
    timeline = allocation_events(verified)
    original = {item[0]: item[2] for item in current['allocations']}
    third_releases = dict(current['releases'])
    sources = {('addon', event.run_id) for event in events} | {('third', event.pk) for event in transfer_events}
    balances = []
    original_amounts = {key: amount for key, amount, _ in current['allocations']}
    items = []
    balance_error = ''
    for item in verified:
        releases = timeline[item.pk]
        actual_released = releases[-1].cumulative if releases else 0
        balances.append([item.pk, item.amount, actual_released])
        subsequent = sum(row.amount for row in releases if (row.kind, row.source_id) in sources)
        expected_released = original.get(item.pk, 0) + third_releases.get(item.pk, 0) + subsequent
        if actual_released != expected_released or actual_released > item.amount:
            raise SettlementError('第三轮退款后的到账释放与原版本不一致')
        if original_amounts.get(item.pk, item.amount) != item.amount:
            balance_error = '第三轮退款后的到账余额异常'
        items.append({'id': item.pk, 'receipt_id': item.receipt_id, 'amount': item.amount - actual_released})
    if len(original_amounts) != len(current['allocations']) or not allocation_ids <= {item.pk for item in verified}:
        balance_error = '第三轮退款后的到账来源缺失或重复'
    available = sum(item['amount'] for item in items)
    if available > funding.required_units:
        raise SettlementError('第三轮退款后到账超过整单缺口')
    funding = replace(funding, allocated_units=available, release_units=0,
                      remaining_units=max(funding.required_units - available, 0))
    addon_history = _addon_history_locked(order, version, events) if has_addons else None
    return _FundingFacts(version, funding, balances, items, events, transfer_events, addon_history, balance_error)


def _third_addon_events_locked(order, version):
    from .models import PointsThirdAddonFundingRevision
    from .points_receipt_usage import addon_timeline
    posting = version.posting
    events = list(PointsThirdAddonFundingRevision.objects.select_for_update().filter(order=order)
                  .select_related('run', 'payment__intent', 'payment__buyer_transaction', 'refund', 'handover', 'third')
                  .order_by('created_at', 'pk'))
    actual = {(kind, pk) for at, kind, pk in addon_timeline(order)
              if kind in ('payment', 'refund', 'handover') and at >= posting.created_at}
    expected = {(kind, pk) for item in events for kind, pk in (
        ('payment', item.payment_id), ('refund', item.refund_id), ('handover', item.handover_id)) if pk}
    if actual != expected:
        raise SettlementError('第三轮后付款缺少真实资金事件')
    previous = None
    if events:
        from .points_third_addon_receipt_usage import verify_run_locked
    for event in events:
        event_at = (event.payment.buyer_transaction.created_at if event.payment_id else
                    event.refund.created_at if event.refund_id else event.handover.accepted_at)
        if (event.third_id != version.pk or event.previous_id != (previous.pk if previous else None)
                or event_at <= posting.created_at or (previous and event_at <= previous.created_at)):
            raise SettlementError('第三轮后付款资金事件顺序异常')
        verified = verify_run_locked(event.run)
        if verified.pk != event.pk or verified.snapshot != event.snapshot:
            raise SettlementError('加购结算事件与实际补资凭证不一致')
        previous = event
    return events


def _addon_history_locked(order, version, events):
    """Replay the verified add-on events over the history before this refund."""
    from .points_transfer_followup_addon_version import latest_run_locked
    posting, transfer = version.posting, version.transfer_revision
    from rest_framework.exceptions import ValidationError
    try:
        latest = latest_run_locked(order, transfer.followup_revision, before=posting.created_at)
    except ValidationError as exc:
        raise SettlementError('第三轮加购历史资金事件待核对') from exc
    if latest and latest.created_at > transfer.created_at:
        if (latest.created_at >= posting.created_at
                or latest.points_followup_snapshot.get('post_followup_transfer_id') != transfer.pk
                or latest.points_followup_snapshot.get('post_followup_transfer_hash') != transfer.evidence_hash):
            raise SettlementError('第三轮加购资金版本与转单不一致')
        history = latest.points_followup_snapshot.get('addon_history')
    else:
        history = transfer.snapshot.get('addon_history')
    if history is None and events:
        history = []
    if not isinstance(history, list):
        raise SettlementError('第三轮加购资金历史缺失')
    history = deepcopy(history)
    by_payment = {item['payment_id']: item for item in history}
    for event in events:
        if event.handover_id:
            handover = event.handover
            target = by_payment.get(handover.payment_id)
            if not target or target['handover_id'] != handover.previous_id:
                raise SettlementError('第三轮后接替与原付款责任版本不一致')
            snapshot = event.snapshot
            target['provider_units'] += (sum(row[4] for row in snapshot['after_shares'])
                                         - sum(row[4] for row in snapshot['before_shares']))
            target['handover_id'] = handover.pk
            if target['provider_units'] < 0:
                raise SettlementError('第三轮后接替收益异常')
            continue
        if event.refund_id:
            refund = event.refund
            target = by_payment.get(refund.payment_id)
            if not target:
                raise SettlementError('第三轮后退款没有原付款历史')
            target['refund_ids'].append(refund.pk)
            target['paid_units'] -= refund.amount
            for part in event.snapshot['source_plan']:
                key = {'PREPAID': 'principal_units', 'GIFT': 'gift_units',
                       'COMPENSATION': 'compensation_units'}.get(part['kind'])
                if not key:
                    raise SettlementError('第三轮后退款付款来源异常')
                target[key] -= part['amount_raw']
            target['recovery_units'] += refund.wallet_deduction + refund.deposit_deduction
            main = Counter(dict(target.get('main_deductions', [])))
            for person in event.snapshot['participants']:
                for _, payment_id, _, amount in person['earning_deductions']:
                    if payment_id not in by_payment:
                        raise SettlementError('第三轮后退款承担缺少原付款')
                    by_payment[payment_id]['provider_units'] -= amount
                if person['main_pending']:
                    main[person['account_id']] += person['main_pending']
            target['main_deductions'] = [list(item) for item in sorted(main.items())]
            if any(item[key] < 0 for item in history for key in
                   ('paid_units', 'principal_units', 'gift_units', 'compensation_units', 'provider_units')):
                raise SettlementError('第三轮后退款超过实际付款或收益')
            continue
        payment = event.payment
        sources = Counter()
        for _, _, kind, amount in event.snapshot['sources']:
            sources[kind] += amount
        history.append({'payment_id': payment.pk, 'handover_id': None, 'refund_ids': [],
            'paid_units': payment.intent.amount, 'principal_units': sources['PREPAID'],
            'gift_units': sources['GIFT'], 'compensation_units': sources['COMPENSATION'],
            'provider_units': payment.provider_income, 'main_deductions': [],
            'inviter_units': 0, 'recovery_units': 0})
        by_payment[payment.pk] = history[-1]
    return history
