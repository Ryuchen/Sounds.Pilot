"""Proof for ordinary two-seat add-on handovers around a main refund."""
from contextlib import contextmanager
from contextvars import ContextVar
from django.core.exceptions import ValidationError

from . import addon_handover_evidence as handover_facts

_accepting = ContextVar('ordinary_team_handover_accepting', default=None)
_posting_refund = ContextVar('ordinary_team_posting_refund', default=None)


@contextmanager
def accepting(handover):
    token = _accepting.set(handover.pk)
    try:
        yield
    finally:
        _accepting.reset(token)


@contextmanager
def posting_refund(refund):
    token = _posting_refund.set((refund.pk, refund.order_id))
    try:
        yield
    finally:
        _posting_refund.reset(token)


def is_posting_refund(refund):
    return _posting_refund.get() == (refund.pk, refund.order_id)


def legacy_return_pair(order, payment, refund_at, *, allow_pending=False):
    from wallet.money import LEGACY_COIN_UNITS
    from .models import OrderAddonPayment

    if (not refund_at or payment.intent.order_id != order.pk or payment.coin_units_per_coin != LEGACY_COIN_UNITS
            or order.addon_refunds.exists()):
        return ()
    pair = tuple(payment.handovers.order_by('version')[:3])
    if len(pair) != 2:
        return ()
    first, last = pair
    last_accepted = last.status == 'ACCEPTED' and last.accepted_at is not None
    last_pending = allow_pending and last.status == 'PENDING' and last.accepted_at is None
    if (first.version != 1 or last.version != 2 or first.previous_id or last.previous_id != first.pk
            or any(row.kind != 'STANDARD' or row.request_coin_units_per_coin not in (None, LEGACY_COIN_UNITS)
                   for row in pair)
            or first.status != 'ACCEPTED' or not first.accepted_at or not first.created_at
            or not last.created_at or not first.created_at <= first.accepted_at < refund_at < last.created_at
            or first.source_segment_id != last.target_segment_id or first.target_segment_id != last.source_segment_id
            or not (last_accepted or last_pending)):
        return ()
    siblings = list(OrderAddonPayment.objects.filter(intent__order=order).exclude(pk=payment.pk)
                    .select_related('intent', 'buyer_transaction')[:2])
    if siblings:
        sibling = siblings[0]
        debit = sibling.buyer_transaction
        if (len(siblings) != 1 or sibling.intent.segment_id != first.source_segment_id
                or sibling.intent.provider_id != payment.intent.provider_id
                or sibling.intent.buyer_id != payment.intent.buyer_id
                or {sibling.coin_units_per_coin, debit.coin_units_per_coin} != {LEGACY_COIN_UNITS}
                or debit.wallet_id != payment.buyer_transaction.wallet_id
                or not (sibling.paid_at == debit.created_at < first.created_at)
                or sibling.handovers.exists()):
            return ()
    return pair


