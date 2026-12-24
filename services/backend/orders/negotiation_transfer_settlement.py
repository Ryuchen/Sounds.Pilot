"""普通转单退款按已核验的资金事件还原每份履约收益。"""
from collections import defaultdict
from dataclasses import asdict, replace
from datetime import timedelta

from django.utils import timezone
from rest_framework.exceptions import ValidationError
from stores.db import transaction

from .models import NegotiationExecution, Order, OrderTransferNegotiationEvidence, OrdinaryTransferFollowupRound
from .segment_addon_settlement import ordinary_parts_locked
from .negotiation_execution import verify_execution
from .negotiation_settlement import execution_for_order
from .negotiation_termination import verify_termination_evidence
from .negotiation_transfer_evidence import verify_locked
from .negotiation_transfer_preview import _require_isolated
from .segment_settlement_plan import (SegmentAmount, SegmentSettlementPlan, build_segment_settlement_plan,
                                      people_from_shares, refunded_people_locked)
from .settlement import SettlementError


def build_locked(order, *, now=None):
    try:
        _require_isolated()
    except ValidationError as exc:
        raise SettlementError('普通转单退款收益尚未开放') from exc
    if (not transaction.get_connection().in_atomic_block or order.status != Order.Status.COMPLETED
            or not order.completed_at or order.service_aftersale_hours is None or order.service_freeze_hours is None):
        raise SettlementError('转单退款后的结算条件尚未满足')
    execution = execution_for_order(order, lock=True)
    if not execution or not execution.refund_id or not execution.termination_processed_at:
        raise SettlementError('转单退款协商凭证缺失')
    try:
        shares = verify_execution(execution)
        verify_termination_evidence(execution)
        evidence = verify_locked(execution)
    except ValidationError as exc:
        raise SettlementError('转单退款协商凭证待核对') from exc
    if not evidence:
        raise SettlementError('转单退款凭证缺失')
    snapshot, now = evidence.snapshot, now or timezone.now()
    # A subsequent transfer has its own economics. Never pay the old frozen
    # segment plan as if that later assignment had not happened.
    current_segments = set(order.original_attribution.segments.values_list('pk', flat=True))
    if current_segments != {item['id'] for item in snapshot['segments']}:
        raise SettlementError('后续转单已产生新履约段，须按新逐段资金版本结算')
    from .ordinary_transfer_capability import permits as production_permits
    if production_permits(order):
        from .ordinary_transfer_refund_funding import plan_locked
        from .points_funding_plan import PointsFundingPlanError
        try:
            from .models import OrderAddonPayment
            if OrderAddonPayment.objects.filter(intent__order=order).exists():
                from .ordinary_transfer_addon_funding import plan_locked as addon_plan_locked
                addon = addon_plan_locked(order.pk, allow_finalized=bool(order.settled_at))
                main_funding, current_funding = addon.main, addon.combined
            else:
                addon = None
                main_funding = current_funding = plan_locked(order.pk, allow_finalized=bool(order.settled_at))
        except PointsFundingPlanError as exc:
            raise SettlementError('转单退款后的补资凭证待核对') from exc
        if current_funding.release_units or current_funding.remaining_units:
            raise SettlementError('转单退款后的门店补资尚未结清')
        funding = asdict(current_funding)
        if addon:
            funding['addons'] = list(addon.addon_parts)
            funding['addon_history'] = list(addon.addon_history)
            funding['main_deductions'] = list(addon.main_deductions)
            funding['main_provider_income_units'] = main_funding.provider_income_units
            from django.core.exceptions import ValidationError as DjangoValidationError
            from .ordinary_transfer_addon_rounding import facts as addon_rounding_facts
            try:
                funding['addon_rounding'] = addon_rounding_facts(order)
            except DjangoValidationError as exc:
                raise SettlementError('转单加购退款取整事实待核对') from exc
    else:
        addon = None
        funding = snapshot['funding_if_recovered']
        if funding['required_units'] or funding['allocated_units']:
            raise SettlementError('转单退款后的资金来源或补资尚待核对')
    main_provider_income = funding.get('main_provider_income_units', funding['provider_income_units'])
    main_external = (main_funding.planned_provider_external_units if addon else funding['planned_provider_external_units'])
    if (main_external != sum(row.wallet_deduction + row.deposit_deduction for row in shares)
            or sum(row.pending_deduction for row in shares) + main_provider_income !=
               sum(row['income'] for row in snapshot['lines'])):
        raise SettlementError('转单退款后的资金来源或补资尚待核对')
    rows_by_kind = defaultdict(int)
    for row in order.funding_allocations.all():
        rows_by_kind[row.kind] += row.refunded_amount
    if any(rows_by_kind[key] != amount for key, amount in snapshot['return_sources'].items()):
        raise SettlementError('原付款退款来源已变化')
    segments = {row['id']: row for row in snapshot['segments']}
    outgoing = {row['previous_segment_id'] for row in snapshot['transfers']}
    addon_segments = {part['segment_id'] for part in funding.get('addons', ())}
    grouped = defaultdict(list)
    for segment in segments.values():
        if segment['started_at'] and (segment['id'] not in outgoing or segment['original_share'] > 0
                                      or segment['id'] in addon_segments):
            grouped[segment['account_id']].append(segment['id'])
    affected = {row.account_id: row for row in shares}
    if not grouped or not set(affected).issubset(grouped):
        raise SettlementError('转单退款履约人员待核对')
    ended_at = dict.fromkeys(execution.proposal.affected_segment_ids or [], min(execution.accepted_at, order.completed_at))
    incomes = dict.fromkeys(grouped, 0)
    for line in snapshot['lines']:
        if line['account_id'] in incomes:
            incomes[line['account_id']] += line['income']
    later = dict(funding.get('main_deductions', ()))
    for account in incomes:
        prior = snapshot.get('prior_addon_deductions', {}).get(str(account), 0)
        incomes[account] -= max(prior, later.get(account, 0))
        if account in affected:
            incomes[account] -= affected[account].pending_deduction
    people = people_from_shares(order, grouped, incomes, ended_at, now=now, error='加购退款扣减超过本人主单保留收益')
    addon_income = sum(part['provider_income_units'] for part in funding.get('addons', ()))
    if sum(person.income for person in people) + addon_income != funding['provider_income_units']:
        raise SettlementError('退款后逐人收益与资金依据不一致')
    lines = tuple(SegmentAmount(**row) for row in snapshot['lines'])
    plan = SegmentSettlementPlan(order.amount, lines, people, funding['inviter_income_units'],
                                 funding['store_income_units'], 0)
    return plan, funding


