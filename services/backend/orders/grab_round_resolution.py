"""抢单轮次统一裁决。锁定订单和回执后，先处理撤销再选人。"""
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.conf import settings
from django.utils import timezone
from stores.db import transaction
from wallet.book_write_gate import WalletBookGateUnavailable, WalletBookWritePaused

from .financial_lock import lock_payroll_if_enabled
from .grab_round_facts import (GrabRoundReviewRequired, admit_pending_grab_wallet, latest_round_state,
                               locked_latest_round_id)
from .models import (Order, OrderGrabReceiptProbe, OrderGrabRound, OrderGrabSingleAdmission,
                     OrderGrabTeamRoundState, OrderStatusLog)


@dataclass(frozen=True)
class AllocationWindow:
    earliest: datetime
    total_lower: datetime
    total_upper: datetime
    lifecycle: bool


def cancel_round(order, state, *, receipt=None):
    """Return the original wallet and points assets in the order transition."""
    from .services import refund_to_customer
    from .staff_grab_funding import marked
    from .state_machine import transition
    reason = (receipt.payload.get('reason') if receipt else '') or ('客户取消' if receipt else '超时未接单自动取消')
    team = isinstance(state, OrderGrabTeamRoundState)
    posted = None

    def refund(locked):
        nonlocal posted
        if not team:
            from .grab_zero_subsidy_cancel import before_cancel, after_cancel
            zero_subsidy = before_cancel(locked, state)
        from .points_service_payment import needs_integrated_processing
        if needs_integrated_processing(locked):
            from .points_service_timeout import refund_customer_cancel_locked, refund_expired_locked
            scope = {'grab_team_state': state} if team else {'grab_single_state': state}
            if receipt:
                posted = refund_customer_cancel_locked(locked, operator_account=receipt.actor,
                    grab_cancel_probe=receipt, **scope)
            else:
                posted = refund_expired_locked(locked, **scope)
        else:
            posted = refund_to_customer(locked, reason=reason,
                operator_account=receipt.actor if receipt else None,
                staff_grab_round_state=state if marked(locked) else None)
        if not team:
            after_cancel(locked, posted, zero_subsidy)
        locked.cancel_reason = reason

    cancelled = transition(order.pk, Order.Status.CANCELLED,
        operator_account=receipt.actor if receipt else None,
        action=OrderStatusLog.Action.CANCEL if receipt else OrderStatusLog.Action.AUTO_CANCEL,
        reason=reason, side_effect=refund, update_fields=['cancel_reason', 'payment_status', 'refunded_at'])
    state.status = 'CANCELLED'
    state.save(update_fields=['status', 'updated_at'])
    from .grab_customer_wallet_refund import record_wallet_refund
    record_wallet_refund(cancelled, state, receipt, posted)
    if marked(cancelled):
        from .platform_service_fee_cancellation import record_full_cancellation
        record_full_cancellation(cancelled)
    if not receipt:
        from .timeout import record_timeout_notice
        record_timeout_notice(cancelled, refund=posted)
    else:
        if team:
            from rest_framework.exceptions import ValidationError
            from .points_service_refund import TEAM_GRAB_CUTOVER_KEY, verify_refund_history_locked
            from .settlement import SettlementError
            if posted and isinstance(posted.benefit_effects, dict) and TEAM_GRAB_CUTOVER_KEY in posted.benefit_effects:
                try:
                    verify_refund_history_locked(posted.pk)
                except ValidationError as exc:
                    raise SettlementError('双陪原取消退款凭证待核对') from exc
        from site_messages.order_customer_cancel_notice import prepare
        prepare(cancelled, refund=posted, receipt=receipt)
    from .models import OrderGrabReviewCancellation
    OrderGrabReviewCancellation.objects.filter(order=order, status='PENDING').update(
        status='CANCELLED', completed_at=timezone.now())
    from .notifier import notify_order_update
    transaction.on_commit(lambda: notify_order_update(cancelled))
    return 'CANCELLED'


