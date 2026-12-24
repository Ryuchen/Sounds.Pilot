"""Release excess receipt capacity after verified precise refunds."""
from uuid import UUID

from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS

from .models import NegotiationExecution, Order, OrderPointsFundingAction, OrderPointsFundingAllocation, OrderPreciseFundingRelease
from .points_funding_plan import PointsFundingPlanError
from .precise_discount import prestart_return_credit
from .precise_discount_funding import PreciseDiscountFunding, SHORTFALL_KEY, prestart_release_version, recorded
from .settlement import SettlementError


SNAPSHOT_KEY = 'precise_prestart_funding_release'
SALT = 'orders.precise-prestart-funding-release.v1'


def cancelled(order):
    return (recorded(order) and order.status == Order.Status.CANCELLED
            and order.payment_status == Order.PaymentStatus.REFUNDED and not order.in_service_at)


def negotiated_release(order):
    if order.status != Order.Status.COMPLETED or not order.in_service_at:
        return False
    if not recorded(order):
        from .staff_grab_funding import marked

        return marked(order) and order.refund_records.filter(
            negotiation_execution__proposal__precise_basis__staff_grab__release=True).exists()
    return (order.payment_status == Order.PaymentStatus.REFUNDED
            or order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED and order.refund_records.filter(
                negotiation_execution__proposal__precise_basis__selected_principal__version=4).exists())


def _returned_credit(order, refund):
    if negotiated_release(order):
        from .precise_negotiation import verify_mixed_negotiation_origin

        execution = NegotiationExecution.objects.filter(refund=refund, proposal__case__order=order,
            termination_processed_at__isnull=False).select_related('proposal__case', 'customer_transaction').first()
        if not execution or not order.refunded_at:
            raise SettlementError('补资释放缺少原协商退款凭证')
        try:
            credit = verify_mixed_negotiation_origin(execution)
        except (ValidationError, ValueError) as exc:
            raise SettlementError('原协商退款凭证待核对') from exc
        if not credit.created_at <= order.refunded_at <= execution.termination_processed_at:
            raise SettlementError('补资释放与原协商时点待核对')
        return credit
    credit = prestart_return_credit(order, refund)
    if (not cancelled(order) or not credit or not refund.operator_account_id
            or not order.status_logs.filter(action='REFUND', from_status=Order.Status.GRABBED,
                to_status=Order.Status.CANCELLED, operator_id=refund.operator_id,
                operator_account_id=refund.operator_account_id, reason=refund.reason,
                created_at__gte=order.refunded_at).exists()):
        raise SettlementError('补资释放缺少原开工前全退凭证')
    return credit


def permits_history(order):
    if not (cancelled(order) or negotiated_release(order)) or not transaction.get_connection().in_atomic_block:
        return False
    refund = order.refund_records.select_related('customer_transaction').first()
    if not refund:
        return False
    try:
        _returned_credit(order, refund)
    except SettlementError:
        return False
    return True


def _original_allocations(order):
    from .points_funding_evidence import verified_order_allocations_locked

    try:
        rows = verified_order_allocations_locked(order)
    except (PointsFundingPlanError, DjangoValidationError, ValidationError) as exc:
        raise SettlementError('原订单补资分配待核对') from exc
    required = order.funding_terms.get(SHORTFALL_KEY)
    if not recorded(order) and negotiated_release(order):
        from .staff_grab_funding import SHORTFALL_KEY as STAFF_SHORTFALL_KEY

        original = order.funding_terms.get(STAFF_SHORTFALL_KEY, {})
        required = original.get('amount', 0) if isinstance(original, dict) else None
    if (type(required) is not int or required < 0 or (recorded(order) and not required)
            or any(row.service_order_id != order.pk or row.redemption_id
                   or row.coin_units_per_coin != COIN_HUNDREDTHS for row in rows)
            or sum(row.amount for row in rows) > required):
        raise SettlementError('原百分位补资金额与订单缺口不符')
    return rows


def prelock_for_refund(order):
    if recorded(order):
        # The state machine may have changed the object to CANCELLED already.
        # The verified reader uses the still-locked persisted GRABBED order.
        _original_allocations(order)


