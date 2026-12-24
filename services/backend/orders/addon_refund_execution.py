"""Post an agreed add-on refund in the same transaction as its funding deductions."""
from django.conf import settings
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from stores.db import transaction

from engagement.models import PointFundingLot
from users.models import EscortProfile
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.services import get_wallet
from .addon_refund import _locked, _source_plan
from .financial_lock import lock_order_money, lock_payroll_if_enabled
from .models import (Order, OrderAddonPayment, OrderAddonRefund, OrderAddonRefundEarningDeduction, OrderAddonSettlement,
                     OrderSegmentAddonSettlement, OrderAddonRefundProposal, OrderOriginalShareTransfer)


def enabled():
    from .points_business_access import permits
    return bool(permits(phase='refund', kind='addon')
                or getattr(settings, 'ADDON_REFUND_EXECUTION_INTERNAL_TESTING', False))


def _unaffected_service_refunds(order, provider_id):
    """A teammate's completed negotiation does not consume this person's share."""
    refunds = list(order.refund_records.select_for_update().order_by('pk'))
    if not refunds:
        return
    from .models import NegotiationExecution
    from .negotiation_execution import verify_execution
    from .negotiation_termination import verify_termination_evidence
    for refund in refunds:
        receipt = NegotiationExecution.objects.select_for_update().filter(refund=refund).first()
        if not receipt:
            from .models import PointsNegotiationPosting
            points = PointsNegotiationPosting.objects.select_for_update().filter(points_refund__refund=refund).first()
            if points:
                from .points_negotiation_termination import verify_termination_locked
                verify_termination_locked(points)
                if points.shares.filter(account_id=provider_id).exists():
                    raise ValidationError('陪玩已确认终止的服务部分不能重新协商')
                continue
        if not receipt or not receipt.termination_processed_at:
            raise ValidationError('主单退款的陪玩收益归属尚待核对')
        shares = verify_execution(receipt)
        verify_termination_evidence(receipt)
        if any(share.account_id == provider_id for share in shares):
            raise ValidationError('陪玩已确认终止的服务部分不能重新协商')


def _main_pending_income(order, provider_id):
    """Read the person's actual unpaid service share, including transfer segments."""
    from .models import OrderPointsSettlementPerson, OrderSegmentPersonSettlement
    transferred = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
    if transferred:
        if order.refund_records.exists():
            from .points_service_payment import needs_integrated_processing
            if not needs_integrated_processing(order):
                from .ordinary_transfer_capability import permits as ordinary_transfer_permits
                if not ordinary_transfer_permits(order, allow_addon_refund=True, allow_addon_handover=True):
                    raise ValidationError('主单转单后的退款收益分摊尚待接通')
                from .addon_main_segment_deduction import remaining_locked
                return sum(amount for _, amount in remaining_locked(order, provider_id))
            from .points_transfer_refund_access import permits
            if not permits(order, phase='refund'):
                raise ValidationError('主单转单后的退款收益分摊尚待接通')
            from .addon_main_segment_deduction import remaining_locked
            return sum(amount for _, amount in remaining_locked(order, provider_id))
        from .points_service_payment import needs_integrated_processing
        from .segment_settlement_plan import build_segment_settlement_plan
        from .settlement import SettlementError
        try:
            from .points_transfer_refund_access import addon_payment_read
            with addon_payment_read(order):
                plan = build_segment_settlement_plan(order, allow_recorded=True,
                                                      _allow_points=needs_integrated_processing(order))
        except SettlementError as exc:
            raise ValidationError(str(exc)) from exc
        person = next((item for item in plan.persons if item.account_id == provider_id), None)
        if not person:
            raise ValidationError('主单陪玩收益不存在')
        settled = OrderSegmentPersonSettlement.objects.filter(manifest__order=order, account_id=provider_id).exists()
        return 0 if settled else person.income
    assignment = order.providers.select_for_update().filter(provider_account_id=provider_id).first()
    if not assignment:
        raise ValidationError('主单陪玩收益不存在')
    if assignment.settled_at or OrderPointsSettlementPerson.objects.select_for_update().filter(
            settlement__order=order, segment__provider_account_id=provider_id).exists():
        return 0
    from .ordinary_addon_production import eligible as ordinary_addon_eligible
    if order.refund_records.exists() and ordinary_addon_eligible(order, allow_open=True):
        from .models import NegotiationExecution
        from .negotiation_execution import verify_execution
        from .negotiation_termination import verify_termination_evidence
        execution = NegotiationExecution.objects.select_for_update().get(refund__order=order)
        shares = verify_execution(execution)
        verify_termination_evidence(execution)
        matches = [share for share in shares if share.account_id == provider_id]
        if len(matches) > 1:
            raise ValidationError('主单退款后陪玩剩余收益待核对')
        from .addon_main_deduction import deductions_at
        prior_addon = deductions_at(order, before=execution.created_at).get(provider_id, 0)
        if matches and (matches[0].assignment_id != assignment.pk
                or matches[0].retained_income != assignment.provider_income - prior_addon - matches[0].pending_deduction
                or matches[0].retained_income < 0):
            raise ValidationError('主单退款后陪玩剩余收益待核对')
        if matches:
            return matches[0].retained_income
    from .points_service_payment import needs_integrated_processing
    if needs_integrated_processing(order) and order.refund_records.exists():
        from .models import PointsNegotiationPosting
        from .points_negotiation_termination import verify_termination_locked
        postings = list(PointsNegotiationPosting.objects.filter(
            points_refund__redemption__order=order).order_by('created_at', 'pk'))
        if not postings:
            raise ValidationError('积分主单退款凭证不存在')
        posting = postings[0]
        verify_termination_locked(posting, allow_verified_later_final=len(postings) == 2)
        if len(postings) == 2:
            from .points_followup_termination import verify_followup_termination_locked
            verify_followup_termination_locked(postings[1])
            matches = [item for item in postings if item.shares.filter(account_id=provider_id).exists()]
            if len(matches) != 1:
                raise ValidationError('两次主单退款后的陪玩收益归属待核对')
            posting = matches[0]
        elif len(postings) != 1:
            raise ValidationError('积分主单退款次数待核对')
        from .points_service_participation import service_snapshots
        matches = [row for row in service_snapshots(order) if row.segment.provider_account_id == provider_id]
        if len(matches) != 1:
            raise ValidationError('积分主单陪玩收益快照不存在')
        snapshot = matches[0]
        share = posting.shares.filter(account_id=provider_id).first()
        if share:
            return share.retained_income
        from .addon_main_deduction import deductions_at
        prior = deductions_at(order, before=posting.created_at).get(provider_id, 0)
        if prior > snapshot.income_at_entry:
            raise ValidationError('主单退款前的加购收益占用异常')
        return snapshot.income_at_entry - prior
    _unaffected_service_refunds(order, provider_id)
    if needs_integrated_processing(order) and not order.refund_records.exists():
        from .points_funding_plan import PointsFundingPlanError, verified_person_income
        try:
            return verified_person_income(order.pk, provider_id)
        except PointsFundingPlanError as exc:
            raise ValidationError('积分主单陪玩收益待核对') from exc
    return assignment.provider_income


def _require_refund_operator(operator):
    from .refunds import authorized_refund
    if (not operator or operator._state.db != transaction.get_connection().alias
            or not operator.is_active or not operator.can_login or not authorized_refund(operator)):
        raise ValidationError('仅有退款权限的有效后台账号可以执行退款')


def _first_handover_after_refund(refund):
    handovers = list(refund.payment.handovers.filter(status='ACCEPTED', kind='STANDARD',
        previous__isnull=True, created_at__gt=refund.created_at, accepted_at__gt=F('created_at'),
        source_segment_id=refund.payment.intent.segment_id)[:2])
    if len(handovers) != 1:
        return None
    handover = handovers[0]
    if OrderOriginalShareTransfer.objects.filter(previous_segment_id=handover.source_segment_id,
            previous_segment__attribution__order_id=refund.order_id, next_segment_id=handover.target_segment_id,
            created_at__gt=refund.payment.buyer_transaction.created_at, created_at__lt=refund.created_at).exists():
        return handover
    return None


def _main_posting_after_room_addon_refund(order, payment_id, proposal_id):
    from .models import PointsNegotiationPosting
    from .points_transfer_refund_access import room_direct_addon_refund

    addon = room_direct_addon_refund(order)
    if not addon or (addon.payment_id, addon.proposal_id) != (payment_id, proposal_id):
        return None
    main_ids = list(order.refund_records.values_list('pk', flat=True)[:2])
    if len(main_ids) != 1:
        return None
    return PointsNegotiationPosting.objects.filter(points_refund__refund_id=main_ids[0],
        points_refund__redemption__order=order, created_at__gt=addon.created_at,
        termination_processed_at__isnull=False).first()


def _has_transfer_addon_refund_receipt(order, payment_id, proposal_id, *, allow_unsettled_room=False):
    recorded = OrderAddonRefund.objects.filter(order=order, payment_id=payment_id, proposal_id=proposal_id)
    room_order = order.room_required_snapshot is True
    if order.prestart_handoffs.exists():
        return False
    if order.refund_records.exists():
        if room_order:
            return _main_posting_after_room_addon_refund(order, payment_id, proposal_id) is not None
        from .points_returned_addon_refund import before_first_main_refund
        returned = before_first_main_refund(order)
        return bool(returned and returned.payment_id == payment_id and recorded.exists())
    transfers = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order)
    refund = None
    if not room_order:
        refund = recorded.filter(payment__handovers__status='ACCEPTED', payment__handovers__kind='STANDARD',
            payment__handovers__previous__isnull=True, payment__handovers__accepted_at__lt=F('created_at')).first()
    if not refund:
        room_in_progress = (allow_unsettled_room and room_order and not order.settled_at
                            and order.status in (order.Status.IN_SERVICE, order.Status.COMPLETED))
        if not room_in_progress and (not order.settled_at or order.status != order.Status.COMPLETED):
            return False
        prior = recorded.filter(funding_release_run__points_addon_snapshot__isnull=False,
            payment__buyer_transaction__created_at__lt=F('created_at')).select_related(
                'payment__intent', 'payment__buyer_transaction').first()
        if not prior:
            return False
        if not prior.payment.handovers.exists():
            return transfers.filter(next_segment_id=prior.payment.intent.segment_id,
                created_at__lt=prior.payment.buyer_transaction.created_at).exists()
        return not room_order and _first_handover_after_refund(prior) is not None
    payments = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('buyer_transaction'))
    if len(payments) > 1:
        from .points_transfer_refund_access import same_seat_addon_payments, unaffected_addon_for_return
        original = transfers.select_related('previous_segment').order_by('created_at', 'pk').first()
        if (not original or original.created_at >= refund.created_at
                or original.previous_segment_id != refund.payment.intent.segment_id
                or not (same_seat_addon_payments(order, payments, original)
                        or unaffected_addon_for_return(order, refund.payment, payments, original, boundary=refund.created_at))):
            return False
    elif len(payments) != 1 or not transfers.exists():
        return False
    # A refund posted before the first allocation can still use the original refund path.
    # An accepted second handover, however, requires its original funded proof on readback.
    return (recorded.filter(funding_release_run__isnull=False).exists()
            or recorded.filter(payment__handovers__status='ACCEPTED',
                               payment__handovers__previous__isnull=False).exists())


