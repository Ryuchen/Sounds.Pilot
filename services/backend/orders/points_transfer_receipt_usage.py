"""Receipt-local current-read proof for a points transfer funding release."""
from dataclasses import asdict

from django.core.exceptions import ValidationError


def historical_plan(facts, redemption, paid, through):
    from .points_transfer_refund_evidence import transfer_inputs
    from .points_funding_plan import PointsFundingPlanError
    try:
        inputs = transfer_inputs(facts, redemption.order, redemption, paid)
    except (PointsFundingPlanError, TypeError, ValueError) as exc:
        raise ValidationError('积分转单历史收益重算异常') from exc
    return _historical(facts, inputs, through)


def _historical(facts, inputs, through):
    from rest_framework.exceptions import ValidationError as RestValidationError
    from .points_transfer_refund_evidence import funding_at
    from .points_funding_plan import PointsFundingPlanError
    try:
        result = funding_at(facts, inputs, through)
    except (PointsFundingPlanError, RestValidationError, TypeError, ValueError) as exc:
        raise ValidationError('积分转单历史收益重算异常') from exc
    return result.funding, list(result.segment_shares)


def facts(row):
    from .points_receipt_usage import payment_sources, addon_payments_at
    from users.receipt_usage_sources import _digest
    from .models import OrderPointsFundingAllocation, OrderPointsTransferFundingRelease
    from .points_transfer_refund_evidence import _facts_current_read
    from .points_transfer_revision import _digest as revision_digest
    from .points_funding_allocation import plan_rebalance, PointsFundingAllocationError
    from engagement.funding_wallet import validate_order_funding_sources
    from rest_framework.exceptions import ValidationError as RestValidationError
    from types import SimpleNamespace

    revision, allocation = row.revision, row.allocation
    order = revision.order
    redemption = allocation.redemption
    if (not redemption or allocation.service_order_id or redemption.order_id != order.pk
            or order.is_gift_snapshot or order.source_order_id or not isinstance(revision.allocations, list)):
        raise ValidationError('积分转单到账释放来源异常')
    facts = _facts_current_read(order, getattr(row, 'read_receipt_id', allocation.receipt_id))
    transfers, segments = facts['transfers'], facts['segments']
    if any(item['pre_service_released'] for item in segments):
        from .models import OrderPrestartHandoff
        from .points_transfer_refund_access import _prestart_slot_counts
        handoff = OrderPrestartHandoff.objects.filter(order=order).order_by('-pk').first()
        if not handoff:
            raise ValidationError('积分订单服务前改派凭证缺失')
        prestart_counts = _prestart_slot_counts(order, handoff)
    else:
        prestart_counts = {}
    by_id = {event['id']: event for event in transfers}
    last = by_id.get(revision.last_transfer_id)
    if not last or (revision.previous_transfer_id and revision.previous_transfer_id not in by_id):
        raise ValidationError('积分转单到账版本事件缺失')
    from django.utils.dateparse import parse_datetime
    boundary = parse_datetime(last['created_at'])
    if not boundary or revision.created_at < boundary:
        raise ValidationError('积分转单到账版本时间异常')
    if order.refund_records.filter(created_at__lte=boundary).exists():
        raise ValidationError('转单时主单退款到账版本尚未接入')
    addons, simultaneous = addon_payments_at(order, boundary)
    if (simultaneous
            or any(item.refund_records.filter(created_at=boundary).exists() for item in addons)):
        raise ValidationError('转单时加购来源或时序尚未接入')
    addon_events = None
    handover_events = []
    intervening_refunds = []
    read_receipt_id = getattr(row, 'read_receipt_id', allocation.receipt_id)
    if addons:
        from .points_addon_receipt_usage import payment_facts, facts as addon_refund_facts
        from .models import OrderAddonHandover, OrderAddonFundingReleaseRun, OrderOriginalShareTransfer
        by_payment = {item.pk: item for item in addons}
        handovers = list(OrderAddonHandover.objects.filter(payment_id__in=by_payment, status='ACCEPTED',
            accepted_at__lte=boundary).order_by('accepted_at', 'pk'))
        if handovers:
            previous = by_id.get(revision.previous_transfer_id)
            if (not previous or len({first.payment_id for first in handovers}) != len(handovers)
                    or len({first.accepted_at for first in handovers}) != len(handovers)
                    or any(first.previous_id or first.kind != 'STANDARD' or first.accepted_at >= boundary
                           or first.source_segment_id != previous['previous_segment_id']
                           or first.target_segment_id != previous['next_segment_id']
                           or first.target_segment_id != last['previous_segment_id'] for first in handovers)):
                raise ValidationError('转单时此前加购接替来源异常')
            if len(addons) > 1:
                from .points_transfer_refund_access import same_seat_addon_payments, unaffected_addon_for_return
                original = OrderOriginalShareTransfer.objects.select_related('previous_segment').get(
                    pk=previous['id'], previous_segment__attribution__order=order)
                if revision.last_transfer.next_segment.provider_account_id != original.previous_segment.provider_account_id:
                    raise ValidationError('转单时同席原陪玩待核对')
                if len(handovers) == 1:
                    other_verified = unaffected_addon_for_return(order, by_payment[handovers[0].payment_id], addons,
                                                                  original, boundary=boundary)
                else:
                    other_verified = (len(handovers) == len(addons)
                                      and same_seat_addon_payments(order, addons, original))
                if not other_verified:
                    raise ValidationError('转单时多项加购的履约或退款范围异常')
            from .addon_handover import verify_handover
            from .addon_funding_release import verify_run
            from .points_addon_handover_refund_facts import verify_refunds_before_second_handover
            for first in handovers:
                payment = by_payment[first.payment_id]
                prior = OrderAddonFundingReleaseRun.objects.filter(handover=first, created_at__lt=boundary).first()
                if (OrderPointsFundingAllocation.objects.filter(redemption=redemption,
                        created_at__lte=first.accepted_at).exists()
                        and (not prior or not prior.points_handover_hash or not prior.points_handover_snapshot)):
                    raise ValidationError('转单时此前加购接替资金凭证缺失')
                try:
                    verify_handover(payment, first, as_of=boundary, receipt_id=read_receipt_id)
                    if prior:
                        verify_run(prior, _skip_usage=True, witness_receipt_id=read_receipt_id)
                except RestValidationError as exc:
                    raise ValidationError('转单时此前加购接替凭证异常') from exc
                handover_events.append([first.pk, prior.pk if prior else None, prior.points_handover_hash if prior else None])
                refunds = list(payment.refund_records.filter(created_at__lt=boundary).order_by('created_at', 'pk'))
                if refunds:
                    intervening_refunds.extend(verify_refunds_before_second_handover(
                        refunds, first, before=boundary, receipt_id=read_receipt_id))
        for addon in addons:
            payment_facts(addon, read_receipt_id=read_receipt_id)
            for prior_refund in addon.refund_records.filter(created_at__lt=boundary).order_by('pk'):
                addon_refund_facts(prior_refund, read_receipt_id=read_receipt_id)
        if len(addons) > 1:
            from .points_addon_receipt_usage import _prior_addon_events
            addon_events = _prior_addon_events(order, boundary, read_receipt_id=read_receipt_id)
    original, spent = redemption.payment, redemption.ledger
    if (original.order_id != order.pk or original.wallet.account_id != order.customer_account_id
            or original.tx_type != 'PAY' or original.status != 'SUCCESS' or original.amount != -redemption.paid_units
            or original.reversal_of_id or original.reversals.exists()
            or original.balance_after != original.balance_before + original.amount
            or redemption.paid_units != order.amount or redemption.deal_units != redemption.paid_units + redemption.discount_units
            or spent.order_id != order.pk or spent.account_id != order.customer_account_id
            or spent.kind != 'ORDER_POINTS_REDEEM' or spent.amount != -redemption.points_hundredths
            or spent.event_key != f'order:{order.pk}:points-redemption'):
        raise ValidationError('积分转单原付款或积分流水异常')
    sources = payment_sources(order)
    try:
        validate_order_funding_sources(order, sources)
    except RestValidationError as exc:
        raise ValidationError('积分转单原付款来源异常') from exc
    paid = {kind: sum(item.amount for item in sources if item.kind == kind)
            for kind in ('PREPAID', 'GIFT', 'COMPENSATION')}
    incoming = {event['next_segment_id']: event for event in transfers}
    outgoing = {event['previous_segment_id']: event for event in transfers}
    if len(incoming) != len(transfers) or len(outgoing) != len(transfers):
        raise ValidationError('积分转单历史关联重复')
    counts = dict(prestart_counts)
    segment_map = {item['id']: item for item in segments}
    for event in transfers:
        previous, following = segment_map.get(event['previous_segment_id']), segment_map.get(event['next_segment_id'])
        if (not previous or not following or previous['slot'] != following['slot']
                or event['basis_before'] != event['retained_basis'] + event['transferred_basis']
                or event['original_share_before'] != event['retained_share'] + event['transferred_share']):
            raise ValidationError('积分转单原份额不守恒')
        if event['id'] <= revision.last_transfer_id:
            counts[previous['slot']] = counts.get(previous['slot'], 0) + 1
    if any(count > 2 for count in counts.values()):
        raise ValidationError('积分转单超过席位次数上限')

    from .points_transfer_refund_evidence import transfer_inputs
    from .points_funding_plan import PointsFundingPlanError
    try:
        inputs = transfer_inputs(facts, order, redemption, paid)
    except (PointsFundingPlanError, TypeError, ValueError) as exc:
        raise ValidationError('积分转单历史收益重算异常') from exc
    before_plan, before_lines = _historical(facts, inputs, revision.previous_transfer_id)
    after_plan, after_lines = _historical(facts, inputs, revision.last_transfer_id)
    if addons:
        from .addon_funding_history import load_addons_at, combine
        evidence = load_addons_at(order, boundary)
        before = combine(before_plan, before_lines, evidence)
        after = combine(after_plan, after_lines, evidence)
    else:
        before, after = asdict(before_plan), asdict(after_plan)
    if (before != revision.before_funding or after != revision.after_funding
            or revision.previous_transfer_id >= revision.last_transfer_id):
        raise ValidationError('积分转单到账资金快照异常')
    earlier_events = [event for event in transfers if event['id'] < revision.last_transfer_id
                      and parse_datetime(event['created_at']) < boundary]
    preceding = max((event['id'] for event in earlier_events), default=0)
    if preceding != revision.previous_transfer_id:
        raise ValidationError('积分转单到账版本前驱异常')
    handover_runs = {event[1] for event in handover_events if event[1] is not None}
    for item in revision.allocations:
        if not isinstance(item, list) or len(item) != 4 or any(type(value) is not int for value in item):
            raise ValidationError('积分转单到账分配快照异常')
    from collections import Counter
    from .models import OrderAddonFundingRelease
    from .points_receipt_usage import releases_by_allocation
    from users.receipt_usage_sources import _addon_release_facts
    ids = {item[0] for item in revision.allocations}
    linked_rows = OrderPointsFundingAllocation.objects.select_related('receipt').filter(redemption=redemption).in_bulk(ids)
    if linked_rows.keys() != ids:
        raise ValidationError('积分转单到账分配或前次释放异常')
    transfers_used = Counter()
    for pk, amount in OrderPointsTransferFundingRelease.objects.filter(allocation_id__in=ids,
            revision__last_transfer_id__lt=revision.last_transfer_id).values_list('allocation_id', 'amount'):
        transfers_used[pk] += amount
    releases = releases_by_allocation(list(linked_rows.values()), OrderAddonFundingRelease.objects.filter(
        run__created_at__lt=boundary).select_related('run__refund', 'allocation__redemption'))
    addon_ids = {item.pk for item in addons}
    for allocation_id, receipt_id, amount, previous in revision.allocations:
        linked = linked_rows[allocation_id]
        released = transfers_used[allocation_id]
        addon_rows = releases[allocation_id]
        for addon_row in addon_rows:
            if not addon_row.run.prestart_handoff_id and (not addons or not (addon_row.run.payment_id in addon_ids
                    or (addon_row.run.refund_id and addon_row.run.refund.payment_id in addon_ids
                        and addon_row.run.refund.created_at < boundary)
                    or addon_row.run_id in handover_runs)):
                raise ValidationError('积分转单此前加购释放来源异常')
            _addon_release_facts(addon_row, witness_receipt_id=read_receipt_id)
            released += addon_row.amount
        if (not linked or linked.receipt_id != receipt_id or linked.amount != amount
                or linked.created_at > boundary or previous != released):
            raise ValidationError('积分转单到账分配或前次释放异常')
        from stores.context import current_store
        from stores.models import PlatformPassRepaymentOperation
        from stores.platform_pass_repayment import _claimed_receipt, RepaymentError
        from .points_funding_evidence import legacy_allocation_records
        from users.models import PassRefundRepaymentAction
        try:
            operation, _ = legacy_allocation_records(linked, order.pk)
            if not operation or operation.completed_at > boundary:
                raise ValueError('allocation proof')
            receipt = _claimed_receipt(operation.claim, current_store().slug, linked.receipt)
            verified = False
            for verify_op in PlatformPassRepaymentOperation.objects.using('default').filter(
                    claim=operation.claim, kind='VERIFY', completed_at__isnull=False,
                    rejected_at__isnull=True, voided_at__isnull=True, completed_at__lte=boundary):
                verify_action = PassRefundRepaymentAction.objects.filter(pk=verify_op.tenant_action_id,
                    request_key=f'platform:{verify_op.pk.hex}', kind='VERIFY', receipt=receipt,
                    actor=str(verify_op.actor_id), allocation__isnull=True).first()
                if verify_action and verify_action.result == {'receipt_id': receipt.pk,
                        'verified_by': receipt.verified_by,
                        'verified_at': receipt.verified_at.isoformat() if receipt.verified_at else None}:
                    verified = True
                    break
            if not verified:
                raise ValueError('receipt verification')
        except (ValueError, TypeError, RepaymentError) as exc:
            raise ValidationError('积分转单平台到账或分配授权异常') from exc
    from django.db.models import Q
    historical_empty = (row.pk == 0 and row.amount == 0 and revision.allocations == []
        and allocation.created_at > boundary and not OrderPointsFundingAllocation.objects.filter(
            Q(redemption__order=order) | Q(service_order=order), created_at__lte=boundary).exists())
    if (not any(item[0] == allocation.pk and item[1] == allocation.receipt_id for item in revision.allocations)
            and not historical_empty):
        raise ValidationError('积分转单释放未绑定当前到账')
    try:
        plan = plan_rebalance(allocations=[(item[0], item[2], item[3]) for item in revision.allocations],
                              required=after['additional_store_funding_units'])
    except (PointsFundingAllocationError, ValueError, TypeError) as exc:
        raise ValidationError('积分转单到账释放计划异常') from exc
    actual = list(revision.releases.order_by('-allocation_id').values_list('allocation_id', 'amount'))
    draft = SimpleNamespace(last_transfer_id=revision.last_transfer_id, previous_transfer_id=revision.previous_transfer_id,
                            allocations=revision.allocations, before_funding=before, after_funding=after)
    if (revision.evidence_hash != revision_digest(order.pk, draft)
            or actual != [(part.allocation_id, part.amount) for part in plan.release_parts]):
        raise ValidationError('积分转单到账释放凭证异常')
    # Existing single-handover entries retain the exact bytes in their digest.
    handover_evidence = ([handover_events[0]] if len(handover_events) == 1 else
                         [{'handovers': handover_events}] if handover_events else [])
    return ('RELEASE', f'order:{allocation.pk}', f'points-transfer-release:{row.pk}', row.amount,
            _digest(['points-transfer-release', row.pk, row.amount, allocation.pk, allocation.receipt_id,
                     revision.pk, revision.evidence_hash, original.pk, spent.pk]
                    + ([addon_events] if addon_events is not None else [])
                    + handover_evidence
                    + intervening_refunds))