def disqualified_winner(order, state, window: AllocationWindow):
    from .grab_receipt_probe import _db_clock
    now, precision, _ = _db_clock()
    if now - timedelta(microseconds=precision) >= window.total_upper:
        return cancel_round(order, state)
    if now + timedelta(microseconds=precision) >= window.total_lower:
        from .grab_review import mark_round_review
        mark_round_review(state, '首名失格时总等待截止区间尚不能确定')
        return 'REVIEW'
    reopen_locked(order, state, now)
    return 'REOPENED'


def reopen_locked(order, state, now):
    previous = state.round
    deadline = now + timedelta(seconds=previous.pool.window_seconds)
    total = max(previous.total_deadline, deadline)
    round_ = OrderGrabRound.objects.create(pool=previous.pool, number=previous.number + 1,
        opened_at=now, deadline=deadline, total_deadline=total, simultaneous_visibility=True)
    from .grab_round_opening import stage
    stage(round_)
    type(state).objects.create(round=round_)
    state.status = 'REOPENED'
    state.save(update_fields=['status', 'updated_at'])
    order.auto_cancel_at = total
    order.save(update_fields=['auto_cancel_at', 'updated_at'])
    if isinstance(state, OrderGrabTeamRoundState):
        from .grab_team_flow import enqueue
        transaction.on_commit(lambda: enqueue(order.pk, eta=deadline))
    else:
        from .grab_single_flow import enqueue
        transaction.on_commit(lambda: enqueue(order.pk, eta=deadline, expected_round_id=round_.pk))


