"""Verified store funding for an exact, selected-source discounted payment."""
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS

from .points_funding_evidence import VerifiedOrderFunding
from .points_funding_plan import PointsFundingPlanError
from .settlement import SettlementError


SHORTFALL_KEY = 'discount_funding_coin_hundredths'
PRESTART_RELEASE_KEY = 'discount_funding_prestart_release_version'
REFUND_FUNDING_KEY = 'precise_discount_retained_funding'
REFUND_FUNDING_SALT = 'orders.precise-discount-retained-funding.v1'


class PreciseDiscountFunding(VerifiedOrderFunding):
    coin_units_per_coin = COIN_HUNDREDTHS


def recorded(order):
    return isinstance(order.funding_terms, dict) and SHORTFALL_KEY in order.funding_terms


def uses_precise_allocations(order):
    from .precise_addon_store_funding import recorded_payment
    from .staff_grab_funding import needs_shortfall_evidence

    return recorded(order) or needs_shortfall_evidence(order) or recorded_payment(order) is not None


def prestart_release_version(order):
    if not recorded(order) or PRESTART_RELEASE_KEY not in order.funding_terms:
        return None
    version = order.funding_terms[PRESTART_RELEASE_KEY]
    if type(version) is not int or version != 1:
        raise SettlementError('原补资释放版本待核对')
    return version


def allocation_started(order):
    from engagement.confirmation import aftersale_deadline
    from .models import OrderPointsFundingAllocation

    deadline = aftersale_deadline(order) if recorded(order) else None
    return bool(deadline and OrderPointsFundingAllocation.objects.filter(
        service_order_id=order.pk, created_at__gte=deadline).exists())


def supported_at_checkout(amount):
    from .points_checkout import ordinary_production_enabled

    return (amount > 0 and settings.PRECISE_DISCOUNT_STORE_FUNDING_ENABLED is True
            and settings.RECEIPT_USAGE_LEDGER_ENABLED is True and ordinary_production_enabled())


def required_amount(order, calculated):
    declared = order.funding_terms.get(SHORTFALL_KEY) if recorded(order) else 0
    if (type(declared) is not int or declared != calculated or declared < 0 or (recorded(order) and not declared)):
        raise SettlementError('百分位优惠订单的原补资金额待核对')
    return declared


def prelock_receipts(order, *, extra_receipt_id=None):
    """Use after the order and store money locks, before any wallet or source locks."""
    if not uses_precise_allocations(order):
        return
    from users.models import PassRefundRepaymentReceipt

    ids = set(order.service_funding_allocations.values_list('receipt_id', flat=True))
    if extra_receipt_id is not None:
        ids.add(extra_receipt_id)
    list(PassRefundRepaymentReceipt.objects.select_for_update().filter(pk__in=ids).order_by('pk'))


def _funded_partial_execution(order):
    from .models import NegotiationExecution
    from .points_checkout import matches_simple_ordinary_funding_order
    from .staff_grab_funding import needs_shortfall_evidence

    if (not (recorded(order) or needs_shortfall_evidence(order)) or order.status != order.Status.COMPLETED
            or order.payment_status != order.PaymentStatus.PARTIALLY_REFUNDED):
        return None
    executions = NegotiationExecution.objects.filter(refund__order=order, proposal__case__order=order,
        proposal__status='ACCEPTED', termination_processed_at__isnull=False,
        proposal__precise_basis__partial_refund__isnull=False)
    if recorded(order):
        executions = executions.filter(**{
            f'proposal__precise_basis__ordinary_discount__{SHORTFALL_KEY}': order.funding_terms[SHORTFALL_KEY]})
    else:
        executions = executions.filter(proposal__precise_basis__staff_grab__isnull=False)
    execution = executions.select_related('refund', 'proposal').first()
    if execution and matches_simple_ordinary_funding_order(order, allow_open_case=True, negotiation=execution):
        return execution
    return None


def _team_refund_is_full(order, execution, link):
    from .precise_team_negotiation import covers_both_seats

    if link:
        return link.execution_id == execution.pk and link.prior_refund_units + execution.refund.amount == order.amount
    return covers_both_seats(execution.proposal.precise_basis) and execution.refund.amount == order.amount