def verify_legacy_vote(order, payment, handover, refund_id, *, verify_completion=False):
    """Verify an accepted ordinary handover against its original refund and funding."""
    from wallet.money import LEGACY_COIN_UNITS
    from .addon_payment import _verify_intent, verify_receipt
    from .models import NegotiationExecution, OrderAddonFundingReleaseRun, OrderAddonHandover, OrderAddonPayment
    from .negotiation_execution import verify_execution
    from .ordinary_refund_receipt_evidence import verify_legacy_addon_refund_origin

    execution = NegotiationExecution.objects.filter(refund_id=refund_id, refund__order=order,
        proposal__precise_basis__isnull=True).first()
    if (not execution or payment.coin_units_per_coin != LEGACY_COIN_UNITS
            or handover.payment_id != payment.pk or not handover.accepted_at):
        raise ValidationError('原普通加购接替的主退或金额单位待核对')
    if handover.previous_id or handover.created_at <= execution.refund.created_at:
        pair = legacy_return_pair(order, payment, execution.refund.created_at, allow_pending=not verify_completion)
        if handover not in pair:
            raise ValidationError('原加购两次接替的付款及先后关系待核对')
        from .ordinary_refunded_addon_settlement import verify_returned_handover_cutover
        from .ordinary_team_pre_main_handover import verify as verify_pre_main

        first, last = pair
        allocations = verify_legacy_addon_refund_origin(order, payment, execution, before=last.created_at)
        sibling = (OrderAddonPayment.objects.filter(intent__order=order).exclude(pk=payment.pk)
                   .select_related('intent', 'buyer_transaction').first())
        if sibling:
            _verify_intent(sibling.intent, order)
            verify_receipt(sibling)
        verify_execution(execution)
        verify_pre_main(first)
        _verify_legacy_release(first, allocations, refund_at=execution.refund.created_at)
        if last.status == 'ACCEPTED':
            verify(last)
            _verify_legacy_release(last, allocations)
        else:
            if OrderAddonFundingReleaseRun.objects.filter(handover=last).exists():
                raise ValidationError('待签加购接替已出现补资释放')
            verify_creation_audit(last)
        if not verify_completion:
            verify_returned_handover_cutover(order, execution, pair)
        return
    allocations = verify_legacy_addon_refund_origin(order, payment, execution, before=handover.created_at)
    verify_execution(execution)
    verify(handover)
    others = list(OrderAddonPayment.objects.filter(intent__order=order).exclude(pk=payment.pk)
                  .select_related('intent', 'buyer_transaction')[:2])
    if others:
        sibling = others[0]
        debit = sibling.buyer_transaction
        sibling_handovers = list(sibling.handovers.filter(status__in=('PENDING', 'ACCEPTED'))[:2])
        if (len(others) != 1 or order.addon_refunds.exists()
                or sibling.intent.segment_id != handover.source_segment_id
                or {sibling.coin_units_per_coin, debit.coin_units_per_coin} != {LEGACY_COIN_UNITS}
                or debit.wallet_id != payment.buyer_transaction.wallet_id
                or not (sibling.paid_at == debit.created_at < execution.customer_transaction.created_at)):
            raise ValidationError('同单另一笔加购的原付款或履约归属待核对')
        _verify_intent(sibling.intent, order)
        if sibling_handovers:
            if (len(sibling_handovers) != 1 or any(row.kind != OrderAddonHandover.Kind.STANDARD or row.version != 1 or row.previous_id
                    for row in [handover, *sibling_handovers])):
                raise ValidationError('同单两笔加购的首次接替凭证待核对')
            sibling_handover = sibling_handovers[0]
            if sibling_handover.status == 'PENDING':
                if (verify_completion or sibling_handover.accepted_at
                        or OrderAddonFundingReleaseRun.objects.filter(handover=sibling_handover).exists()):
                    raise ValidationError('同单另一笔加购的接替仍待核对')
                verify_receipt(sibling)
                verify_creation_audit(sibling_handover)
            else:
                verify(sibling_handover)
                _verify_legacy_release(sibling_handover, allocations)
        else:
            verify_receipt(sibling)
            if verify_completion or sibling.settlements.filter(segment_id=sibling.intent.segment_id).exists():
                from .addon_completion import verify_accepted

                verify_accepted(order, sibling, execution, {'segment_id': sibling.intent.segment_id,
                                                           'provider_id': sibling.intent.provider_id})
    _verify_legacy_release(handover, allocations)


def _verify_legacy_release(handover, allocations, *, refund_at=None):
    from .models import OrderAddonFundingReleaseRun
    from .ordinary_refund_addon_payment_release import HANDOVER_KIND, verify as verify_run

    before_handover = any(row.created_at <= handover.accepted_at for row in allocations)
    run = OrderAddonFundingReleaseRun.objects.filter(handover=handover).first()
    if bool(run) != before_handover:
        raise ValidationError('原普通加购接替的补资记录待核对')
    if run:
        if refund_at:
            from .addon_funding_release import verify_run as verify_pre_main_run

            if (not run.ordinary_prestart_snapshot or not run.ordinary_prestart_hash
                    or not handover.accepted_at < run.created_at < refund_at):
                raise ValidationError('主退前的原加购接替补资凭证待核对')
            verify_pre_main_run(run)
            return
        snapshot = run.ordinary_refund_snapshot
        if (not isinstance(snapshot, dict) or snapshot.get('kind') != HANDOVER_KIND
                or run.created_at <= handover.accepted_at):
            raise ValidationError('原普通加购接替的资金版本待核对')
        verify_run(run)


def verify_creation_audit(handover, *, hundredths_only=False):
    from wallet.money import COIN_HUNDREDTHS

    audits = handover_facts.audits(handover.payment, handover)
    if (hundredths_only and handover.request_coin_units_per_coin != COIN_HUNDREDTHS
            and not any(isinstance(row.request_body, dict) and 'coin_units_per_coin' in row.request_body for row in audits)):
        return
    if (len(audits) != 1 or audits[0].operator_account_id != handover.created_by_id
            or audits[0].request_body != handover_facts.creation_audit_body(handover)):
        raise ValidationError('加购接替审计异常')


def verify(handover):
    from .verification_cache import verification_scope
    key = ('team_handover_verify', handover.pk)
    with verification_scope() as vrun:
        if vrun is not None and vrun.active() and handover._state.db == vrun.alias and key in vrun.cache:
            return vrun.cache[key]
        result = _verify_handover_obj(handover)
        if vrun is not None and vrun.active() and handover._state.db == vrun.alias:
            vrun.cache[key] = result
        return result