def _verify_refund_audit(refund):
    from console.models import AdminAuditLog

    order_id, payment_id, proposal_id = refund.order_id, refund.payment_id, refund.proposal_id
    audits = list(AdminAuditLog.objects.filter(resource='addon-refund', object_id=str(refund.pk),
        method='POST', path=f'/api/admin/orders/{order_id}/addons/payments/{payment_id}/refund-proposals/{proposal_id}/execute/',
        status_code=200)[:2])
    expected = {'order_id': order_id, 'payment_id': payment_id, 'proposal_id': proposal_id, 'amount': refund.amount}
    if len(audits) != 1 or audits[0].operator_account_id != refund.operator_id or audits[0].request_body != expected:
        raise ValidationError('原加购退款审计凭证待核对')
    return audits[0]


def _replay_transfer_addon_refund(order_id, payment_id, proposal_id, operator, *, allow_unsettled_room=False):
    from .addon_funding_release import verify_run
    from .points_transfer_refund_access import after_transfer, verification_scope
    from .points_voluntary_paid_evidence import verify_standard_refund_current_read

    _require_refund_operator(operator)
    with after_transfer(order_id, phase='report', pending_payment_id=payment_id, read_only=True) as order:
        refund = OrderAddonRefund.objects.select_related('funding_release_run', 'payment__intent',
            'payment__buyer_transaction').filter(
            order=order, payment_id=payment_id, proposal_id=proposal_id).first()
        if not refund or not _has_transfer_addon_refund_receipt(
                order, payment_id, proposal_id, allow_unsettled_room=allow_unsettled_room):
            raise ValidationError('原加购退款状态已变化，请先核对')
        if order.room_required_snapshot is True and order.refund_records.exists():
            from .points_negotiation_termination import verify_termination_locked
            posting = _main_posting_after_room_addon_refund(order, payment_id, proposal_id)
            with verification_scope(order):
                verify_termination_locked(posting)
        _verify_refund_audit(refund)
        run = getattr(refund, 'funding_release_run', None)
        if not run or not run.points_addon_hash or not run.points_addon_snapshot:
            raise ValidationError('原加购退款补资凭证待核对')
        verify_run(run, _skip_usage=True)
        verify_standard_refund_current_read(run)
        snapshot = run.points_addon_snapshot
        funding = snapshot.get('funding')
        if funding is None:
            handover = _first_handover_after_refund(refund)
            if handover:
                from .addon_handover import verify_transferred_handover_funding
                verify_transferred_handover_funding(order, refund.payment, handover)
            income = [snapshot.get('addon_income')] if snapshot.get('payment_id') == payment_id else []
        else:
            history = funding['addon_history']
            income = [row['provider_units'] for row in history if row['payment_id'] == payment_id]
        if len(income) != 1 or type(income[0]) is not int or income[0] < 0:
            raise ValidationError('原加购退款收益凭证待核对')
        return refund, income[0]


def _replay_original_points_addon_refund(order_id, payment_id, proposal_id):
    from console.models import AdminAuditLog
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.db.models import Q
    from .addon_funding_release import verify_run
    from .addon_payment import _verify_intent, _verify_legacy_points_payment, verify_order_debit_links
    from .addon_refund_share_allocation import verify as verify_share_allocations
    from .financial_lock import lock_existing_order_money
    from .models import OrderAddonHandover, OrderPointsFundingAllocation
    from .points_addon_receipt_usage import facts
    from .points_business_access import _bind, configured
    from .points_funding_evidence import verified_order_allocations_locked
    from .points_funding_plan import PointsFundingPlanError
    from .points_voluntary_paid_evidence import verify_standard_refund_current_read
    from .settlement import SettlementError

    if not configured() or not settings.RECEIPT_USAGE_LEDGER_ENABLED:
        return None
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if (not order or order.prestart_handoffs.exists() or order.refund_records.exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or OrderAddonHandover.objects.filter(payment__intent__order=order).exists()):
        return None
    try:
        lock_existing_order_money()
    except SettlementError as exc:
        raise ValidationError(str(exc)) from exc
    refund = order.addon_refunds.select_related('payment__intent', 'proposal__case', 'funding_release_run').filter(
        payment_id=payment_id, proposal_id=proposal_id).first()
    if not refund:
        raise ValidationError('原加购退款状态已变化，请先核对')
    payment, proposal, boundary = refund.payment, refund.proposal, refund.created_at
    if (order.addon_refunds.filter(created_at__lte=boundary).count() != 1
            or OrderAddonPayment.objects.filter(intent__order=order, buyer_transaction__created_at__lte=boundary).count() != 1
            or refund.buyer_coin_units_per_coin != LEGACY_COIN_UNITS
            or (order.settled_at and order.settled_at <= boundary)
            or order.providers.filter(provider_account_id=payment.intent.provider_id, settled_at__lte=boundary).exists()
            or payment.settlements.filter(settled_at__lte=boundary).exists()
            or payment.segment_settlements.filter(settled_at__lte=boundary).exists()):
        return None
    if (proposal.case_request_id != proposal.case.client_request_id
            or proposal.case_opened_at != proposal.case.created_at
            or not proposal.accepted_at or not proposal.case_opened_at <= proposal.created_at <= proposal.accepted_at <= boundary
            or proposal.decisions.filter(decided_at__lt=proposal.created_at).exists()
            or refund.amount % LEGACY_COIN_UNITS or refund.rounding_surplus):
        raise ValidationError('原加购退款方案或开案时间待核对')
    _verify_intent(payment.intent, order)
    _verify_legacy_points_payment(payment)
    verify_order_debit_links(order, table_exists=True)
    paths = f'/api/admin/orders/{order_id}/addons/payments/{payment_id}/refund-proposals/'
    audits = list(AdminAuditLog.objects.filter(resource='addon-refund-proposal', object_id=str(proposal_id),
        method='POST', path=paths, status_code=200)[:2])
    expected = {'order_id': order_id, 'payment_id': payment_id, 'amount': refund.amount, 'explanation': proposal.explanation}
    execution_audit = _verify_refund_audit(refund)
    if (len(audits) != 1 or audits[0].operator_account_id != proposal.created_by_id or audits[0].request_body != expected
            or not proposal.created_at <= audits[0].created_at <= proposal.accepted_at
            or execution_audit.operator_id != refund.legacy_operator_id
            or not proposal.accepted_at <= refund.buyer_transaction.created_at <= boundary <= execution_audit.created_at
            or proposal.source_plan != _source_plan(payment, refund.amount, returned={})):
        raise ValidationError('原加购退款确认、经办或原批次待核对')
    debit = refund.provider_transaction
    if (proposal.participants.exclude(provider_transaction_id=refund.provider_transaction_id).exists()
            or (debit and (debit.coin_units_per_coin != LEGACY_COIN_UNITS
                           or not refund.buyer_transaction.created_at <= debit.created_at <= boundary))):
        raise ValidationError('原加购退款承担流水单位或时序待核对')
    for deficit in refund.deposit_deficits.select_related('source_store_transaction'):
        debit = deficit.source_store_transaction
        if (deficit.coin_units_per_coin != LEGACY_COIN_UNITS or debit.coin_units_per_coin != LEGACY_COIN_UNITS
                or not boundary <= debit.created_at <= deficit.created_at <= execution_audit.created_at
                or not deficit.account_business_cycle
                or deficit.account_business_cycle != payment.intent.segment.provider_business_cycle
                or (debit.deposit_owner_id, debit.deposit_business_cycle)
                    != (deficit.account_id, deficit.account_business_cycle)):
            raise ValidationError('原加购退款押金单位或时序待核对')
    try:
        verify_share_allocations(refund)
    except DjangoValidationError as exc:
        raise ValidationError('原加购退款逐份额凭证待核对') from exc

    allocations = OrderPointsFundingAllocation.objects.filter(Q(redemption__order=order) | Q(service_order=order))
    if allocations.filter(created_at=boundary).exists():
        raise ValidationError('原加购退款补资时序待核对')
    original_ids = set(allocations.filter(created_at__lt=boundary).values_list('pk', flat=True))
    run = getattr(refund, 'funding_release_run', None)
    if not original_ids:
        if run is not None:
            raise ValidationError('原加购退款补资分配待核对')
        return refund, facts(refund)['addon_income']
    if (not run or not isinstance(run.points_addon_snapshot, dict) or not run.points_addon_hash
            or run.refunded_main_snapshot is not None or run.points_followup_snapshot is not None
            or run.created_at < boundary or not isinstance(run.allocation_snapshot, list)
            or any(not isinstance(item, list) or not item or type(item[0]) is not int for item in run.allocation_snapshot)
            or len(run.allocation_snapshot) != len(original_ids)
            or {item[0] for item in run.allocation_snapshot} != original_ids):
        raise ValidationError('原加购退款补资凭证待核对')
    try:
        with _bind(phase='report', kind='addon', order_id=order.pk, account_id=order.customer_account_id,
                   service_id=order.service_id):
            verified_order_allocations_locked(order, allocation_ids=original_ids,
                                              completed_by=refund.buyer_transaction.created_at)
    except PointsFundingPlanError as exc:
        raise ValidationError('原加购退款到账用途待核对') from exc
    verify_run(run)
    verify_standard_refund_current_read(run)
    return refund, run.points_addon_snapshot['addon_income']