def _funded_team_execution(order):
    from .models import NegotiationExecution
    from .precise_team_negotiation import linked_rounds, required_team_funding, team_rebalances_funding
    from .staff_grab_funding import marked

    if (not marked(order) or order.required_provider_count != 2
            or order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED)
            or order.payment_status not in (order.PaymentStatus.PARTIALLY_REFUNDED, order.PaymentStatus.REFUNDED)):
        return None
    last = NegotiationExecution.objects.filter(refund__order=order, proposal__case__order=order,
        proposal__status='ACCEPTED', termination_processed_at__isnull=False).select_related(
        'refund', 'proposal').order_by('-refund__created_at', '-refund_id').first()
    if not last:
        return None
    basis = last.proposal.precise_basis
    required, rebalanced = required_team_funding(basis), team_rebalances_funding(basis)
    if not (required or rebalanced):
        return None
    link = linked_rounds(last)
    if order.payment_status == order.PaymentStatus.REFUNDED and (order.status != order.Status.COMPLETED
            or required or not rebalanced or not _team_refund_is_full(order, last, link)):
        return None
    return last


def permits_order_funding(order):
    from .points_checkout import matches_simple_ordinary_funding_order
    from .staff_grab_funding import needs_shortfall_evidence

    # Existing receipt recovery is valid during an open case. Readiness for
    # new allocations and actual payout is checked separately.
    if not (recorded(order) or needs_shortfall_evidence(order)):
        return False
    if order.payment_status == order.PaymentStatus.PAID:
        if order.status not in (order.Status.GRABBED, order.Status.IN_SERVICE, order.Status.COMPLETED):
            return False
        from .precise_discount_addon_funding import funded_payment
        from .precise_team_retained_addon import original_terms, retained_parts, staff_order

        addon = funded_payment(order)
        plan = getattr(order, 'precise_settlement', None)
        allowed_addon_id = addon.pk if addon else None
        if staff_order(order, plan) and order.addon_intents.filter(payment__isnull=False).exists():
            try:
                if refund := order.addon_refunds.first():
                    from .precise_staff_addon_refund import original_payments, verify

                    verify(refund)
                    ids = tuple(row.pk for row in original_payments(order, plan))
                    return matches_simple_ordinary_funding_order(order, allow_open_case=True, staff_team_addon_ids=ids)
                terms = original_terms(order, plan, None, before=timezone.now(), lock=False, staff=True)
            except ValidationError:
                return False
            ids = tuple(part['sources']['payment_id'] for part in retained_parts(terms))
            if len(ids) == 2:
                return matches_simple_ordinary_funding_order(order, allow_open_case=True, staff_team_addon_ids=ids)
            allowed_addon_id = ids[0]
        return matches_simple_ordinary_funding_order(order, allow_open_case=True, paid_addon_id=allowed_addon_id)
    return _funded_team_execution(order) is not None or _funded_partial_execution(order) is not None


def _refund_funding_facts(refund, credit, terms_hash, *, through_id=None):
    from stores.context import current_store

    order = refund.order
    allocations = order.service_funding_allocations.order_by('pk')
    if through_id is not None:
        allocations = allocations.filter(pk__lte=through_id)
    rows = list(allocations.values_list('pk', 'receipt_id', 'amount', 'coin_units_per_coin', 'created_at'))
    if (not transaction.get_connection().in_atomic_block or not recorded(order)
            or credit.order_id != order.pk or any(
                units != COIN_HUNDREDTHS or created > refund.created_at for _, _, _, units, created in rows)):
        raise ValidationError('协商退款的原补资分配清单待核对')
    return {'version': 1, 'store': current_store().slug, 'order_id': order.pk,
            'refund_id': refund.pk, 'credit_id': credit.pk, 'terms_hash': terms_hash,
            'required_coin_hundredths': order.funding_terms[SHORTFALL_KEY],
            'allocation_through_id': rows[-1][0] if rows else 0,
            'allocations': [[pk, receipt, amount] for pk, receipt, amount, _, _ in rows]}


def capture_refund_funding(refund, credit, terms_hash):
    return signing.dumps(_refund_funding_facts(refund, credit, terms_hash), salt=REFUND_FUNDING_SALT)