def resolve_round(order_id, *, team, _cancel_only, expected_round_id):
    """Process committed receipts under the order lock; never infer unknown times."""
    if team:
        from . import grab_team_flow as flow
    else:
        from . import grab_single_flow as flow
    if not flow.enabled():
        return 'DISABLED'
    from .grab_receipt_probe import _db_clock, _effective_state
    from .grab_cutoff_watermark import enabled as watermark_enabled
    lifecycle = getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False)
    watermark = watermark_enabled()
    snapshot = None
    if (lifecycle or watermark) and not _cancel_only:
        if transaction.get_connection().in_atomic_block:
            raise RuntimeError('抢单分配必须使用独立的最外层事务')
        outcome = flow.resolve(order_id, _cancel_only=True, expected_round_id=expected_round_id)
        if outcome != 'NO_CANCELLATION':
            return outcome
    if watermark and not _cancel_only:
        from .grab_cutoff_watermark import seal
        try:
            sealed = seal(order_id, team=team, expected_round_id=expected_round_id)
            if sealed == 'STALE_ROUND':
                return sealed
            if sealed == 'REVIEW':
                return 'WAIT_WATERMARK_REVIEW'
        except ValueError:
            return 'WAIT_WATERMARK_REVIEW'
    if lifecycle and not _cancel_only:
        from .grab_allocation_lifecycle import capture
        snapshot = capture(order_id, team=team)
    with transaction.atomic(), ExitStack() as stack:
        try:
            book_admitted = admit_pending_grab_wallet(order_id)
        except WalletBookWritePaused:
            return 'WALLET_BOOK_WRITE_PAUSED'
        except WalletBookGateUnavailable:
            return 'WALLET_BOOK_GATE_UNAVAILABLE'
        if lifecycle and not _cancel_only:
            from club_accounts.provider_lifecycle import ProviderLifecycleError
            from .grab_allocation_lifecycle import lock
            try:
                lock(snapshot)
            except ProviderLifecycleError:
                return 'WAIT_LIFECYCLE_RETRY'
        lock_payroll_if_enabled()
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if not order:
            return 'NOT_FOUND'
        if expected_round_id is not None and locked_latest_round_id(order.pk) != expected_round_id:
            return 'STALE_ROUND'
        if order.status == Order.Status.PENDING:
            if settings.WALLET_BOOK_WRITE_GATE_ENABLED and not book_admitted:
                return 'WALLET_BOOK_GATE_UNAVAILABLE'
            from .applications import ApplicationError, _enter_assignment_scope
            try:
                _enter_assignment_scope(stack, order)
            except ApplicationError:
                return 'WAIT_POINTS_FUNDING_REVIEW'
        seats = 2 if team else 1
        if order.required_provider_count != seats:
            return 'WAIT_ROUND_REVIEW'
        try:
            state = latest_round_state(order.pk, seats=seats, lock=True)
        except GrabRoundReviewRequired as exc:
            from .grab_review import report_invalid_round
            report_invalid_round(order, exc)
            return 'WAIT_ROUND_REVIEW'
        if not state or state.status not in ('OPEN', 'PARKED') or order.status != Order.Status.PENDING:
            return state.status if state else 'NOT_FOUND'
        now, precision, _ = _db_clock()
        from .grab_clock_contract import production_enabled
        if production_enabled():
            try:
                from .grab_round_opening import cutoff_bounds
                window_upper = cutoff_bounds(state.round, 'OPEN')[1]
                total_lower, total_upper = cutoff_bounds(state.round, 'PARKED')
            except ValueError:
                return 'WAIT_OPENING_REVIEW'
        else:
            window_upper = state.round.deadline
            total_lower = total_upper = state.round.total_deadline
        query = OrderGrabReceiptProbe.objects.select_for_update().filter(round=state.round).order_by('pk')
        if not team:
            from django.db.models import Prefetch
            query = query.prefetch_related(Prefetch('single_admission',
                queryset=OrderGrabSingleAdmission.objects.select_for_update()))
        # The cancellation-only pass does not hold lifecycle locks. Avoid
        # locking joined account rows before the normal lifecycle lock order.
        if not _cancel_only:
            query = query.select_related('actor', 'round__pool__order', 'pass_evidence')
        rows = list(query)
        relevant = [row for row in rows if row.round_phase == state.status
                    or (state.status == 'OPEN' and row.round_phase == 'PARKED'
                        and (row.kind == 'BOSS_CANCEL' or (team and row.kind == 'WITHDRAW')))]
        classified = {row.pk: _effective_state(row, getattr(row, 'pass_evidence', None)) for row in relevant}
        cancellation = next((row for row in relevant if row.kind == 'BOSS_CANCEL' and classified[row.pk] == 'BEFORE'), None)
        if cancellation:
            return cancel_round(order, state, receipt=cancellation)
        from .models import OrderGrabReviewCancellation
        if OrderGrabReviewCancellation.objects.filter(order=order, status='PENDING').exists():
            return 'WAIT_REVIEW'
        if any(value in ('PENDING', 'REVIEW') for value in classified.values()):
            if _cancel_only and watermark:
                return 'NO_CANCELLATION'
            return 'WAIT_REVIEW'
        if _cancel_only:
            return 'NO_CANCELLATION'
        if watermark_enabled() and (state.status == 'PARKED'
                                    or now - timedelta(microseconds=precision) > window_upper):
            from .grab_cutoff_watermark import verify
            try:
                if not verify(state.round, rows, observed_at=now, precision_us=precision):
                    return 'WAIT_WATERMARK_REVIEW'
            except ValueError:
                return 'WAIT_WATERMARK_REVIEW'
        if lifecycle:
            from .grab_allocation_lifecycle import accounts_unchanged, matches
            if not matches(snapshot, state, team=team) or not accounts_unchanged(snapshot):
                return 'WAIT_LIFECYCLE_RETRY'
        ready = [row for row in relevant if classified[row.pk] == 'BEFORE']
        if team and not flow.apply_withdrawals(state, ready):
            return 'WAIT_APPLY'
        earliest = now - timedelta(microseconds=precision)
        if state.status == 'OPEN' and earliest <= window_upper:
            return 'WAIT'
        window = AllocationWindow(earliest, total_lower, total_upper, lifecycle)
        if team:
            return flow.allocate_locked(order, state, rows, window)
        return flow.allocate_locked(order, state, rows, window, [row.pk for row in ready])