def _verify_handover_obj(handover):
    if handover.previous_id:
        from .ordinary_team_later_handover import verify as verify_later
        return verify_later(handover)
    from .addon_payment import verify_receipt
    from .addon_intents import _commission
    from .addon_offers import AddonSelectionError
    from .models import NegotiationExecution, OrderAddonFundingReleaseRun
    from .ordinary_refund_receipt_evidence import verified_shares

    payment, order = handover.payment, handover.payment.intent.order
    verify_receipt(payment)
    executions = list(NegotiationExecution.objects.filter(refund__order=order,
        refund__created_at__lt=handover.created_at).select_related('refund__order').order_by('pk')[:2])
    if not executions:
        from .negotiation_zero import marked_execution_id
        zero_id = marked_execution_id(order)
        if zero_id:
            executions = list(NegotiationExecution.objects.filter(pk=zero_id, zero_order=order,
                termination_processed_at__lt=handover.created_at).select_related('zero_order', 'proposal'))
    if (len(executions) != 1 or not handover.accepted_at or handover.status != 'ACCEPTED'
            or not executions[0].termination_processed_at
            or executions[0].termination_processed_at > handover.created_at
            or payment.buyer_transaction.created_at >= handover.created_at
            or handover.previous_id
            or order.providers.filter(settled_at__lte=handover.accepted_at).exists()):
        raise ValidationError('协商退款后加购接替时序或补资范围异常')
    if handover.version != 1:
        from .ordinary_pending_handover_refund import verify_retry
        if (payment.handovers.filter(version__lt=handover.version, status='ACCEPTED').exists()
                or not verify_retry(payment, before_version=handover.version, before=handover.created_at)):
            raise ValidationError('此前失效的加购接替凭证异常')
    first = executions[0]
    if first.zero_order_id and not first.refund_id:
        from .ordinary_zero_followup_evidence import verified_first
        shares = verified_first(first, boundary=handover.created_at)
        main_at = first.termination_processed_at
    else:
        shares = verified_shares(first)
        main_at = first.refund.created_at
    prior = list(order.addon_refunds.filter(created_at__lte=handover.accepted_at).order_by('created_at', 'pk'))
    if prior:
        before_main = [item for item in prior if item.created_at < main_at]
        after_main = [item for item in prior if item.created_at > main_at]
        if len(before_main) + len(after_main) != len(prior):
            raise ValidationError('接替前退款事件时序异常')
        for item in before_main:
            previous_run = OrderAddonFundingReleaseRun.objects.filter(refund=item).first()
            if (previous_run and (not previous_run.ordinary_prestart_snapshot or not previous_run.ordinary_prestart_hash)):
                raise ValidationError('接替前加购退款释放来源尚未接通')
        if before_main:
            from .ordinary_multi_prior_addon_facts import verify as verify_prior
            verify_prior(order, executions[0].created_at)
        from .ordinary_addon_after_main_release import _digest
        for item in after_main:
            previous_run = OrderAddonFundingReleaseRun.objects.filter(refund=item).first()
            # A refund already completed before this proposal does not need
            # an invalidation of a proposal that did not yet exist.  Its real
            # funding version and posted participant evidence are replayed by
            # the subsequent funding plan under the order and receipt locks.
            if (item.created_at >= handover.created_at
                    or not previous_run or previous_run.created_at >= handover.created_at
                    or not isinstance(previous_run.ordinary_refund_snapshot, dict)
                    or previous_run.ordinary_refund_snapshot.get('kind') != 'ordinary_addon_after_main_refund_v1'
                    or previous_run.ordinary_refund_hash != _digest(previous_run, previous_run.ordinary_refund_snapshot)):
                raise ValidationError('接替前追加退款资金版本异常')
    basis_before = payment.intent.amount - sum(item.amount for item in prior if item.payment_id == payment.pk)
    income_before = payment.provider_income - sum(payment.refund_earning_deductions.filter(
        refund__created_at__lt=handover.accepted_at).values_list('amount', flat=True))
    source, target = handover.source_segment, handover.target_segment
    if (len(shares) != 1 or shares[0].account_id != source.provider_account_id
            or source.pk != payment.intent.segment_id or source.attribution.order_id != order.pk
            or target.attribution.order_id != order.pk or source.provider_account_id == target.provider_account_id
            or not source.started_at or not target.started_at or target.started_at > handover.created_at
            or (target.released_at and target.released_at < handover.accepted_at)
            or basis_before <= 0 or income_before < 0 or handover.source_basis_before != basis_before
            or handover.retained_basis + handover.transferred_basis != basis_before
            or not handover.transferred_basis or not handover.remaining_work
            or (handover.retained_basis and not handover.completed_work)):
        raise ValidationError('加购接替履约或收益份额异常')
    if not handover_facts.approvals(payment, handover):
        raise ValidationError('加购接替三方确认异常')
    try:
        target_commission = _commission(target, allow_refund_review=True, lock=False)
    except AddonSelectionError as exc:
        raise ValidationError('加购接替抽成快照异常') from exc
    initial = handover_facts.initial_share(payment, basis_before, income_before)
    expected = handover_facts.split(handover, initial, target_commission)
    rows = list(handover.shares.order_by('position'))
    if not handover_facts.matches(rows, expected):
        raise ValidationError('加购接替逐段收益异常')
    verify_creation_audit(handover)
    return handover