def verify_refund_source_allocations(order, *, allocation_ids=None, require_confirmed=False):
    from .points_funding_evidence import verified_order_allocations_locked

    # These are reservations carried through a refund, so a verifiable
    # in-flight directory action can remain pending. It cannot fund payout.
    try:
        verified_order_allocations_locked(order, allocation_ids=allocation_ids,
                                          allow_unconfirmed_precise=not require_confirmed)
    except (PointsFundingPlanError, ValidationError) as exc:
        raise ValidationError('协商退款的原补资凭据待核对') from exc


def verify_refund_funding(execution, *, cutoff=None, verify_allocations=True):
    from .precise_negotiation import is_mixed_full_refund, releases_funding_after_partial_refund

    refund = execution.refund
    saved = refund.benefit_effects.get(REFUND_FUNDING_KEY)
    try:
        signed = signing.loads(saved, salt=REFUND_FUNDING_SALT) if isinstance(saved, str) else None
    except signing.BadSignature as exc:
        raise ValidationError('协商退款原补资签名待核对') from exc
    through_id = signed.get('allocation_through_id') if isinstance(signed, dict) else None
    released = (is_mixed_full_refund(execution.proposal.precise_basis)
                or releases_funding_after_partial_refund(execution.proposal.precise_basis))
    if (type(through_id) is not int or through_id < 0
            or signed != _refund_funding_facts(refund, execution.customer_transaction,
                                               execution.terms_hash, through_id=None if released else through_id)):
        raise ValidationError('协商退款原补资分配清单待核对')
    if not verify_allocations:
        return
    if released:
        if execution.termination_processed_at:
            from .precise_discount_funding_release import verify_complete_release

            try:
                verify_complete_release(refund.order, refund)
            except SettlementError as exc:
                raise ValidationError('协商退款的原补资释放待核对') from exc
    elif cutoff is not None:
        try:
            require_verified_posting(refund.order, cutoff=cutoff)
        except SettlementError as exc:
            raise ValidationError('协商退款后已入账收益的补资待核对') from exc
    elif execution.termination_processed_at and signed['allocations']:
        verify_refund_source_allocations(refund.order, allocation_ids=[row[0] for row in signed['allocations']])