def refund_plan_locked(order, *, now=None):
    from .ordinary_transfer_end_scope import post_refund_transfer_version

    if not transaction.get_connection().in_atomic_block or order.status != order.Status.COMPLETED:
        raise SettlementError('整单尚未完成或订单事务未锁定')
    if post_refund_transfer_version(order):
        return _revised_plan(order, _post_transfer(order), now=now)
    if order.ordinary_transfer_followups.filter(execution__isnull=False).exists():
        return _revised_plan(order, _followup(order), now=now)
    if order.refund_records.exists():
        return build_locked(order, now=now)
    return _first_zero(order, now=now)


def _net_allocated(allocations, *kinds):
    from .points_funding_evidence import net_allocations
    return sum(net for _, net in net_allocations(allocations, *kinds))


def _first_zero(order, *, now):
    evidence = OrderTransferNegotiationEvidence.objects.select_for_update().select_related('execution').filter(order=order).first()
    if not evidence or evidence.execution.refund_id or not evidence.execution.zero_order_id:
        raise SettlementError('首次零退款协商凭证缺失')
    from .negotiation_zero import verify_zero_execution, verify_zero_termination
    try:
        verify_zero_execution(evidence.execution)
        verify_zero_termination(evidence.execution)
        from .negotiation_transfer_evidence import _segment_facts
        facts, _ = _segment_facts(order)
        if {item['id'] for item in facts} != {item['id'] for item in evidence.snapshot['segments']}:
            raise ValidationError('零退款后发生转单，需要新的资金版本')
        plan = build_segment_settlement_plan(order, allow_recorded=True, _allow_recorded_refunds=True)
        from engagement.funding_wallet import validate_order_funding_sources
        sources = list(order.funding_allocations.select_for_update().select_related('lot').order_by('pk'))
        validate_order_funding_sources(order, sources)
        paid = {kind: sum(row.amount for row in sources if row.kind == kind)
                for kind in ('PREPAID', 'GIFT', 'COMPENSATION')}
        if sum(paid.values()) != order.amount or any(row.refunded_amount for row in sources):
            raise ValidationError('零退款原付款来源待核对')
        from .points_funding_evidence import _verified_allocations_for_locked_order
        allocations = _verified_allocations_for_locked_order(order)
        allocated = _net_allocated(allocations)
        from .points_negotiation_preview import funding_after_refund
        main = funding_after_refund(principal_units=paid['PREPAID'], gift_units=paid['GIFT'],
            compensation_units=paid['COMPENSATION'], returned_prepaid_units=0, returned_gift_units=0,
            returned_compensation_units=0, provider_income_units=sum(line.income for line in plan.segments),
            pending_deduction_units=0, provider_external_units=0,
            order=order,
            allocated_units=allocated)
        from .addon_funding_history import combined_at
        history = combined_at(order, main, timezone.now(), segment_shares=[
            (line.segment_id, line.account_id, line.basis, line.fee, line.income) for line in plan.segments])
        if history.get('addon_history'):
            from .refunded_addon_funding import combine_refunded_history
            by_account = defaultdict(int)
            for line in plan.segments:
                by_account[line.account_id] += line.income
            funding = combine_refunded_history(main, history, main_retained_by_account=by_account)
        else:
            funding = main
    except (ValidationError, ValueError) as exc:
        raise SettlementError('零退款逐段资金凭证待核对') from exc
    if funding.remaining_units or funding.release_units:
        raise SettlementError('门店补资尚未足额或多余分配尚未释放')
    selected = set(evidence.execution.proposal.affected_segment_ids or [])
    addon_parts = ordinary_parts_locked(order, dict.fromkeys(selected, evidence.execution))
    deductions = dict(history.get('main_deductions', []))
    now, people = now or timezone.now(), []
    for person in plan.persons:
        blockers = [item for item in person.blockers if item != '售后等待期尚未结束']
        start = (evidence.execution.accepted_at if person.segment_ids and
                 all(pk in selected for pk in person.segment_ids) else order.completed_at)
        if not start or now < start + timedelta(hours=order.service_aftersale_hours):
            blockers.append('售后等待期尚未结束')
        income = person.income - deductions.get(person.account_id, 0)
        if income < 0:
            raise SettlementError('加购退款扣减超过本人收益')
        people.append(replace(person, income=income, blockers=tuple(blockers)))
    if sum(item.income for item in people) + sum(item['provider_income_units'] for item in addon_parts) != funding.provider_income_units:
        raise SettlementError('零退款逐段收益与整单资金不守恒')
    details = asdict(funding)
    details.update(addons=addon_parts, addon_history=history.get('addon_history', []), first_zero_execution_id=evidence.execution_id)
    return replace(plan, persons=tuple(people), inviter_income=funding.inviter_income_units,
                   store_income=funding.store_income_units), details