def _release_amounts(order, refund, allocations):
    if order.payment_status != Order.PaymentStatus.PARTIALLY_REFUNDED:
        return 0, allocations
    from .points_funding_allocation import PointsFundingAllocationError, plan_rebalance

    terms = refund.negotiation_execution.proposal.precise_basis['partial_refund']
    required = terms['required_after_refund']
    try:
        plan = plan_rebalance(allocations=[(pk, amount, 0) for pk, _, amount in allocations], required=required)
    except PointsFundingAllocationError as exc:
        raise SettlementError('部分退款后的补资释放待核对') from exc
    if plan.remaining:
        raise SettlementError('请先核实已分配到账，覆盖退款后仍需保留的补资')
    by_id = {part.allocation_id: part.amount for part in plan.release_parts}
    return required, [(pk, receipt, by_id[pk]) for pk, receipt, _ in allocations if pk in by_id]


def _snapshot(order, refund, credit, allocations, *, required, released):
    facts = {'version': 1, 'store': current_store().slug, 'order_id': order.pk,
            'payment_id': order.precise_settlement.payment_id, 'refund_id': refund.pk,
            'refund_transaction_id': credit.pk,
            'allocations': [list(row) for row in allocations]}
    if negotiated_release(order):
        execution = refund.negotiation_execution
        version = 2 if order.payment_status == Order.PaymentStatus.REFUNDED else 3
        facts.update(version=version, execution_id=execution.pk, terms_hash=execution.terms_hash)
        if version == 3:
            facts.update(required_after_refund=required, released=[list(row) for row in released])
    return facts


def _verify_release_set(order, refund, credit):
    """Compare both surviving tables to the set signed at the time of refund."""
    allocations = list(order.service_funding_allocations.order_by('pk').values_list('pk', 'receipt_id', 'amount'))
    releases = list(OrderPreciseFundingRelease.objects.filter(allocation__service_order=order)
                    .order_by('allocation_id', 'pk').values_list('allocation_id', 'allocation__receipt_id', 'amount', 'refund_id'))
    saved = refund.benefit_effects.get(SNAPSHOT_KEY)
    release_authorized = prestart_release_version(order) or (not recorded(order) and negotiated_release(order))
    if not release_authorized and saved is None and not allocations and not releases:
        if order.payment_status != Order.PaymentStatus.PARTIALLY_REFUNDED:
            return 0
    try:
        signed = signing.loads(saved, salt=SALT) if isinstance(saved, str) else None
    except signing.BadSignature as exc:
        raise SettlementError('原退款补资释放清单签名待核对') from exc
    required, released = _release_amounts(order, refund, allocations)
    expected = _snapshot(order, refund, credit, allocations, required=required, released=released)
    if (not release_authorized or signed != expected
            or releases != [(*row, refund.pk) for row in released]):
        raise SettlementError('原退款补资释放凭证不完整')
    return required


def post_releases_locked(refund, amounts):
    """先写齐本次释放行，逐笔核对签认清单后再登记到账用途。"""
    from users.receipt_usage_ledger import append_locked

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('补资释放须在本店资金事务内执行')
    releases = [OrderPreciseFundingRelease.objects.create(refund=refund, allocation_id=pk, amount=amount)
                for pk, amount in amounts]
    for release in releases:
        kind, key, request, amount, digest = release_facts(release, posting=True)
        append_locked(release.allocation.receipt_id, request_key=request, kind=kind,
                      allocation_key=key, amount=amount, source_digest=digest)


def post_locked(order, refund):
    refund.order = order
    credit = _returned_credit(order, refund)
    allocations = _original_allocations(order)
    rows = [(row.pk, row.receipt_id, row.amount) for row in allocations]
    required, released = _release_amounts(order, refund, rows)
    if prestart_release_version(order) or (not recorded(order) and negotiated_release(order)):
        snapshot = _snapshot(order, refund, credit, rows, required=required, released=released)
        refund.benefit_effects[SNAPSHOT_KEY] = signing.dumps(snapshot, salt=SALT)
        refund.save(update_fields=['benefit_effects'])
    elif allocations:
        raise SettlementError('原付款缺少补资释放授权')
    try:
        post_releases_locked(refund, [(pk, amount) for pk, _, amount in released])
    except DjangoValidationError as exc:
        raise SettlementError('原到账的精确补资释放待核对') from exc
    verify_complete_release(order, refund)