def verified_capacity_locked(order, *, cutoff=None, staff_agreement=None):
    """Verify original receipt usage, including a previously checked staff agreement."""
    from stores.models import PlatformPointsFundingOperation
    from .points_funding_evidence import verified_order_allocations_locked
    from .precise_addon_store_funding import recorded_payment
    from .precise_team_negotiation import linked_rounds, required_team_funding, staff_team_basis
    from .staff_grab_funding import deferred_commission, needs_shortfall_evidence, verified_shortfall

    if not transaction.get_connection().in_atomic_block or not (staff_agreement or uses_precise_allocations(order)):
        raise PointsFundingPlanError('百分位优惠补资凭证须在本店事务内核对')
    original_discount = recorded(order)
    own_addon = recorded_payment(order)
    released = 0
    if staff_agreement:
        from django.db.models import Q
        from .models import OrderPointsFundingAllocation, OrderPreciseFundingRelease
        from .precise_discount_funding_release import SNAPSHOT_KEY

        basis = staff_agreement.proposal.precise_basis
        team = staff_team_basis(basis)
        staff_basis = basis['team']['staff_grab'] if team else basis['staff_grab']
        required = required_team_funding(basis) if team else basis['partial_refund'].get('required_after_refund', staff_basis['shortfall'])
        full_team_refund = (team and required == 0 and order.payment_status == order.PaymentStatus.REFUNDED
                            and _team_refund_is_full(order, staff_agreement, linked_rounds(staff_agreement)))
        expected_status = order.PaymentStatus.REFUNDED if full_team_refund else order.PaymentStatus.PARTIALLY_REFUNDED
        if (order.payment_status != expected_status
                or staff_agreement.refund.order_id != order.pk or not staff_agreement.termination_processed_at
                or SNAPSHOT_KEY in staff_agreement.refund.benefit_effects
                or not team and OrderPreciseFundingRelease.objects.filter(allocation__service_order=order).exists()
                or own_addon or original_discount or type(required) is not int or required < 0):
            raise PointsFundingPlanError('客服抢单的退款后补资凭证待核对')
        if team:
            from .precise_team_funding_release import verified_released

            released = sum(verified_released(staff_agreement).values())
        elif not required:
            if OrderPointsFundingAllocation.objects.filter(Q(service_order=order) | Q(redemption__order=order)).exists():
                raise PointsFundingPlanError('客服抢单的零缺口与原补资分配不一致')
            return PreciseDiscountFunding(0, 0, 0, True)
    elif needs_shortfall_evidence(order):
        from .precise_settlement_models import OrderPreciseSettlement

        plan = OrderPreciseSettlement.objects.filter(order=order).select_related('payment__wallet').first()
        if not plan or order.payment_status != order.PaymentStatus.PAID or own_addon or original_discount:
            raise PointsFundingPlanError('客服抢单缺少原分账或有效支付')
        try:
            required = verified_shortfall(order, plan)
            if not required and not deferred_commission(order):
                raise SettlementError('客服抢单缺少已经确认的补资缺口')
        except (SettlementError, ValidationError) as exc:
            raise PointsFundingPlanError('客服抢单的原扣款及补资缺口待核对') from exc
    elif original_discount and not own_addon:
        required = order.funding_terms[SHORTFALL_KEY]
        if type(required) is not int or required <= 0:
            raise PointsFundingPlanError('原百分位补资金额待核对')
    else:
        from .precise_addon import amounts_for_order
        from .precise_settlement_models import OrderPreciseSettlement

        plan = OrderPreciseSettlement.objects.filter(order=order).first()
        addons = amounts_for_order(order, plan, mixed_refund_cutoff=cutoff) if plan else None
        if addons is None or addons.store_funding_required is None:
            raise PointsFundingPlanError('混合加购缺少原补资分账凭证')
        required = addons.store_funding_required
    allocations = verified_order_allocations_locked(order)
    if any(row.service_order_id != order.pk or row.redemption_id
            or row.coin_units_per_coin != COIN_HUNDREDTHS for row in allocations):
        raise PointsFundingPlanError('原补资对象待核对')
    if staff_agreement:
        reserved = {pk for pk, _ in staff_basis.get('reserved', ())}
        if any(row.pk not in reserved and row.created_at < staff_agreement.termination_processed_at for row in allocations):
            raise PointsFundingPlanError('客服抢单的补资分配缺少原保留凭证或早于协商结案')
    total = sum(row.amount for row in allocations) - released
    if own_addon:
        from .precise_addon_funding_release import released_amount

        total -= released_amount(own_addon, cutoff=cutoff)
    if not 0 <= total <= required:
        raise PointsFundingPlanError('补资超出原百分位缺口')
    if cutoff is not None:
        operation_ids = [UUID(hex=row.request_key[7:]) for row in allocations]
        eligible = PlatformPointsFundingOperation.objects.using('default').filter(
            pk__in=operation_ids, completed_at__lte=cutoff).count()
        if eligible != len(allocations) or any(row.created_at > cutoff for row in allocations):
            raise PointsFundingPlanError('补资到账分配完成晚于原结算')
    from .precise_discount_addon_funding import funded_payment, funding_reduction
    if original_discount and (addon := funded_payment(order)):
        if total != required:
            raise PointsFundingPlanError('原加购付款缺少已足额分配的主单补资')
        released = funding_reduction(order, addon, cutoff=cutoff)
        return PreciseDiscountFunding(required - released, total - released, 0, True)
    return PreciseDiscountFunding(required, total, required - total, total == required)


def require_verified_posting(order, *, cutoff):
    from .financial_lock import lock_existing_order_money
    from .models import Order

    with transaction.atomic():
        locked = Order.objects.select_for_update().get(pk=order.pk)
        lock_existing_order_money()
        try:
            funded = verified_capacity_locked(locked, cutoff=cutoff)
        except (PointsFundingPlanError, ValidationError) as exc:
            raise SettlementError('百分位优惠补资到账或分配凭证待核对') from exc
        if not funded.fully_funded:
            raise SettlementError('已结算的百分位优惠订单缺少足额补资凭证')