def verified_handovers(order, *, main_at=None):
    from .verification_cache import verification_scope
    key = ('verified_handovers_bool', order.pk, main_at)
    with verification_scope() as vrun:
        if vrun is not None and vrun.active() and order._state.db == vrun.alias and key in vrun.cache:
            return vrun.cache[key]
        result = _verified_handovers_bool(order, main_at=main_at)
        if vrun is not None and vrun.active() and order._state.db == vrun.alias:
            vrun.cache[key] = result
        return result


def _verified_handovers_bool(order, *, main_at=None):
    from django.db.models import Exists, OuterRef
    from rest_framework.exceptions import ValidationError as RestValidationError
    from .models import OrderAddonHandover, OrderPointsFundingAllocation
    from .ordinary_team_pre_main_handover import verify as verify_pre_main

    funding = OrderPointsFundingAllocation.objects.filter(service_order=order, created_at__lte=OuterRef('accepted_at'))
    handovers = OrderAddonHandover.objects.filter(payment__intent__order=order, status='ACCEPTED').annotate(
        was_funded=Exists(funding)).select_related(
        'payment__intent__order', 'source_segment__attribution', 'target_segment__attribution', 'funding_release_run')
    try:
        for handover in handovers:
            if not handover.accepted_at:
                return False
            pre_main = main_at is None or handover.accepted_at < main_at
            if pre_main:
                verify_pre_main(handover)
            else:
                verify(handover)
            if not handover.was_funded or _accepting.get() == handover.pk:
                continue
            run = getattr(handover, 'funding_release_run', None)
            if pre_main:
                from .addon_funding_release import verify_run
                if not run or not run.ordinary_prestart_snapshot or not run.ordinary_prestart_hash:
                    return False
                verify_run(run)
            else:
                from .ordinary_refund_addon_payment_release import HANDOVER_KIND, verify as verify_refund_run
                if (not run or not isinstance(run.ordinary_refund_snapshot, dict)
                        or run.ordinary_refund_snapshot.get('kind') != HANDOVER_KIND):
                    return False
                verify_refund_run(run)
    except (ValidationError, RestValidationError, ValueError):
        return False
    return True


def permits(order):
    from rest_framework.exceptions import ValidationError as RestValidationError
    from .points_funding_plan import PointsFundingPlanError
    from .ordinary_followup_capability import production_enabled
    from .models import NegotiationExecution, OrderOriginalShareTransfer, OrderAddonHandover
    from .points_service_payment import needs_integrated_processing
    if (not production_enabled() or not order or needs_integrated_processing(order)
            or order.is_gift_snapshot or order.source_order_id or order.required_provider_count != 2
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        return False
    executions = list(NegotiationExecution.objects.filter(refund__order=order,
        termination_processed_at__isnull=False).select_related('refund__order').order_by('pk')[:2])
    if len(executions) != 1 or order.refund_records.count() != 1:
        return False
    if order.addon_refunds.filter(created_at__lt=executions[0].refund.created_at).exists():
        try:
            from .ordinary_multi_prior_addon_facts import verify as verify_prior
            verify_prior(order, executions[0].created_at)
        except (ValidationError, RestValidationError, PointsFundingPlanError, ValueError):
            return False
    if not verified_handovers(order, main_at=executions[0].refund.created_at):
        return False
    for refund in order.addon_refunds.select_related('payment', 'proposal'):
        if refund.created_at < executions[0].refund.created_at:
            continue
        handover = refund.payment.handovers.filter(status='ACCEPTED',
                                                    accepted_at__lt=refund.created_at).first()
        people = list(refund.proposal.participants.all())
        accounts = ({handover.source_segment.provider_account_id, handover.target_segment.provider_account_id}
                    if handover else {refund.payment.intent.provider_id})
        if (not people or len(people) > 2
                or not {row.account_id for row in people}.issubset(accounts)):
            return False
    if OrderAddonHandover.objects.filter(payment__intent__order=order, status='PENDING').exists():
        return not order.providers.filter(settled_at__isnull=False).exists()
    return True