def verify_complete_release(order, refund):
    from .financial_lock import lock_existing_order_money

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        lock_existing_order_money()
        credit = _returned_credit(order, refund)
        required = _verify_release_set(order, refund, credit)
        _original_allocations(order)
    return PreciseDiscountFunding(required, required, 0, True)


def verify_complete_release_for_read(order, refund, credit):
    """Verify the release while a deposit caller already holds the wallet locks."""
    from users.models import PassRefundRepaymentReceipt
    from users.receipt_usage_sources import verify_allocations_for_read

    try:
        _verify_release_set(order, refund, credit)
        for receipt in PassRefundRepaymentReceipt.objects.filter(
                pk__in=order.service_funding_allocations.values('receipt_id')).order_by('pk'):
            verify_allocations_for_read(receipt)
    except (SettlementError, DjangoValidationError) as exc:
        raise ValidationError('原退款补资释放待核对') from exc


def verify_staff_retained_for_read(order, execution, *, cutoff, releases=None):
    from django.db.models import Q
    from .precise_team_negotiation import required_team_funding, staff_team_basis

    basis = execution.proposal.precise_basis
    team = staff_team_basis(basis)
    staff = basis['team']['staff_grab'] if team else basis['staff_grab']
    required = required_team_funding(basis) if team else basis['partial_refund'].get('required_after_refund', staff['shortfall'])
    reserved = {pk for pk, _ in staff.get('reserved', ())}
    rows = list(OrderPointsFundingAllocation.objects.filter(
        Q(service_order=order) | Q(redemption__order=order)).select_related('receipt').order_by('pk'))
    if (not execution.termination_processed_at or SNAPSHOT_KEY in execution.refund.benefit_effects
            or sum(row.amount for row in rows) - sum((releases or {}).values()) != required
            or any(row.pk not in reserved and row.created_at < execution.termination_processed_at for row in rows)
            or not team and OrderPreciseFundingRelease.objects.filter(allocation__service_order=order).exists()):
        raise ValidationError('客服抢单的原保留补资待核对')
    verify_original_allocations_for_read(order, rows, cutoff=cutoff)


def verify_original_allocations_for_read(order, rows, *, cutoff, verify_usage=True, units=COIN_HUNDREDTHS):
    from stores.models import PlatformPointsFundingOperation
    from stores.platform_pass_repayment import RepaymentError
    from users.receipt_usage_sources import verify_allocations_for_read

    try:
        receipts = {}
        for row in rows:
            receipt = verified_original_allocation(row, order, cutoff=cutoff, units=units)
            receipts[receipt.pk] = receipt
        if verify_usage:
            for receipt in receipts.values():
                verify_allocations_for_read(receipt)
    except (DjangoValidationError, RepaymentError, ValueError, OrderPointsFundingAction.DoesNotExist,
            PlatformPointsFundingOperation.DoesNotExist) as exc:
        raise ValidationError('客服抢单的原保留补资待核对') from exc


def verified_original_allocation(allocation, order, *, cutoff=None, units=COIN_HUNDREDTHS):
    from stores.models import PlatformPointsFundingOperation
    from stores.platform_pass_repayment import _claimed_receipt
    from stores.platform_points_funding import _verified_receipt, allocation_digest, allocation_result

    store = current_store()
    key = allocation.request_key
    if not key.startswith('points:') or len(key) != 39:
        raise ValueError('invalid allocation request')
    operation = PlatformPointsFundingOperation.objects.using('default').select_related('claim').get(
        pk=UUID(hex=key[7:]), claim__store__slug=store.slug, completed_at__isnull=False,
        rejected_at__isnull=True, voided_at__isnull=True)
    action = OrderPointsFundingAction.objects.get(allocation=allocation)
    if (allocation.service_order_id != order.pk or allocation.redemption_id
            or allocation.coin_units_per_coin != units
            or operation.tenant_action_id != action.pk or action.request_key != key
            or action.actor != str(operation.actor_id) or allocation.allocated_by != action.actor
            or action.result != allocation_result(allocation)
            or operation.payload_digest != allocation_digest(operation.claim_id, order.pk, allocation.amount, units)
            or not operation.created_at <= allocation.created_at <= action.created_at <= operation.completed_at
            or (cutoff is not None and operation.completed_at > cutoff)):
        raise ValueError('invalid allocation evidence')
    receipt = _claimed_receipt(operation.claim, store.slug, allocation.receipt)
    _verified_receipt(operation.claim, receipt, verified_before=allocation.created_at, verify_usage=False)
    return receipt