def funding_status_locked(order, *, allow_finalized):
    from .precise_discount_funding_release import negotiated_release, verify_complete_release
    from .precise_settlement import verify_plan
    from .precise_settlement_models import OrderPreciseSettlement
    from .precise_addon_store_funding import recorded_payment
    from .staff_grab_funding import needs_shortfall_evidence

    if order.settled_at and not allow_finalized:
        raise PointsFundingPlanError('订单已结算，不能继续分配补资')
    if recorded_payment(order):
        plan = OrderPreciseSettlement.objects.filter(order=order).select_related('payment__wallet').first()
        if not plan or order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED):
            raise PointsFundingPlanError('混合加购的补资状态待核对')
        try:
            verify_plan(order, plan, list(order.providers.order_by('pk')))
            return verified_capacity_locked(order, cutoff=order.settled_at)
        except (SettlementError, ValidationError) as exc:
            raise PointsFundingPlanError('混合加购的原付款及到账待核对') from exc
    from .precise_discount_addon_funding import funded_payment
    if funded_payment(order):
        if not allow_finalized:
            raise PointsFundingPlanError('已付加购的主单补资按原已到账分配核对')
        return verified_capacity_locked(order)
    if not recorded(order) and uses_precise_allocations(order) and negotiated_release(order):
        if not allow_finalized:
            raise PointsFundingPlanError('退款后保留的补资已分配，不能继续新增')
        try:
            return verify_complete_release(order, order.refund_records.get())
        except (SettlementError, ValidationError) as exc:
            raise PointsFundingPlanError('客服抢单的原补资释放待核对') from exc
    if order.payment_status in (order.PaymentStatus.PARTIALLY_REFUNDED, order.PaymentStatus.REFUNDED):
        if negotiated_release(order):
            raise PointsFundingPlanError('退款后保留的补资已分配，不能继续新增')
        if order.payment_status == order.PaymentStatus.REFUNDED and not allow_finalized:
            raise PointsFundingPlanError('订单已全额退款，不能继续分配补资')
        from .negotiation_execution import verify_execution
        from .negotiation_termination import verify_termination_evidence

        try:
            from .precise_team_negotiation import linked_rounds
            from .negotiation_followup_accounting import verify_followup_accounting, verify_followup_termination

            team_execution = _funded_team_execution(order)
            execution = team_execution or _funded_partial_execution(order)
            if execution is None:
                raise PointsFundingPlanError('原补资型协商退款待核对')
            prelock_receipts(order)
            link = linked_rounds(team_execution) if team_execution else None
            if link:
                verify_followup_accounting(link)
                verify_followup_termination(link)
            else:
                verify_execution(execution)
                verify_termination_evidence(execution)
            staff_agreement = execution if team_execution or execution.proposal.precise_basis.get('staff_grab') else None
            return verified_capacity_locked(order, cutoff=order.settled_at if staff_agreement else None,
                                           staff_agreement=staff_agreement)
        except (SettlementError, ValidationError, ValueError) as exc:
            raise PointsFundingPlanError('原补资型协商退款及到账待核对') from exc
    if (not (recorded(order) or needs_shortfall_evidence(order))
            or order.status not in (order.Status.GRABBED, order.Status.IN_SERVICE, order.Status.COMPLETED)
            or order.payment_status != order.PaymentStatus.PAID or not permits_order_funding(order)):
        raise PointsFundingPlanError('百分位优惠订单补资状态待核对')
    plan = OrderPreciseSettlement.objects.filter(order=order).select_related('payment__wallet').first()
    if not plan:
        raise PointsFundingPlanError('百分位优惠补资缺少原付款分账')
    try:
        verify_plan(order, plan, list(order.providers.order_by('pk')))
        return verified_capacity_locked(order, cutoff=order.settled_at if needs_shortfall_evidence(order) else None)
    except (SettlementError, ValidationError) as exc:
        raise PointsFundingPlanError('原百分位优惠补资待核对') from exc


def allocate_precise_locked(order, *, actor, request_key, receipt_id, amount):
    from users.models import PassRefundRepaymentReceipt
    from users.receipt_usage_ledger import available_coin_hundredths
    from users.receipt_usage_sources import record_order_locked, verify_allocations_locked
    from .models import OrderPointsFundingAllocation

    try:
        check_allocation_ready(order)
        funding = funding_status_locked(order, allow_finalized=False)
    except (PointsFundingPlanError, SettlementError) as exc:
        raise DjangoValidationError(str(exc)) from exc
    receipt = PassRefundRepaymentReceipt.objects.select_for_update().get(pk=receipt_id)
    ledger = verify_allocations_locked(receipt.pk)
    if amount > funding.remaining or amount > available_coin_hundredths(receipt, ledger):
        raise DjangoValidationError('补资金额超出订单缺口或到账未分配金额')
    allocation = OrderPointsFundingAllocation.objects.create(
        request_key=request_key, receipt=receipt, service_order=order, amount=amount,
        coin_units_per_coin=COIN_HUNDREDTHS, allocated_by=actor)
    record_order_locked(allocation)
    verify_allocations_locked(receipt.pk)
    return allocation