@transaction.atomic
def execute(order_id, payment_id, proposal_id, *, operator, legacy_operator):
    """Return the refund and any frozen income from an original transfer add-on refund."""
    from .points_service_payment import needs_integrated_processing, uses_native_payment
    order = Order.objects.filter(pk=order_id).first()
    if (order and getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True
            and needs_integrated_processing(order)):
        from .points_business_access import service_order, transferred_refunded_addon
        if _has_transfer_addon_refund_receipt(order, payment_id, proposal_id):
            return _replay_transfer_addon_refund(order_id, payment_id, proposal_id, operator)
        lock_payroll_if_enabled()
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if not order:
            raise ValidationError('订单不存在')
        if uses_native_payment(order) and OrderAddonRefund.objects.filter(
                order=order, payment_id=payment_id, proposal_id=proposal_id).exists():
            # Replays remain valid after settlement without entering a new refund scope.
            return _execute(order_id, payment_id, proposal_id, operator=operator,
                            legacy_operator=legacy_operator, replay_only=True), None
        # A same-proposal request can commit while this request waits for the order.
        if _has_transfer_addon_refund_receipt(order, payment_id, proposal_id):
            return _replay_transfer_addon_refund(order_id, payment_id, proposal_id, operator)
        transferred = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
        if not transferred and order.refund_records.count() == 2:
            from .models import OrderPointsFollowupFundingRevision
            followup_at = OrderPointsFollowupFundingRevision.objects.filter(
                posting__points_refund__redemption__order=order).values_list('posting__created_at', flat=True).first()
            if followup_at and OrderAddonRefund.objects.filter(
                    order=order, payment_id=payment_id, proposal_id=proposal_id, proposal__status='ACCEPTED',
                    created_at__lt=followup_at, funding_release_run__refunded_main_snapshot__isnull=False).exists():
                # Verify the original refund without entering the preflight for a new add-on change.
                with service_order(order_id, phase='refund', addon=True, combined=True):
                    return _execute(order_id, payment_id, proposal_id, operator=operator,
                                    legacy_operator=legacy_operator, replay_only=True), None
        scope = (transferred_refunded_addon(order_id, payment_id, replay_proposal_id=proposal_id)
                 if transferred and order.refund_records.exists()
                 else service_order(order_id, phase='refund', addon=True, refund_payment_id=payment_id))
        with scope:
            return _execute(order_id, payment_id, proposal_id, operator=operator, legacy_operator=legacy_operator), None
    return _execute(order_id, payment_id, proposal_id, operator=operator, legacy_operator=legacy_operator), None


def verify_precise_execution(refund):
    from django.core.exceptions import ValidationError as DjangoValidationError
    from .addon_refund import _execution_receipt
    from .addon_refund_share_allocation import verify as verify_share_allocations
    from .models import OrderPointsFundingAllocation
    from .precise_discount_funding import uses_precise_allocations

    if not _execution_receipt(refund.proposal, refund):
        raise ValidationError('原加购退款钱包凭证待核对')
    if not uses_precise_allocations(refund.order) and OrderPointsFundingAllocation.objects.filter(service_order_id=refund.order_id,
            created_at__lte=refund.created_at).exists():
        raise ValidationError('原加购退款的补资凭证待核对')
    try:
        verify_share_allocations(refund)
    except DjangoValidationError as exc:
        raise ValidationError('原加购退款的逐份额凭证待核对') from exc
    return refund


def _verify_release_receipts(run, *, after_main=False):
    from users.receipt_usage_sources import verify_allocations_locked
    from .addon_funding_release import verify_run
    from .models import OrderPointsFundingAllocation

    verify_run(run)
    receipt_ids = OrderPointsFundingAllocation.objects.filter(
        pk__in=[row[0] for row in run.allocation_snapshot], receipt__usage_version__isnull=False
    ).order_by('receipt_id').values_list('receipt_id', flat=True).distinct()
    for receipt_id in receipt_ids:
        if after_main:
            from .ordinary_after_main_addon_receipt import verified_release
            verified_release(run, receipt_id)
        verify_allocations_locked(receipt_id)


def _verify_transferred_refund(order, previous):
    from .models import OrderAddonFundingReleaseRun
    from .addon_payment import verify_receipt
    from .addon_refund_share_allocation import verify as verify_share_allocations
    from django.core.exceptions import ValidationError as DjangoValidationError
    from .models import OrdinaryPostRefundTransferRevision, OrderPointsFundingAllocation
    verify_receipt(previous.payment)
    try:
        verify_share_allocations(previous)
    except DjangoValidationError as exc:
        raise ValidationError('已执行加购退款的逐份额凭证异常') from exc
    run = OrderAddonFundingReleaseRun.objects.filter(refund=previous).first()
    revision = OrdinaryPostRefundTransferRevision.objects.filter(order=order,
        source_kind='ADDON_REFUND', source_id=previous.pk).first()
    if revision:
        from .ordinary_post_refund_transfer import verify_locked as verify_revision
        verify_revision(revision)
        if run:
            raise ValidationError('加购退款存在重复资金版本')
        run = OrderAddonFundingReleaseRun.objects.filter(ordinary_transfer_revision=revision).first()
    funded_at_refund = OrderPointsFundingAllocation.objects.filter(service_order=order,
        created_at__lte=previous.created_at).exists()
    if funded_at_refund and not run:
        raise ValidationError('已执行转单加购退款的资金版本缺失')
    if run:
        _verify_release_receipts(run)
    from .models import OrdinaryPaidAddonRefundEvidence
    paid_evidence = OrdinaryPaidAddonRefundEvidence.objects.filter(refund=previous).first()
    if paid_evidence:
        from .ordinary_paid_addon_refund import verify_locked as verify_paid
        verify_paid(paid_evidence)
    return previous


def _replay_locked(order, previous, *, transferred_addon, production_addon, require_receipt):
    from .models import OrderAddonFundingReleaseRun, OrdinaryAddonPaidRefundEvidence
    evidence = OrdinaryAddonPaidRefundEvidence.objects.select_related(
        'settlement', 'refund__proposal', 'run').filter(refund=previous).first()
    if evidence:
        from .ordinary_addon_paid_refund import verify_recorded
        verify_recorded(evidence)
    from .points_service_payment import needs_integrated_processing
    if needs_integrated_processing(order) and order.refund_records.count() >= 3:
        from .models import PointsThirdAddonFundingRevision
        version = PointsThirdAddonFundingRevision.objects.select_related('run').filter(
            order=order, refund=previous).first()
        if not version:
            raise ValidationError('已执行退款缺少第三轮后的实际资金版本')
        from .points_third_addon_receipt_usage import verify_run_locked
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            verify_run_locked(version.run)
        except DjangoValidationError as exc:
            raise ValidationError('已执行退款的实际资金凭证待核对') from exc
        return previous
    if transferred_addon:
        return _verify_transferred_refund(order, previous)
    team_prior = OrderAddonFundingReleaseRun.objects.filter(handover__payment_id=previous.payment_id,
        points_handover_snapshot__kind='SAME_TEAM_V1').exists()
    run = OrderAddonFundingReleaseRun.objects.filter(refund=previous).first()
    ordinary_receipt = bool(run and production_addon and run.ordinary_prestart_snapshot
                            and run.ordinary_prestart_hash)
    ordinary_after_main = bool(run and production_addon
        and isinstance(run.ordinary_refund_snapshot, dict)
        and run.ordinary_refund_snapshot.get('kind') == 'ordinary_addon_after_main_refund_v1'
        and run.ordinary_refund_hash)
    if production_addon and not run and order.refund_records.count() == 1:
        from .models import NegotiationExecution, OrderPointsFundingAllocation
        main = NegotiationExecution.objects.filter(refund__order=order,
            termination_processed_at__isnull=False).select_related('refund').first()
        if (main and previous.created_at < main.created_at
                and not OrderPointsFundingAllocation.objects.filter(service_order=order,
                    created_at__lte=previous.created_at).exists()):
            from .ordinary_addon_prior_refund import verify_locked as verify_prior
            verify_prior(order, boundary=main.created_at)
            return previous
    if require_receipt or team_prior or ordinary_receipt or ordinary_after_main:
        from .addon_funding_release import verify_run
        if not run or not (run.points_addon_snapshot or run.points_followup_snapshot
                           or ordinary_receipt or ordinary_after_main):
            raise ValidationError('加购退款到账凭证缺失')
        if ordinary_receipt or ordinary_after_main:
            _verify_release_receipts(run, after_main=ordinary_after_main)
        else:
            verify_run(run)
        if ordinary_after_main:
            from .models import OrdinaryRefundedAddonPaidRevision
            revision = OrdinaryRefundedAddonPaidRevision.objects.filter(refund=previous, run=run).first()
            if revision:
                from .ordinary_refunded_addon_paid_receipt import verify as verify_refunded_paid
                verify_refunded_paid(run)
    return previous