def _verify_retained_allocations(refund, credit):
    from users.models import PassReceiptUsageState
    from users.receipt_usage_ledger import _validate_state
    from users.receipt_usage_sources import order_facts

    states = {}
    releases = {row.allocation_id: row for row in OrderPreciseFundingRelease.objects.filter(refund=refund)
                .select_related('allocation')}
    for allocation in refund.order.service_funding_allocations.select_related('receipt').order_by('pk'):
        receipt = verified_original_allocation(allocation, refund.order, cutoff=refund.created_at)
        if receipt.pk not in states:
            state = PassReceiptUsageState.objects.filter(receipt=receipt).first()
            if not state:
                raise DjangoValidationError('仍需保留的到账额度缺少用途账本')
            events = {}
            _validate_state(receipt, state, lock=False, events_by_request=events)
            states[receipt.pk] = events
        kind, key, request, amount, digest = order_facts(allocation)
        events = states[receipt.pk]
        if events.get(request) != (kind, key, amount, digest):
            raise DjangoValidationError('仍需保留的到账额度缺少原分配事件')
        expected = [_release_event(releases[allocation.pk], credit, negotiated=True)] if allocation.pk in releases else []
        saved = [(event_kind, allocation_key, req, units, source)
                 for req, (event_kind, allocation_key, units, source) in events.items()
                 if allocation_key == key and event_kind == 'RELEASE_100']
        if saved != expected:
            raise DjangoValidationError('原补资分配的释放事件与实退凭证不符')


def _release_event(release, credit, *, negotiated):
    from users.receipt_usage_sources import _digest

    allocation = release.allocation
    source = 'precise_negotiation_release' if negotiated else 'precise_prestart_release'
    return ('RELEASE_100', f'order:{allocation.pk}', f'precise-order-release:{release.pk}', release.amount,
            _digest([source, release.pk, allocation.pk, allocation.receipt_id, allocation.request_key,
                     release.refund_id, credit.pk, credit.order_id, release.amount, release.created_at.isoformat()]))


def release_facts(release, *, posting=False):
    """Check a source while the receipt scanner owns its lock, without relocking its order."""
    from stores.models import PlatformPointsFundingOperation
    from stores.platform_pass_repayment import RepaymentError

    allocation = release.allocation
    refund = release.refund
    order = refund.order
    store = current_store()
    if (not store or order._state.db != store.database_alias
            or release._state.db != store.database_alias
            or not isinstance(refund.benefit_effects, dict)
            or allocation.service_order_id != order.pk or allocation.redemption_id
            or allocation.coin_units_per_coin != COIN_HUNDREDTHS or not 0 < release.amount <= allocation.amount
            or not allocation.created_at <= refund.created_at <= release.created_at):
        raise DjangoValidationError('退款释放与原补资分配不一致')
    try:
        if SNAPSHOT_KEY not in refund.benefit_effects:
            from .precise_team_funding_release import SNAPSHOT_KEY as TEAM_SNAPSHOT, verified_released

            if TEAM_SNAPSHOT in refund.benefit_effects:
                execution = refund.negotiation_execution
                verified_released(execution)
                return _release_event(release, execution.customer_transaction, negotiated=True)
        credit = _returned_credit(order, refund)
        required = _verify_release_set(order, refund, credit)
        negotiated = negotiated_release(order)
        if (not refund.created_at <= credit.created_at <= order.refunded_at <= release.created_at
                or (negotiated and refund.negotiation_execution.termination_processed_at > release.created_at)):
            raise ValueError('invalid release timing')
        verified_original_allocation(allocation, order, cutoff=refund.created_at)
        if required and not posting:
            # Posting verifies the set again after every event has been appended.
            _verify_retained_allocations(refund, credit)
    except (SettlementError, ValidationError, RepaymentError, ValueError, KeyError, TypeError,
            NegotiationExecution.DoesNotExist, OrderPointsFundingAction.DoesNotExist,
            PlatformPointsFundingOperation.DoesNotExist) as exc:
        raise DjangoValidationError('补资释放缺少可复核的原到账、原分配或实退凭证') from exc

    return _release_event(release, credit, negotiated=negotiated)