def staff_can_reserve_during_service(order):
    from .staff_grab_funding import marked, recorded_shortfall

    if (order.status != order.Status.IN_SERVICE or not order.in_service_at or order.settled_at
            or order.payment_status != order.PaymentStatus.PAID or not marked(order) or not recorded_shortfall(order)
            or order.aftersales.filter(status='OPEN').exists()):
        return False
    active = order.work_stints.filter(released_at__isnull=True, completed_at__isnull=True)
    if order.required_provider_count == 1:
        return active.filter(account_id=order.provider_account_id, started_at=order.in_service_at).exists()
    return (order.required_provider_count == 2
            and active.filter(started_at__isnull=False, incoming__isnull=True).count() == 2)


def _verify_team_reservation(order):
    from wallet.settlement_clocks import require_clock
    from .models import OrderStatusLog
    from .precise_settlement_models import OrderPreciseSettlement
    from .staff_grab_funding import team_agreement_basis

    plan = OrderPreciseSettlement.objects.filter(order=order).select_related('payment').first()
    assignments = list(order.providers.select_related('provider_account').order_by('pk'))
    work = list(order.work_stints.order_by('pk'))
    starts = list(order.status_logs.filter(action=OrderStatusLog.Action.START)[:2])
    if (not plan or plan.finalized_at or order.consumption_confirmed_at or len(assignments) != 2 or len(work) != 2
            or {row.account_id for row in work} != {row.provider_account_id for row in assignments}
            or any(not row.entry_image for row in work) or max(row.started_at for row in work) > order.in_service_at
            or len(starts) != 1 or starts[0].from_status != order.Status.GRABBED
            or starts[0].to_status != order.Status.IN_SERVICE
            or not order.in_service_at <= starts[0].created_at <= require_clock().at
            or not any((row.provider_account_id, row.provider_id) == (
                starts[0].operator_account_id, starts[0].operator_id) for row in assignments)
            or any(row.released_at or row.settled_at or not row.provider_account_id
                   or row.provider_account.business_cycle != row.provider_business_cycle for row in assignments)
            or order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME'), status='SUCCESS').exists()):
        raise PointsFundingPlanError('客服双陪的原开工席位和到账凭证待核对')
    try:
        team_agreement_basis(order, plan, assignments, work, lock=True)
    except ValidationError as exc:
        raise PointsFundingPlanError('客服双陪的原胜出或开工凭证待核对') from exc


def check_allocation_ready(order):
    from engagement.confirmation import aftersale_wait_elapsed, service_reports_mature
    from wallet.settlement_clocks import require_clock
    from .service_settlement import legacy_report_clock_chain_enabled, verify_legacy_service_reports
    from .precise_addon_store_funding import recorded_payment

    if staff_can_reserve_during_service(order):
        if order.required_provider_count == 2:
            _verify_team_reservation(order)
        return
    if (order.status == order.Status.IN_SERVICE and order.in_service_at and not order.settled_at
            and not order.aftersales.filter(status='OPEN').exists() and recorded_payment(order)):
        # Reserving verified funds during service does not mature either payment.
        return
    if (prestart_release_version(order) and order.status == order.Status.GRABBED
            and not order.in_service_at and not order.settled_at
            and not order.status_logs.filter(action='START').exists()
            and not order.work_stints.filter(started_at__isnull=False).exists()):
        return
    clock = require_clock()
    if (order.status != order.Status.COMPLETED or order.settled_at
            or order.aftersales.filter(status='OPEN').exists() or not aftersale_wait_elapsed(order)
            or not aftersale_wait_elapsed(order, clock=clock)):
        raise PointsFundingPlanError('须待履约、售后和报单完成后分配该笔百分位补资')
    if not legacy_report_clock_chain_enabled(order) or not service_reports_mature(order, clock=clock):
        raise PointsFundingPlanError('报单尚未达到收益成熟时点或缺少原时钟凭证')
    try:
        verify_legacy_service_reports(order, clock, require_approved=True)
    except SettlementError as exc:
        raise PointsFundingPlanError('补资须核对原审批报单及成熟时间') from exc