def _post_transfer(order):
    from .ordinary_post_refund_transfer import current_locked
    from .points_funding_evidence import _verified_allocations_for_locked_order
    try:
        revision = current_locked(order)
        if not revision:
            raise ValidationError('后续转单资金版本缺失')
        allocations = _verified_allocations_for_locked_order(order)
        allocated = _net_allocated(allocations)
    except ValidationError as exc:
        raise SettlementError('后续转单资金版本待核对') from exc
    funding = dict(revision.snapshot['funding'])
    if allocated != funding['required_units']:
        raise SettlementError('后续转单门店补资尚未足额或多余资金尚未释放')
    zero_pretransfer_id = revision.snapshot.get('zero_pretransfer_execution_id')
    if zero_pretransfer_id:
        from .ordinary_transfer_addon_rounding import facts as addon_rounding_facts
        addon_rounding = addon_rounding_facts(order)
    else:
        addon_rounding = revision.snapshot['addon_rounding']
    funding.update(allocated_units=allocated, remaining_units=0, release_units=0,
                   post_refund_revision_id=revision.pk, addon_history=revision.snapshot['addon_history'],
                   addon_rounding=addon_rounding)
    receipt_ids = ([zero_pretransfer_id] if zero_pretransfer_id and revision.snapshot.get('pre_main_transfer_v1')
                   else revision.snapshot['receipts'])
    last_round = OrdinaryTransferFollowupRound.objects.filter(order=order, execution__isnull=False).order_by('-sequence').first()
    if last_round:
        funding['followup_round_id'] = last_round.pk
    return revision.snapshot, funding, receipt_ids