def _execute(order_id, payment_id, proposal_id, *, operator, legacy_operator, replay_only=False):
    from .points_service_payment import uses_native_payment

    lock_payroll_if_enabled()
    _require_refund_operator(operator)
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order:
        raise ValidationError('订单不存在')
    lock_order_money()
    native_points = uses_native_payment(order)
    from .precise_discount_funding import prelock_receipts, verified_capacity_locked
    from .precise_discount_addon_funding import funded_payment
    from .precise_addon_store_funding import funded_refund_payment
    discount_addon = funded_payment(order)
    target = OrderAddonPayment.objects.filter(pk=payment_id, intent__order=order).select_related('intent').first()
    from .precise_staff_addon_refund import original_payments

    staff_addon = (target is not None and order.required_provider_count == 2 and target.pk in {
        row.pk for row in original_payments(order, getattr(order, 'precise_settlement', None))})
    own_addon = target if target and funded_refund_payment(target) else None
    if funded_addon := discount_addon or own_addon:
        if funded_addon.pk != payment_id:
            raise ValidationError('加购付款与原补资主单不一致')
        prelock_receipts(order)
        from .points_funding_plan import PointsFundingPlanError
        from .settlement import SettlementError
        try:
            if not verified_capacity_locked(order, cutoff=order.settled_at).fully_funded and discount_addon:
                raise ValidationError('主单原补资未足额')
        except (PointsFundingPlanError, SettlementError) as exc:
            raise ValidationError('主单原补资待核对') from exc
    if staff_addon:
        prelock_receipts(order)
    receipts = OrderAddonRefund.objects.filter(order=order, payment_id=payment_id, proposal_id=proposal_id)
    precise_receipt = receipts.exclude(buyer_coin_units_per_coin=LEGACY_COIN_UNITS,
                                     buyer_transaction__coin_units_per_coin=LEGACY_COIN_UNITS).first()
    if precise_receipt:
        from .addon_payment import verify_receipt

        if precise_receipt.payment.coin_units_per_coin == LEGACY_COIN_UNITS:
            verify_receipt(precise_receipt.payment)
        return verify_precise_execution(precise_receipt)
    if staff_addon:
        from .points_funding_plan import PointsFundingPlanError
        from .settlement import SettlementError

        try:
            if not verified_capacity_locked(order).fully_funded:
                raise ValidationError('客服双陪主单原补资未足额')
        except (PointsFundingPlanError, SettlementError) as exc:
            raise ValidationError('客服双陪主单原补资待核对') from exc
    from .points_addon_receipt_usage import prelock as prelock_addon_receipts
    usage_receipts = not (funded_addon or staff_addon) and prelock_addon_receipts(
        order, payment_id=payment_id, proposal_id=proposal_id)
    from .ordinary_addon_production import eligible as ordinary_addon_eligible
    production_addon = ordinary_addon_eligible(order, allow_open=True)
    native = target and target.intent.confirmation_coin_units_per_coin == COIN_HUNDREDTHS
    if native:
        from .precise_addon import refundable
        if not refundable(order, target):
            raise ValidationError('百分位加购原付款或未结算收益待核对')
        production_addon = True
    from .ordinary_transfer_capability import permits as ordinary_transfer_permits
    # Pending handovers are checked under lock below and invalidated only when
    # this refund actually changes their responsibility or earnings.
    transferred_addon = ordinary_transfer_permits(order, allow_addon_refund=True, allow_addon_handover=True)
    if not (enabled() or production_addon or transferred_addon):
        raise ValidationError('加购退款和整单结算尚未开放')
    previous = receipts.select_for_update().first()
    if replay_only and not previous:
        raise ValidationError('原加购退款凭证缺失')
    if previous:
        return _replay_locked(order, previous, transferred_addon=transferred_addon,
            production_addon=production_addon, require_receipt=usage_receipts or replay_only)
    from .points_service_payment import needs_integrated_processing
    if (needs_integrated_processing(order)
            and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            and order.refund_records.exists() and OrderAddonRefund.objects.filter(order=order).exists()):
        from .points_transfer_refund_access import permits as transfer_permits
        from .points_business_access import permits as business_permits
        if not (transfer_permits(order, phase='refund') and business_permits(order, phase='refund', kind='addon')):
            raise ValidationError('主单退款后的多次加购退款尚未接通')
    from .points_business_access import permits
    if production_addon and OrderAddonRefund.objects.filter(payment_id=payment_id).exists():
        repeat_ordinary = not needs_integrated_processing(order) and order.refund_records.count() in (0, 1)
        if not repeat_ordinary and not native_points:
            raise ValidationError('追加加购退款尚未开放')
    case_id = OrderAddonRefundProposal.objects.filter(pk=proposal_id, payment_id=payment_id).values_list('case_id', flat=True).first()
    order, case, payment = _locked(order_id, payment_id, case_id=case_id)
    from .precise_addon import is_precise_team_payment

    team_addon = is_precise_team_payment(payment)
    if native and (case.addon_payment_id != payment.pk or case.affected_segment_ids != [payment.intent.segment_id]):
        raise ValidationError('百分位加购须关联原付款及履约段售后')
    from .points_voluntary_handover_event import entry_matches
    from .points_third_addon_refund import active as third_refund_active
    third_active = third_refund_active(order, payment)
    paid_before = None
    from .points_transfer_followup_addon_version import refund_preflight_active
    if not third_active and (entry_matches(order, payment.pk) or refund_preflight_active(order, payment)):
        from .points_voluntary_paid_evidence import capture_before_locked
        paid_before = capture_before_locked(order, payment)
    from .models import OrderAddonFundingReleaseRun
    team_event = OrderAddonFundingReleaseRun.objects.filter(handover__payment__intent__order=order,
        points_handover_snapshot__kind='SAME_TEAM_V1').first()
    payment_team = OrderAddonFundingReleaseRun.objects.filter(handover__payment=payment,
        points_handover_snapshot__kind='SAME_TEAM_V1').exists()
    other_team_payment = bool(team_event and not payment_team)
    from .points_team_other_addon_refund import continuing_purchase
    if not third_active and other_team_payment and (order.refund_records.count() not in (0, 1, 2) or payment.handovers.exists()
            or (order.refund_records.exists() and payment.buyer_transaction.created_at >=
                order.refund_records.order_by('created_at', 'pk').first().created_at
                and not continuing_purchase(order, payment))):
        raise ValidationError('同单接替后其他加购的退款范围待核对')
    points_unaffected_paid = (needs_integrated_processing(order)
        and order.providers.filter(settled_at__isnull=False).exists()
        and not OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists())
    paid_followup_event = False
    if points_unaffected_paid:
        from .models import OrderPointsFollowupFundingRevision
        revision = OrderPointsFollowupFundingRevision.objects.filter(
            posting__points_refund__redemption__order=order, paid_person__isnull=False).first()
        if order.refund_records.count() == 2 and revision:
            shares = list(revision.posting.shares.select_related('assignment'))
            if (len(shares) != 1 or shares[0].assignment.settled_at
                    or revision.paid_person.segment.provider_account_id == shares[0].account_id):
                raise ValidationError('后续退款已付与未付陪玩范围待核对')
            assignment = shares[0].assignment
            paid_followup_event = True
        else:
            from .points_zero_followup import prepare_locked as prepare_unaffected_settlement
            _, assignment, _, _, _ = prepare_unaffected_settlement(order, case, addon_refund=True)
        from .addon_handover import current_responsibilities
        _, unpaid_responsibilities = current_responsibilities(payment, lock=True)
        if (case.affected_provider_account_ids != [assignment.provider_account_id]
                or not any(row['provider_id'] == assignment.provider_account_id and row['basis'] > 0
                           for row in unpaid_responsibilities)
                or (payment.handovers.exists() and not payment_team)
                or (not payment.handovers.exists() and payment.intent.provider_id != assignment.provider_account_id)):
            raise ValidationError('已结算陪玩不承担本次加购退款')
        from .models import PointsZeroFollowupTermination
        zero = PointsZeroFollowupTermination.objects.select_for_update().filter(order=order).first()
        if zero:
            from .points_zero_followup import verify_record_locked
            verify_record_locked(zero)
    first_transfer_handover = False
    returned = None
    if (needs_integrated_processing(order) and payment.handovers.exists()
            and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        from .models import OrderAddonHandover
        from .points_transfer_refund_access import first_handover_refund, single_post_refund_handover, post_refund_handover_history
        from .points_followup_handover_invalidation import other_pending_payment_id
        from .points_voluntary_handover_event import entry_matches
        from .points_transfer_followup_addon_version import refund_preflight_active
        from .points_third_addon_refund import active as third_refund_active
        from .points_returned_addon_refund import returned_handover
        transfers = list(OrderOriginalShareTransfer.objects.filter(
            previous_segment__attribution__order=order).order_by('pk'))
        returned = returned_handover(order, payment_id=payment.pk, transfers=transfers)
        other_pending = other_pending_payment_id(order, payment.pk)
        from .points_transfer_addon_liability import first_refund_active
        if first_refund_active(order, payment.pk):
            other_pending = frozenset(OrderAddonHandover.objects.filter(
                payment__intent__order=order, status='PENDING').values_list('payment_id', flat=True))
        first_handover = first_handover_refund(order, transfers)
        if not (first_handover or single_post_refund_handover(order, pending_payment_id=other_pending)
                or post_refund_handover_history(order, pending_payment_id=other_pending)
                or entry_matches(order, payment.pk) or refund_preflight_active(order, payment)
                or third_refund_active(order, payment) or returned):
            raise ValidationError('已接替加购的独立退款资金尚未接入')
        first_transfer_handover = (first_handover and len(transfers) == 1 and not order.refund_records.exists()
            and payment.handovers.filter(status='ACCEPTED', kind='STANDARD', previous__isnull=True,
                source_segment_id=transfers[0].previous_segment_id, target_segment_id=transfers[0].next_segment_id).exists())
        if first_transfer_handover:
            payments = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('buyer_transaction'))
            from .points_transfer_refund_access import same_seat_addon_payments, unaffected_addon_for_return
            first_transfer_handover = (len(payments) == 1
                or same_seat_addon_payments(order, payments, transfers[0])
                or unaffected_addon_for_return(order, payment, payments, transfers[0]))
    proposal = OrderAddonRefundProposal.objects.select_for_update().filter(
        pk=proposal_id, payment=payment, case=case).first()
    if (not proposal or proposal.status != 'ACCEPTED' or proposal.case_opened_at != case.created_at
            or proposal.case_request_id != case.client_request_id):
        raise ValidationError('退款方案尚未获得双方同意或售后已变化')
    if payment.coin_units_per_coin == COIN_HUNDREDTHS and proposal.created_at < case.created_at:
        raise ValidationError('原加购退款方案登记早于工单，待核对')
    from .precise_addon import pending_refund_deductions, uses_cash_deposit, uses_raw_deductions, verify_pending_plan
    precise_pending = verify_pending_plan(proposal)
    precise_cross = uses_raw_deductions(precise_pending)
    grouped_cross = precise_cross and precise_pending['version'] == 6
    mixed_precise = payment.coin_units_per_coin == COIN_HUNDREDTHS and (payment.intent.gift or payment.intent.compensation)
    precise_supplement = native_points or mixed_precise or grouped_cross
    precise_cash = precise_supplement and uses_cash_deposit(precise_pending)
    precise_shortfall = (precise_pending.get('wallet_or_deposit_deduction', precise_pending.get('wallet_deduction', 0))
                         if precise_supplement and precise_pending else 0)
    precise_wallet_due = precise_deposit_due = 0
    deduction_units = COIN_HUNDREDTHS if precise_cross else LEGACY_COIN_UNITS
    participants = list(proposal.participants.select_for_update().order_by('account_id'))
    if points_unaffected_paid and [person.account_id for person in participants] != [assignment.provider_account_id]:
        raise ValidationError('仅未结算的实际履约陪玩可以承担本次加购退款')
    decisions = list(proposal.decisions.select_for_update().values_list('account_id', 'role', 'accepted', 'decided_at'))
    if not participants or {row[:3] for row in decisions} != ({(payment.intent.buyer_id, 'BOSS', True)} |
            {(row.account_id, 'PROVIDER', True) for row in participants}):
        raise ValidationError('退款方案尚未获得双方同意或售后已变化')
    strict_precise = mixed_precise or precise_pending is not None
    if strict_precise:
        from .addon_refund import AddonRefundClockBehind
        from .precise_addon import verify_precise_refund_decisions

        observed_at = timezone.now()
        if proposal.accepted_at and observed_at < proposal.accepted_at:
            raise AddonRefundClockBehind()
        verify_precise_refund_decisions(proposal, decisions, before=observed_at)
    from .addon_refund import _participants
    saved = [{'account_id': row.account_id, 'basis': row.basis, 'burden': row.burden, 'excess_burden': row.excess_burden,
              'share_plan': row.share_plan} for row in participants]
    if saved != _participants(payment, case, proposal.amount, [row.account_id for row in participants]):
        raise ValidationError('加购履约份额已变化，请重新确认')
    ordinary_refunded_paid_snapshot = None
    if (production_addon and not needs_integrated_processing(order) and order.refund_records.count() == 1
            and order.providers.filter(settled_at__isnull=False).exists()
            and not OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        if case.addon_payment_id != payment.pk:
            raise ValidationError('已付后加购退款须使用该笔付款的售后记录')
        from .ordinary_refunded_addon_paid_revision import capture_locked
        ordinary_refunded_paid_snapshot = capture_locked(order, case, [row.account_id for row in participants])
    if (production_addon and (not 0 < proposal.amount <= payment.intent.amount or order.settled_at
            or (order.providers.filter(settled_at__isnull=False).exists()
                and not (team_addon or ordinary_refunded_paid_snapshot)))):
        raise ValidationError('当前加购退款范围尚未开放')
    ordinary_direct_paid_snapshot = None
    if (production_addon and not team_addon and not needs_integrated_processing(order) and not order.refund_records.exists()
            and not OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        from .ordinary_addon_paid_refund import capture_locked
        ordinary_direct_paid_snapshot = capture_locked(order, case, [row.account_id for row in participants])
    ordinary_paid_snapshot = None
    if (not needs_integrated_processing(order) and not order.refund_records.exists()
            and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        from .ordinary_transfer_capability import permits as ordinary_transfer_permits
        if ordinary_transfer_permits(order, allow_addon_refund=True, allow_addon_handover=True):
            from .ordinary_paid_addon_refund import capture_locked
            ordinary_paid_snapshot = capture_locked(order, case, [row.account_id for row in participants],
                                                    proposal_id=proposal.pk)
            if ordinary_paid_snapshot is not None and case.addon_payment_id != payment.pk:
                raise ValidationError('已付后加购退款须使用原加购售后记录')
    from .addon_refund_cross_plan import require_current
    require_current(proposal, participants)
    from .points_transfer_zero_addon_settlement import guard_unpaid_participants_locked
    guard_unpaid_participants_locked(payment, saved)
    if proposal.source_plan != _source_plan(payment, proposal.amount):
        raise ValidationError('退款来源已变化，请重新确认方案')
    if staff_addon and any(part['kind'] != 'PREPAID' for part in proposal.source_plan):
        raise ValidationError('客服双陪加购只支持原本金退款')
    from .addon_payment import verify_receipt
    verify_receipt(payment)

    # Each agreed participant first contributes their own unsettled earnings,
    # then their wallet, then their individually evidenced deposit.
    from .addon_handover import assert_no_pending_handover, current_responsibilities
    addons = list(OrderAddonPayment.objects.select_for_update().filter(
        intent__order=order).select_related('intent').order_by('pk'))
    if payment.coin_units_per_coin == COIN_HUNDREDTHS and len(addons) > 1 and not precise_cross:
        addons = [payment]
    addons.sort(key=lambda row: (row.pk != payment.pk, row.pk))
    if needs_integrated_processing(order) and order.refund_records.count() >= 3:
        from .points_third_addon_responsibilities import current as current_responsibilities
    responsibility = {} if precise_cross else {
        addon.pk: current_responsibilities(addon, lock=True)[1] for addon in addons}
    profiles = {profile.account_id: profile for profile in EscortProfile.objects.select_for_update()
                .filter(account_id__in=[row.account_id for row in participants]).order_by('account_id')}
    plans = []
    pending_handover_invalidations = {}
    ordinary_pending_invalidations = set()
    own_pending = payment.handovers.select_for_update().filter(status='PENDING').first()
    if own_pending:
        from .points_followup_handover_invalidation import permits_locked as permits_followup_invalidation
        from .ordinary_pending_handover_refund import permits as ordinary_pending_permits
        from .points_handover_refund_invalidation import permits_other_payment_locked as permits_team_invalidation
        from .points_third_handover_invalidation import permits_for_round_locked as permits_third_invalidation
        team_same_payment = (needs_integrated_processing(order)
            and permits_team_invalidation(order, payment.pk, allow_same_payment=True))
        if (not permits_followup_invalidation(order, own_pending, payment)
                and not ordinary_pending_permits(order, payment, own_pending) and not team_same_payment
                and not permits_third_invalidation(order, own_pending)):
            assert_no_pending_handover(payment)
        if ordinary_pending_permits(order, payment, own_pending):
            ordinary_pending_invalidations.add(own_pending.pk)
        pending_handover_invalidations[own_pending.pk] = own_pending
    zero_wallet_states = {}
    main_segment_parts = {}
    if precise_cross:
        by_payment = {row.pk: row for row in addons}
        raw_deductions = [(by_payment[payment_id], segment_id, amount)
                          for payment_id, segment_id, amount in precise_pending['addon_deductions']]
    for person in participants:
        if precise_shortfall or (funded_addon and precise_pending and not grouped_cross):
            from club_accounts.models import ClubAccount
            from .addon_main_segment_deduction import allocate_locked
            from .points_native_addon_refund import legacy_supplement

            profile = profiles.get(person.account_id)
            intent = payment.intent
            accounts = ClubAccount.objects.filter(pk=person.account_id, account_type='PROVIDER',
                                                   business_cycle=intent.segment.provider_business_cycle)
            if mixed_precise or grouped_cross:
                accounts = accounts.filter(is_active=True, license_membership_active=True)
            if (len(participants) != 1 or not profile or person.account_id != intent.provider_id
                    or person.burden != proposal.amount or profile.user_id != order.provider_id
                    or not accounts.exists()):
                raise ValidationError('加购退款陪玩及原履约周期待核对')
            seller = get_wallet(account_id=person.account_id, user_id=profile.user_id, for_update=True, create=False)
            if not seller or not seller.is_active or seller.coin_units_per_coin != COIN_HUNDREDTHS:
                raise ValidationError('陪玩可用钱包待核对')
            precise_wallet_due = min(seller.balance, precise_shortfall)
            precise_deposit_due = precise_shortfall - precise_wallet_due
            if precise_deposit_due:
                from wallet.refund_recovery_order import enabled as recovery_enabled
                if not precise_cash or not recovery_enabled():
                    raise ValidationError('陪玩可用店币不足，请补足后按原方案重试')
                if not precise_wallet_due:
                    zero_wallet_states[person.pk] = (seller.pk, person.account_id, intent.segment.provider_business_cycle,
                        seller.balance, seller.frozen_amount, seller.is_active)
            addon, main = pending_refund_deductions(payment, proposal.amount)
            deductions = raw_deductions if grouped_cross else [(payment, intent.segment_id, addon)] if addon else []
            if main:
                main_segment_parts[person.account_id] = ([(intent.segment_id, main)] if funded_addon
                                                         else allocate_locked(order, person.account_id, main))
                if main_segment_parts[person.account_id] != [(intent.segment_id, main)]:
                    raise ValidationError('加购退款的主单待结归属异常')
            legacy_wallet, legacy_deposit = legacy_supplement(proposal.amount, (addon, main),
                                                             precise_wallet_due, precise_deposit_due)
            plans.append((person, profile, seller, deductions, main, legacy_wallet, legacy_deposit))
            continue
        if precise_cross:
            profile = profiles.get(person.account_id)
            if not profile or person.account_id != payment.intent.provider_id or person.burden != proposal.amount:
                raise ValidationError('百分位跨加购原履约人待核对')
            main = pending_refund_deductions(payment, proposal.amount)[1] if grouped_cross else 0
            if main:
                main_segment_parts[person.account_id] = [(payment.intent.segment_id, main)]
            plans.append((person, profile, None, raw_deductions, main, 0, 0))
            continue
        outstanding, deductions = person.burden, []
        for addon in addons:
            grouped = {}
            for share in responsibility[addon.pk]:
                if (share['provider_id'] == person.account_id and (not returned
                        or (addon.pk == payment.pk and share['segment_id'] == returned.target_segment_id))):
                    grouped[share['segment_id']] = grouped.get(share['segment_id'], 0) + share['income']
            for segment_id, income in sorted(grouped.items()):
                if (OrderAddonSettlement.objects.filter(payment=addon, segment_id=segment_id).exists()
                        or OrderSegmentAddonSettlement.objects.filter(payment=addon, segment_id=segment_id).exists()):
                    continue
                take = min(outstanding, income)
                if take:
                    # Another add-on's unresolved handover matters only when
                    # this refund would actually consume its pending income.
                    # In that case its proposed split must settle first.
                    pending = addon.handovers.select_for_update().filter(status='PENDING').first()
                    if pending:
                        from .points_transfer_pending_handover_events import permits_other_refund
                        from .points_followup_handover_invalidation import permits_locked as permits_followup_invalidation
                        from .points_handover_refund_invalidation import permits_other_payment_locked as permits_team_invalidation
                        from .points_third_handover_invalidation import permits_for_round_locked as permits_third_invalidation
                        from .ordinary_pending_handover_refund import permits as ordinary_pending_permits
                        transfers = list(OrderOriginalShareTransfer.objects.filter(
                            previous_segment__attribution__order=order).select_related('previous_segment').order_by('pk'))
                        followup_allowed = permits_followup_invalidation(order, pending, payment)
                        ordinary_allowed = ordinary_pending_permits(order, payment, pending)
                        third_pending = third_active and permits_third_invalidation(order, pending)
                        if (pending.payment_id != payment.pk and segment_id != pending.source_segment_id
                                and not ordinary_allowed and not third_pending):
                            raise ValidationError('待确认接替的其他履约份额需先核对')
                        team_allowed = (needs_integrated_processing(order) and not transfers
                                        and permits_team_invalidation(order, payment.pk, allow_same_payment=True))
                        if (not ordinary_allowed and not team_allowed and not third_pending
                                and (not transfers or not (permits_other_refund(order, transfers, payment.pk)
                                                  or followup_allowed)
                                or (pending.payment_id == payment.pk and not followup_allowed))):
                            assert_no_pending_handover(addon)
                        if ordinary_allowed:
                            ordinary_pending_invalidations.add(pending.pk)
                        pending_handover_invalidations[pending.pk] = pending
                    deductions.append((addon, segment_id, take))
                    outstanding -= take
                if not outstanding:
                    break
            if not outstanding:
                break
        if returned and outstanding:
            raise ValidationError('转回段待结加购收益不足，不能扣减其他履约收益')
        main_pending = 0
        if outstanding:
            from .points_service_payment import needs_integrated_processing
            if not needs_integrated_processing(order):
                from .addon_main_segment_deduction import remaining_locked, allocate_locked
                available_segments = remaining_locked(order, person.account_id)
                main_pending = min(outstanding, sum(amount for _, amount in available_segments))
                main_segment_parts[person.account_id] = allocate_locked(order, person.account_id, main_pending)
                outstanding -= main_pending
            else:
                main_pending = None
        if outstanding and main_pending is None:
            from .models import OrderAddonRefundParticipant
            prior_rows = OrderAddonRefundParticipant.objects.filter(proposal__payment__intent__order=order,
                proposal__refund__isnull=False, account_id=person.account_id)
            from .points_service_payment import needs_integrated_processing
            transferred_after_refund = (needs_integrated_processing(order) and order.refund_records.exists()
                and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists())
            if needs_integrated_processing(order) and order.refund_records.exists() and not transferred_after_refund:
                from .models import PointsNegotiationPosting
                main_postings = list(PointsNegotiationPosting.objects.filter(
                    points_refund__redemption__order=order).order_by('created_at', 'pk'))
                if len(main_postings) == 2:
                    matches = [item for item in main_postings if item.shares.filter(account_id=person.account_id).exists()]
                    main_posting = matches[0] if len(matches) == 1 else None
                else:
                    main_posting = main_postings[0] if len(main_postings) == 1 else None
                if not main_posting:
                    raise ValidationError('积分主单退款凭证不存在或陪玩份额异常')
                # The retained share already includes add-on deductions before
                # the main refund; subtract only subsequent deductions here.
                prior_rows = prior_rows.filter(proposal__refund__created_at__gt=main_posting.created_at)
            elif (production_addon and order.refund_records.count() == 1 and order.addon_intents.count() >= 2
                    and not OrderOriginalShareTransfer.objects.filter(
                        previous_segment__attribution__order=order).exists()):
                from .models import NegotiationExecution
                main_refund = order.refund_records.order_by('created_at', 'pk').first()
                if NegotiationExecution.objects.filter(refund=main_refund, shares__account_id=person.account_id).exists():
                    # This person's retained amount already incorporates any
                    # add-on deductions preceding the main refund.
                    prior_rows = prior_rows.filter(proposal__refund__created_at__gt=main_refund.created_at)
            prior = sum(prior_rows.values_list('main_pending_deduction', flat=True))
            income = _main_pending_income(order, person.account_id)
            # remaining_locked has already deducted the verified per-segment
            # add-on history for this transferred order.
            available = income if transferred_after_refund else income - prior if income else 0
            if available < 0:
                raise ValidationError('主单待结算收益待核对')
            main_pending = min(outstanding, available)
            outstanding -= main_pending
            if main_pending:
                from .addon_main_segment_deduction import allocate_locked
                main_segment_parts[person.account_id] = allocate_locked(order, person.account_id, main_pending)
        if main_pending is None:
            main_pending = 0
        profile = profiles.get(person.account_id)
        if not profile:
            raise ValidationError('陪玩资料不存在')
        provider_wallet = get_wallet(account_id=person.account_id, user_id=profile.user_id, for_update=True, create=False)
        if outstanding and provider_wallet and provider_wallet.coin_units_per_coin != LEGACY_COIN_UNITS:
            raise ValidationError('加购退款的陪玩扣款单位待核对')
        available_wallet = provider_wallet.balance if provider_wallet and provider_wallet.is_active else 0
        wallet_deduction = min(outstanding, available_wallet)
        outstanding -= wallet_deduction
        deposit_deduction = min(outstanding, profile.deposit_paid)
        outstanding -= deposit_deduction
        if outstanding:
            raise ValidationError('陪玩待结算收益、钱包及押金不足，请先补足后退款')
        from .models import OrdinaryTransferFollowupRound
        from .points_third_addon_refund import active as third_refund_active
        ordinary_followup = (transferred_addon and not needs_integrated_processing(order)
            and OrdinaryTransferFollowupRound.objects.filter(order=order,
                execution__termination_processed_at__isnull=False).exists())
        if deposit_deduction and not wallet_deduction:
            requires_zero_wallet = ((production_addon and not needs_integrated_processing(order)
                and order.refund_records.count() in (0, 1)
                and (order.addon_intents.count() >= 2 or order.refund_records.count() == 1
                     or payment.handovers.filter(status='ACCEPTED').exists()))
                or ordinary_followup or third_refund_active(order, payment))
            has_zero_wallet = (provider_wallet and provider_wallet.is_active and provider_wallet.balance == 0
                and provider_wallet.account_id == person.account_id and provider_wallet.user_id == profile.user_id
                and profile.deposit_business_cycle and profile.deposit_business_cycle == profile.account.business_cycle)
            if requires_zero_wallet and not has_zero_wallet:
                raise ValidationError('退款时本人钱包或押金业务周期无法核对')
            # Same-seat return may need this evidence later. Cash deposits can exist without a wallet.
            if has_zero_wallet and (requires_zero_wallet or first_transfer_handover):
                zero_wallet_states[person.pk] = (provider_wallet.pk, person.account_id, profile.deposit_business_cycle,
                    provider_wallet.balance, provider_wallet.frozen_amount, provider_wallet.is_active)
        plans.append((person, profile, provider_wallet, deductions, main_pending, wallet_deduction, deposit_deduction))

    if permits(order, phase='refund', kind='addon'):
        from .points_third_addon_refund import active as third_refund_active
        from .models import OrderAddonFundingReleaseRun
        team_refund = (order.refund_records.count() <= 2 and not OrderOriginalShareTransfer.objects.filter(
            previous_segment__attribution__order=order).exists() and OrderAddonFundingReleaseRun.objects.filter(
            handover__payment=payment, points_handover_snapshot__kind='SAME_TEAM_V1').exists())
        from .points_voluntary_handover_event import entry_matches
        voluntary_refund = bool(entry_matches(order, payment.pk) and payment.handovers.filter(
            kind='VOLUNTARY', status='ACCEPTED').exists())
        from .points_transfer_refund_access import permits as transfer_permits
        from .points_transfer_followup_addon_version import refund_preflight_active
        followup_refund = bool(order.refund_records.count() == 2 and transfer_permits(order, phase='refund')
            and refund_preflight_active(order, payment)
            and OrderAddonFundingReleaseRun.objects.filter(handover__payment=payment,
                handover__status='ACCEPTED', points_followup_snapshot__kind='TRANSFER_FOLLOWUP_V1').exists())
        if (len(plans) != 1 and not (team_refund and len(plans) == 2) and not voluntary_refund
                and not followup_refund and not third_refund_active(order, payment)):
            raise ValidationError('积分加购退款仅支持一名受影响陪玩')
        if not third_active and other_team_payment and (len(plans) != 1 or plans[0][0].account_id != payment.intent.provider_id):
            raise ValidationError('其他加购退款须由实际履约人承担')
    if (production_addon or permits(order, phase='refund', kind='addon')) and any(
            deposit_deduction for _, _, _, _, _, _, deposit_deduction in plans):
        from wallet.refund_deposit import enabled as deposit_enabled
        from wallet.refund_recovery_order import enabled as recovery_enabled
        if not deposit_enabled() or not recovery_enabled():
            raise ValidationError('退款押金扣款或后续补差尚未启用')
    if (transferred_addon and (sum(person.burden for person in participants) != proposal.amount
            or order.addon_refunds.filter(rounding_surplus__gt=0).exists())):
        from .models import NegotiationExecution, OrderPointsFundingAllocation
        from django.db.models import Q
        before_main = not NegotiationExecution.objects.filter(Q(refund__order=order) | Q(zero_order=order),
            termination_processed_at__isnull=False).exists()
        has_funding = OrderPointsFundingAllocation.objects.filter(service_order=order).exists()
        if before_main and has_funding:
            from .models import OrderAddonFundingRelease
            allocations = OrderPointsFundingAllocation.objects.filter(service_order=order)
            releases = OrderAddonFundingRelease.objects.filter(allocation__in=allocations).select_related(
                'run__ordinary_transfer_revision')
            def supported_release(row):
                snapshot = row.run.ordinary_prestart_snapshot
                if isinstance(snapshot, dict) and snapshot.get('kind') in (
                        'ORDINARY_TRANSFER_PRE_MAIN_ADDON_V1', 'ORDINARY_TRANSFER_PRE_MAIN_PAYMENT_V1',
                        'ORDINARY_TRANSFER_PRE_MAIN_HANDOVER_V1'):
                    return True
                revision = row.run.ordinary_transfer_revision
                return bool(revision and revision.order_id == order.pk and revision.source_kind in
                            ('ZERO_AGREEMENT', 'ADDON_PAYMENT', 'ADDON_REFUND', 'ADDON_HANDOVER', 'TRANSFER'))
            from .ordinary_transfer_event_scope import transfers_at
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                transfers_at(order, timezone.now())
            except DjangoValidationError as exc:
                raise ValidationError('转单加购退款转单时序异常') from exc
            if (allocations.filter(receipt__usage_version__isnull=True).exists()
                    or any(not supported_release(row) for row in releases)):
                raise ValidationError('转单加购退款前的到账释放来源尚未接通')
        from .ordinary_transfer_addon_rounding import facts as verified_rounding
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            verified_rounding(order)
        except DjangoValidationError as exc:
            raise ValidationError('转单加购退款历史取整事实待核对') from exc
    from .addon_refund_cross_plan import require_ordinary_execution
    require_ordinary_execution(proposal, plans)
    from .addon_refund_share_allocation import build as build_share_allocations
    share_allocations = build_share_allocations(payment, participants,
        [(person, addon, segment_id, amount)
         for person, _, _, deductions, _, _, _ in plans for addon, segment_id, amount in deductions])
    if proposal.cross_pending_plan is not None:
        from .addon_refund_cross_plan import require_current
        require_current(proposal, participants)
    buyer = get_wallet(account_id=payment.intent.buyer_id, user_id=order.customer_id, for_update=True, create=False)
    if not buyer or not buyer.is_active:
        raise ValidationError('老板钱包不可用')
    if precise_cash:
        from .refunds import current_refund_staff

        operator = current_refund_staff(operator)
    buyer_units = buyer.coin_units_per_coin
    source_units = payment.coin_units_per_coin
    wallet_amount = convert_coin_units(proposal.amount, LEGACY_COIN_UNITS, buyer_units)
    if source_units == COIN_HUNDREDTHS:
        from .precise_addon import refundable
        expected = pending_refund_deductions(payment, proposal.amount)
        if len(plans) != 1 or not expected or not refundable(order, payment, case=case):
            raise ValidationError('百分位加购的待结承担待核对')
        person, _, _, deductions, main_pending, _, _ = plans[0]
        expected_addon, expected_main = expected
        original_deduction = [(payment.pk, payment.intent.segment_id, expected_addon)] if expected_addon else []
        if precise_cross:
            original_deduction = [tuple(line) for line in precise_pending['addon_deductions']]
        if (person.account_id != payment.intent.provider_id or person.burden != proposal.amount
                or [(addon.pk, segment_id, amount) for addon, segment_id, amount in deductions] != original_deduction
                or main_pending != expected_main):
            raise ValidationError('百分位加购的原履约待结承担待核对')
    from .models import OrderPointsFundingAllocation
    if (source_units > buyer_units or (buyer_units != LEGACY_COIN_UNITS and (
            not production_addon or transferred_addon or (needs_integrated_processing(order) and not native_points)
            or (order.required_provider_count != 1 and not (team_addon and precise_pending))
            or order.settled_at or order.refund_records.exists()
            or (source_units == LEGACY_COIN_UNITS and (proposal.amount != payment.intent.amount or payment.refund_records.exists()))
            or payment.handovers.exists()
            or usage_receipts or (not (funded_addon or staff_addon)
                                  and OrderPointsFundingAllocation.objects.filter(service_order=order).exists())
            or any((deposit_deduction and not precise_deposit_due) or (wallet_deduction and not precise_wallet_due)
                   for _, _, _, _, _, wallet_deduction, deposit_deduction in plans)
            or (source_units == LEGACY_COIN_UNITS and payment.allocations.exclude(kind='PREPAID').exists())
            or (not mixed_precise and any(part['kind'] != 'PREPAID' for part in proposal.source_plan))
            or buyer.pk != payment.buyer_transaction.wallet_id
            or buyer.balance + wallet_amount > coin_amount_limit(buyer_units)))):
        raise ValidationError('加购退款的本金或钱包单位待核对')
    from engagement.refunds import lock_refund_vip_operation
    vip_operation = lock_refund_vip_operation()
    allocations = {row.pk: row for row in payment.allocations.select_for_update().order_by('pk')}
    from engagement.funding_wallet import lock_refund_lots, restore_source_locked
    lots = lock_refund_lots(payment.intent.buyer_id, {row.lot_id for row in allocations.values()},
                            '原付款资金来源不存在')
    for part in proposal.source_plan:
        allocation = allocations[part['allocation_id']]
        lot, amount = lots[allocation.lot_id], part['amount_raw']
        if buyer_units != LEGACY_COIN_UNITS and lot.kind == PointFundingLot.Kind.RECHARGE and lot.gift_remaining is None:
            raise ValidationError('原充值批次赠送余额待核对')
        restore_source_locked(allocation, lot, amount, source_units, buyer_units)
    from .refunds import post_refund_locked
    buyer_tx = post_refund_locked(buyer, wallet_amount, buyer_units, order=None, operator=legacy_operator,
        operator_account=operator, remark=f'订单 {order.order_no} 加购退款')
    for person, profile, provider_wallet, deductions, main_pending, wallet_deduction, deposit_deduction in plans:
        provider_tx = None
        seller_debit = precise_wallet_due if precise_shortfall else wallet_deduction
        if seller_debit:
            debit_units = COIN_HUNDREDTHS if precise_wallet_due else LEGACY_COIN_UNITS
            provider_tx = post_refund_locked(provider_wallet, -seller_debit, debit_units, order=None,
                operator=legacy_operator, operator_account=operator, remark=f'订单 {order.order_no} 加购退款承担')
        if grouped_cross:
            person.addon_pending_deduction = proposal.amount - main_pending - wallet_deduction - deposit_deduction
        else:
            person.addon_pending_deduction = convert_coin_units(sum(row[2] for row in deductions),
                                                              deduction_units, LEGACY_COIN_UNITS)
        person.main_pending_deduction = main_pending
        person.wallet_deduction = wallet_deduction
        person.deposit_deduction = deposit_deduction
        person.provider_transaction = provider_tx
        person.save(update_fields=['addon_pending_deduction', 'main_pending_deduction', 'wallet_deduction',
                                   'deposit_deduction', 'provider_transaction'])
    refund = OrderAddonRefund.objects.create(order=order, payment=payment, proposal=proposal,
        operator=operator, legacy_operator=legacy_operator, amount=proposal.amount,
        addon_pending_deduction=sum(row.addon_pending_deduction for row in participants),
        main_pending_deduction=sum(row.main_pending_deduction for row in participants),
        wallet_deduction=sum(row.wallet_deduction for row in participants),
        deposit_deduction=sum(row.deposit_deduction for row in participants),
        rounding_surplus=sum(row.burden for row in participants) - proposal.amount,
        buyer_transaction=buyer_tx, buyer_coin_units_per_coin=buyer_units,
        provider_transaction=participants[0].provider_transaction if len(participants) == 1 else None)
    if zero_wallet_states:
        from .models import AddonRefundZeroWalletEvidence, AddonRefundParticipantZeroWalletEvidence
        if len(participants) == 1:
            wallet_id, account_id, cycle, balance, frozen, active = zero_wallet_states[participants[0].pk]
            AddonRefundZeroWalletEvidence.objects.create(refund=refund, wallet_id=wallet_id, account_id=account_id,
                business_cycle=cycle, balance=balance, frozen_amount=frozen, is_active=active)
        else:
            for person in participants:
                if person.pk not in zero_wallet_states:
                    continue
                wallet_id, account_id, cycle, balance, frozen, active = zero_wallet_states[person.pk]
                AddonRefundParticipantZeroWalletEvidence.objects.create(refund=refund, participant=person,
                    wallet_id=wallet_id, account_id=account_id, business_cycle=cycle, balance=balance,
                    frozen_amount=frozen, is_active=active)
    OrderAddonRefundEarningDeduction.objects.bulk_create([
        OrderAddonRefundEarningDeduction(refund=refund, payment=addon, participant=person,
                                         segment_id=segment_id, amount=amount, coin_units_per_coin=deduction_units)
        for person, _, _, deductions, _, _, _ in plans for addon, segment_id, amount in deductions])
    from .models import OrderAddonRefundShareAllocation
    OrderAddonRefundShareAllocation.objects.bulk_create([
        OrderAddonRefundShareAllocation(refund=refund, payment_id=addon_id, participant_id=person_id,
            share_id=share_id, refund_basis=basis, earning_deduction=income)
        for addon_id, person_id, share_id, basis, income in share_allocations])
    from .addon_refund_share_allocation import verify as verify_share_allocations
    verify_share_allocations(refund)
    if pending_handover_invalidations:
        from .models import PointsHandoverRefundInvalidation
        from django.core.exceptions import ValidationError as DjangoValidationError
        for pending in pending_handover_invalidations.values():
            if ((production_addon or transferred_addon) and not needs_integrated_processing(order)
                    and pending.pk in ordinary_pending_invalidations):
                from .ordinary_pending_handover_refund import capture
                from .points_handover_refund_invalidation import digest
            elif (needs_integrated_processing(order) and order.refund_records.count() >= 3
                  and pending.kind == 'STANDARD'):
                from .points_third_handover_invalidation import capture, digest
            elif (pending.kind == 'VOLUNTARY' or order.refund_records.count() == 2
                  or (needs_integrated_processing(order) and order.refund_records.count() == 1
                      and OrderOriginalShareTransfer.objects.filter(
                          previous_segment__attribution__order=order).exists())):
                from .points_followup_handover_invalidation import capture, digest
            else:
                from .points_handover_refund_invalidation import capture, digest
            pending.status = 'SUPERSEDED'
            pending.save(update_fields=['status'])
            from site_messages.addon_handover_proposal_notice import refresh_delivered
            refresh_delivered(pending)
            try:
                frozen = capture(pending, refund)
            except DjangoValidationError as exc:
                raise ValidationError('退款导致接替失效的实际责任待核对') from exc
            PointsHandoverRefundInvalidation.objects.create(handover=pending, refund=refund,
                snapshot=frozen, evidence_hash=digest(frozen))
    from .models import OrderAddonRefundMainSegmentDeduction
    OrderAddonRefundMainSegmentDeduction.objects.bulk_create([
        OrderAddonRefundMainSegmentDeduction(participant=person, segment_id=segment_id, amount=amount)
        for person, _, _, _, _, _, _ in plans
        for segment_id, amount in main_segment_parts.get(person.account_id, [])])
    if transferred_addon and not needs_integrated_processing(order):
        from .addon_refund_cross_plan import invalidate_changed_ordinary
        changed_payments = {refund.payment_id} | set(refund.earning_deductions.values_list('payment_id', flat=True))
        invalidate_changed_ordinary(order, changed_payments=changed_payments,
            changed_accounts={person.account_id for person in participants}, event_kind='ADDON_REFUND',
            event_id=refund.pk, actor=operator, legacy_actor=legacy_operator)
    from contextlib import nullcontext
    from .ordinary_refunded_team_handover import posting_refund
    scope = posting_refund(refund) if production_addon and not needs_integrated_processing(order) else nullcontext()
    with scope:
        for person, profile, _, _, _, _, deposit_deduction in plans:
            actual_deposit = precise_deposit_due if precise_shortfall else deposit_deduction
            if actual_deposit:
                from wallet.refund_deposit import charge_refund_deposit
                try:
                    charge_refund_deposit(refund=refund, profile=profile, amount=actual_deposit,
                                          operator=legacy_operator, operator_account=operator,
                                          units=COIN_HUNDREDTHS if precise_deposit_due else LEGACY_COIN_UNITS)
                except ValueError as exc:
                    raise ValidationError(str(exc)) from exc
    from .addon_consumption import reverse_addon_consumption
    reverse_addon_consumption(refund, vip_operation=vip_operation)
    from .negotiation_zero import ordinary_funding_enabled
    if ordinary_funding_enabled(order) or strict_precise:
        # The receipt-local RELEASE verifier runs inside this transaction.
        # Persist its real staff audit before that verifier, so rollback still
        # removes both the audit and the refund together on failure.
        from console.models import AdminAuditLog
        AdminAuditLog.objects.create(operator=legacy_operator, operator_account=operator,
            operator_name=(operator.nickname or operator.username)[:150], method='POST',
            path=f'/api/admin/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/{proposal.pk}/execute/',
            resource='addon-refund', object_id=str(refund.pk),
            request_body={'order_id': order.pk, 'payment_id': payment.pk, 'proposal_id': proposal.pk,
                          'amount': refund.amount,
                          **({'buyer_transaction_id': buyer_tx.pk, 'coin_units_per_coin': buyer_units}
                             if strict_precise else {}),
                          **({'precise_pending_plan': precise_pending} if precise_pending else {})}, status_code=200)
    from .addon_funding_release import record_addon_funding_release
    from .ordinary_post_refund_transfer import refresh_for_event
    from .models import OrdinaryTransferFollowupRound
    ordinary_followup_refund = (not needs_integrated_processing(order) and transferred_addon
        and OrdinaryTransferFollowupRound.objects.filter(order=order,
            execution__termination_processed_at__lt=refund.created_at).exists())
    from .points_funding_evidence import ordinary_addon_refund_read_scope
    if ordinary_direct_paid_snapshot is not None:
        from .ordinary_addon_paid_refund import posting_scope as ordinary_paid_posting_scope
        paid_scope = ordinary_paid_posting_scope(refund, ordinary_direct_paid_snapshot)
    elif ordinary_refunded_paid_snapshot is not None:
        from .ordinary_refunded_addon_paid_revision import posting_scope as ordinary_refunded_paid_scope
        paid_scope = ordinary_refunded_paid_scope(refund, ordinary_refunded_paid_snapshot)
    else:
        paid_scope = nullcontext()
    with ordinary_addon_refund_read_scope(order.pk, refund.pk), paid_scope:
        if ordinary_followup_refund:
            record_addon_funding_release(order, refund)
        elif not refresh_for_event(order, source_kind='ADDON_REFUND', source_id=refund.pk):
            record_addon_funding_release(order, refund)
        if ordinary_direct_paid_snapshot is not None:
            from .ordinary_addon_paid_refund import record_locked as record_direct_paid
            paid_record = record_direct_paid(refund, ordinary_direct_paid_snapshot)
            from .addon_funding_release import verify_run as verify_funding_run
            from .ordinary_addon_paid_receipt import verify_run as verify_paid_run
            verify_funding_run(paid_record.run, _skip_usage=True)
            verify_paid_run(paid_record.run)
        if ordinary_refunded_paid_snapshot is not None:
            from .models import OrderAddonFundingReleaseRun, OrderPointsFundingAllocation
            from .ordinary_refunded_addon_paid_revision import record_posting_locked, advance_locked
            run = OrderAddonFundingReleaseRun.objects.get(refund=refund)
            revision = record_posting_locked(order, refund, run, ordinary_refunded_paid_snapshot)
            from .ordinary_after_main_addon_receipt import verified_release
            receipt_id = OrderPointsFundingAllocation.objects.filter(
                pk__in=[item[0] for item in run.allocation_snapshot]).order_by('receipt_id').values_list(
                    'receipt_id', flat=True).first()
            if getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is not True:
                verified_release(run, None, order_locked=True)
            else:
                verified_release(run, receipt_id)
            from .ordinary_refunded_addon_paid_receipt import verify as verify_refunded_paid
            verify_refunded_paid(run)
            advance_locked(order, revision)
    if third_active:
        from .addon_refund_cross_plan import invalidate_changed_third
        invalidate_changed_third(order, refund, actor=operator, legacy_actor=legacy_operator)
    if (needs_integrated_processing(order) and order.refund_records.count() == 1
            and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        from .points_transfer_addon_liability import record_locked as record_liability
        record_liability(order, refund)
        from .points_transfer_addon_liability import first_refund_active
        if first_refund_active(order, payment.pk):
            from .models import PointsHandoverRefundInvalidation
            from .points_followup_handover_invalidation import verify as verify_invalidation
            records = list(PointsHandoverRefundInvalidation.objects.filter(refund=refund,
                snapshot__kind='TRANSFER_FIRST_INVALIDATION_V1').select_related(
                    'handover__payment__intent', 'refund__payment__intent').order_by('pk'))
            if {row.handover_id for row in records} != set(pending_handover_invalidations):
                raise ValidationError('本次退款缺少待接替方案失效记录')
            for record in records:
                verify_invalidation(record)
    if (needs_integrated_processing(order) and order.refund_records.count() == 2
            and refund_preflight_active(order, payment)):
        from .models import OrderPointsTransferFollowupFundingRevision, PointsHandoverRefundInvalidation
        from .points_transfer_addon_liability import record_locked as record_liability
        from .points_followup_handover_invalidation import verify as verify_invalidation
        followup = OrderPointsTransferFollowupFundingRevision.objects.filter(
            posting__points_refund__redemption__order=order).first()
        frozen = followup.pending_handover_snapshot if followup else None
        preserved = {item.get('handover_id') for item in frozen if isinstance(item, dict)} if isinstance(frozen, list) else set()
        affected = preserved.intersection(pending_handover_invalidations)
        repeated = [item for item in frozen if isinstance(item, dict) and item.get('payment_id') == payment.pk
                    and item.get('handover_id') not in pending_handover_invalidations
                    and PointsHandoverRefundInvalidation.objects.filter(
                        handover_id=item.get('handover_id'), handover__payment=payment,
                        refund__payment=payment, refund__created_at__lt=refund.created_at).exists()] \
                    if isinstance(frozen, list) else []
        if affected or repeated:
            liabilities = record_liability(order, refund)
            by_payment = {item.payment_id: item for item in liabilities}
            for handover_id in affected:
                pending = pending_handover_invalidations[handover_id]
                record = PointsHandoverRefundInvalidation.objects.filter(handover_id=handover_id,
                    refund=refund).select_related('handover__payment__intent', 'refund__payment__intent').first()
                if not record or pending.payment_id not in by_payment:
                    raise ValidationError('二次退款后的接替失效缺少真实责任版本')
                verify_invalidation(record)
            for item in repeated:
                liability = by_payment.get(payment.pk)
                prior = PointsHandoverRefundInvalidation.objects.filter(handover_id=item['handover_id'],
                    refund__payment=payment, refund__created_at__lt=refund.created_at).select_related(
                        'handover__payment__intent', 'refund__payment__intent').first()
                if not liability or liability.transfer_revision_id != item.get('transfer_revision_id') or not prior:
                    raise ValidationError('再次退款缺少原待交责任和失效事实')
                verify_invalidation(prior)
                for pending in pending_handover_invalidations.values():
                    if pending.payment_id != payment.pk:
                        continue
                    current = PointsHandoverRefundInvalidation.objects.filter(handover=pending, refund=refund).select_related(
                        'handover__payment__intent', 'refund__payment__intent').first()
                    if not current:
                        raise ValidationError('再次退款缺少当前接替方案失效事实')
                    verify_invalidation(current)
    if ordinary_paid_snapshot is not None:
        from .ordinary_paid_addon_refund import record_locked as record_ordinary_paid, advance_locked
        paid_evidence = record_ordinary_paid(refund, ordinary_paid_snapshot)
        advance_locked(order, paid_evidence)
    if paid_before is not None:
        from .points_voluntary_paid_evidence import record_locked
        paid_evidence = record_locked(refund, paid_before)
        if (paid_evidence and order.status == order.Status.IN_SERVICE
                and refund_preflight_active(order, payment)):
            from .points_followup_paid_handover import transition_refund_in_service_locked
            transition_refund_in_service_locked(order, paid_evidence)
    if needs_integrated_processing(order) and OrderOriginalShareTransfer.objects.filter(
            previous_segment__attribution__order=order).exists():
        from .points_transfer_zero_addon_settlement import advance_after_refund_locked
        advance_after_refund_locked(order)
    if points_unaffected_paid and not paid_followup_event:
        from .points_zero_followup import reconcile_unaffected_settlement_locked
        reconcile_unaffected_settlement_locked(order)
    if needs_integrated_processing(order) and order.refund_records.count() < 3 and payment.handovers.exists():
        from .models import OrderPointsFundingAllocation
        from django.db.models import Q
        if not OrderPointsFundingAllocation.objects.filter(
                Q(redemption__order=order) | Q(service_order=order)).exists():
            from .points_addon_handover_refund_facts import funding_facts, post_followup_facts
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                if order.refund_records.count() == 2:
                    if OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists():
                        funding_facts(refund, receipt_id=None)
                    else:
                        post_followup_facts(refund, receipt_id=None)
                else:
                    funding_facts(refund, receipt_id=None)
            except DjangoValidationError as exc:
                raise ValidationError('无到账加购退款资金事实待核对') from exc
    if source_units == COIN_HUNDREDTHS:
        verify_precise_execution(refund)
    from site_messages.addon_refund_notice import record_all as record_refund_notices
    record_refund_notices(refund)
    if order.settled_at:
        from .platform_service_fee_refunds import record_after_refund
        record_after_refund(refund)
    from wallet.notifier import notify_wallet_update
    from .notifier import notify_order_update
    transaction.on_commit(lambda: notify_wallet_update(buyer))
    for person, _, provider_wallet, _, _, _, _ in plans:
        if person.provider_transaction_id:
            transaction.on_commit(lambda wallet=provider_wallet: notify_wallet_update(wallet))
    transaction.on_commit(lambda: notify_order_update(order))
    return refund