def _followup(order):
    row = (OrdinaryTransferFollowupRound.objects.select_for_update().filter(
        order=order, execution__termination_processed_at__isnull=False).select_related('execution')
        .order_by('-sequence', '-pk').first())
    if not row:
        raise SettlementError('追加协商逐轮凭证缺失')
    from .ordinary_transfer_followup_revision import verify_locked as verify_revision
    try:
        verify_revision(row.settlement_revision)
        from .points_funding_evidence import _verified_allocations_for_locked_order
        from .addon_funding_release import verify_run
        allocations = _verified_allocations_for_locked_order(order)
        allocation_by_id = {item.pk: item for item in allocations}
        refunds = order.addon_refunds.filter(created_at__gt=row.execution.termination_processed_at)
        for refund in refunds.select_related('funding_release_run'):
            event = getattr(refund, 'funding_release_run', None)
            if (not event or not isinstance(event.ordinary_refund_snapshot, dict)
                    or event.ordinary_refund_snapshot.get('kind') != 'ordinary_followup_addon_refund_v1'):
                raise ValidationError('追加协商后加购退款资金版本缺失')
            verify_run(event)
            from .ordinary_followup_addon_receipt import verify as verify_refund_receipt
            if event.allocation_snapshot:
                witness = allocation_by_id.get(event.allocation_snapshot[0][0])
                if not witness:
                    raise ValidationError('加购退款历史到账分配缺失')
                verify_refund_receipt(event, witness.receipt_id)
            else:
                verify_refund_receipt(event, None)
        allocated = _net_allocated(allocations, 'refund', 'transfer', 'post')
        from .ordinary_transfer_followup_funding import plan_locked
        funding, history = plan_locked(row.pk, allocated=allocated)
    except (ValidationError, ValueError) as exc:
        raise SettlementError('追加协商资金或原结算清单待核对') from exc
    if funding.remaining_units or funding.release_units:
        raise SettlementError('整单门店补资尚未足额或多余分配尚未释放')
    details = asdict(funding)
    from django.core.exceptions import ValidationError as DjangoValidationError
    from .ordinary_transfer_addon_rounding import facts as addon_rounding_facts
    try:
        addon_rounding = addon_rounding_facts(order)
    except DjangoValidationError as exc:
        raise SettlementError('追加协商加购退款取整凭证异常') from exc
    details.update(addon_history=history.get('addon_history', []), followup_round_id=row.pk,
                   addon_rounding=addon_rounding)
    return row, details, [*row.facts['prior_execution_ids'], row.execution_id]


def _revised_plan(order, revision, *, now):
    from .addon_main_deduction import deductions_at
    from .ordinary_transfer_end_scope import endings

    source, funding, receipt_ids = revision
    plan = build_segment_settlement_plan(order, allow_recorded=True, _allow_recorded_refunds=True)
    post_transfer = 'post_refund_revision_id' in funding
    lines = source['lines'] if post_transfer else source.facts['segment_lines']
    if [asdict(line) for line in plan.segments] != lines:
        raise SettlementError('转单履约段已变化' if post_transfer else '追加协商后履约段已变化，请先核对新转单事实')
    if post_transfer:
        incomes = defaultdict(int)
        for line in plan.segments:
            incomes[line.account_id] += line.income
        for account, pending in source.get('pending', []):
            incomes[account] -= pending
        recorded = {}
    else:
        incomes = {int(key): value for key, value in source.facts['outstanding_income'].items()}
        for share in source.execution.shares.all():
            incomes[share.account_id] -= share.pending_deduction
        recorded = {int(key): value for key, value in source.facts['addon_main_deductions'].items()}
    for account, amount in deductions_at(order).items():
        extra = amount - recorded.get(account, 0)
        if not post_transfer and (account not in incomes or extra < 0):
            raise SettlementError('加购退款的主单收益归属待核对')
        incomes[account] -= extra
    receipts = list(NegotiationExecution.objects.filter(pk__in=receipt_ids).prefetch_related('shares'))
    ended = endings(order, receipts)
    parts = ordinary_parts_locked(order, ended)
    ended_at = {pk: min(event.accepted_at, order.completed_at) if post_transfer and order.completed_at else event.accepted_at
                for pk, event in ended.items()}
    people = refunded_people_locked(order, incomes, parts, ended_at, now=now,
                                    error='陪玩退款后收益异常' if post_transfer else '追加协商后的陪玩收益待核对')
    if sum(person.income for person in people) + sum(part['provider_income_units'] for part in parts) != funding['provider_income_units']:
        raise SettlementError('后续转单逐段收益与整单补资不守恒' if post_transfer else '逐段收益与整单补资不守恒')
    funding['addons'] = parts
    return SegmentSettlementPlan(plan.deal_amount, plan.segments, people, funding['inviter_income_units'],
                                 funding['store_income_units'], plan.fixed_fee_shortfall), funding
