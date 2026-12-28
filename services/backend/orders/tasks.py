"""订单异步任务。

- auto_cancel_pending_order：下单后定时检查是否超时未接单，超时则自动取消并退款
- check_pending_timeouts：兜底任务（Celery beat 定时调用，扫描所有过期 PENDING 订单）
"""
from celery import shared_task
from django.conf import settings
from django.utils import timezone

from .models import Order


@shared_task
def award_continuations():
    from wallet.book_write_gate import WalletBookGateUnavailable, WalletBookWritePaused
    from .continuations import award_one, enabled, record_reward_failure
    from .models import OrderContinuation, OrderContinuationReward
    import logging
    if not enabled():
        return 0
    ids = (OrderContinuation.objects.filter(status='VERIFIED', rewards__isnull=True)
        .exclude(reward_state__in=('PAID', 'INELIGIBLE')).order_by('pk').values_list('pk', flat=True).iterator(chunk_size=200))
    count = 0
    for pk in ids:
        try:
            count += int(award_one(pk))
        except WalletBookWritePaused:
            break
        except WalletBookGateUnavailable:
            raise
        except Exception as exc:
            logging.getLogger(__name__).exception('续单奖励待核对 claim_id=%s', pk)
            try:
                record_reward_failure(pk, exc)
            except WalletBookWritePaused:
                break
    from .continuation_notices import deliver
    pending = OrderContinuationReward.objects.filter(notice_completed_at__isnull=True).order_by('pk').values_list('pk', flat=True)
    for pk in pending.iterator(chunk_size=200):
        try:
            deliver(pk)
        except Exception:
            logging.getLogger(__name__).exception('续单奖励通知待恢复 reward_id=%s', pk)
    return count


@shared_task
def expire_reservations() -> int:
    from .reservation_expiration import expire_due_reservations
    return expire_due_reservations()


@shared_task
def expire_staff_auditions() -> int:
    from .staff_auditions import expire_due_auditions
    return expire_due_auditions()


@shared_task
def recover_room_image_uploads():
    from .room_image_recovery import recover_stale_uploads
    return recover_stale_uploads()


@shared_task
def auto_confirm_room_orders():
    from .room_auto_confirmation import process_due
    return process_due()


@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def auto_cancel_pending_order(self, order_id: int) -> str:
    """超时自动取消 PENDING 订单。

    幂等：仅当订单仍处于 PENDING 状态时才执行取消。
    """
    from .grab_single_flow import applies, resolve
    if applies(order_id):
        return resolve(order_id).lower()
    from .grab_team_flow import applies as team_applies, resolve as resolve_team
    if team_applies(order_id):
        return resolve_team(order_id).lower()
    from .models import OrderGrabPoolOpeningIntent
    if OrderGrabPoolOpeningIntent.objects.filter(order_id=order_id, order__grab_pool_snapshot__isnull=True).exists():
        return 'pending_grab_opening'
    from wallet.book_write_gate import WalletBookWritePaused
    from .timeout import cancel_expired_wallet_order

    try:
        current = Order.objects.only('id', 'status', 'auto_cancel_at').get(id=order_id)
    except Order.DoesNotExist:
        return 'order_not_found'

    if current.status != Order.Status.PENDING:
        return f'skip:status={current.status}'

    # 双重保险：检查超时时间是否真的到了
    if current.auto_cancel_at and current.auto_cancel_at > timezone.now():
        # 任务被提前触发，重新调度
        delta = (current.auto_cancel_at - timezone.now()).total_seconds()
        raise self.retry(countdown=max(1, int(delta)))


    try:
        return 'cancelled' if cancel_expired_wallet_order(order_id) else 'skip'
    except WalletBookWritePaused:
        return 'wallet_book_paused'


@shared_task
def check_pending_timeouts() -> int:
    """扫描所有过期 PENDING 订单并触发自动取消。

    用于 Celery beat 定时兜底（例如每分钟）；也可被 management command 调用。

    Returns:
        本轮到期候选数量；不代表任务已执行或退款成功。
    """
    import logging

    def enqueue_candidate(task, *args):
        try:
            task.delay(*args)
        except Exception:
            # A broker error can happen before or after acceptance. Keep the
            # persisted business state unchanged and retry in the next scan.
            logging.getLogger(__name__).exception(
                '订单恢复任务入队结果未确认 task=%s args=%s', task.name, args)

    from .timeout import expired_order_candidates
    if getattr(settings, 'GRAB_COMMITTED_OPENING_ENABLED', False):
        from .models import OrderGrabPoolOpeningIntent
        pending = OrderGrabPoolOpeningIntent.objects.filter(
            state__in=['PENDING', 'OBSERVED'], order__status=Order.Status.PENDING,
            order__grab_pool_snapshot__isnull=True).order_by('pk').values_list('order_id', flat=True)
        for order_id in pending.iterator(chunk_size=200):
            enqueue_candidate(open_committed_grab_order, order_id)
    from .grab_single_flow import enabled
    from django.db.models import Q
    from .grab_clock_contract import production_enabled
    if production_enabled():
        from .models import OrderGrabReceiptProbe
        from .grab_receipt_probe import _db_clock
        # Recover receipt classification independently of the order's current status.
        waiting_rounds = (OrderGrabReceiptProbe.objects.filter(
            state='WAIT_OPENING', round__opening_evidence__state='OBSERVED')
            .order_by().values_list('round_id', flat=True).distinct())
        for round_id in waiting_rounds.iterator(chunk_size=200):
            enqueue_candidate(recover_grab_opening_waiters, round_id)
        clock_now, _, _ = _db_clock()
    else:
        clock_now = timezone.now()
    due_rounds = (Q(status='OPEN', round__deadline__lte=clock_now)
                  | Q(status='PARKED', round__total_deadline__lte=clock_now))
    # A worker may stop after the receipt commits but before its immediate
    # resolver runs. Retry persisted cancellations even before cutoff and
    # completed post-window candidates while the order is still parked.
    committed_cancel = (
        Q(status='OPEN', round__receipt_probes__round_phase__in=['OPEN', 'PARKED'],
          round__receipt_probes__kind='BOSS_CANCEL', round__receipt_probes__state='BEFORE')
        | Q(status='PARKED', round__receipt_probes__round_phase='PARKED',
            round__receipt_probes__kind='BOSS_CANCEL', round__receipt_probes__state='BEFORE'))
    if enabled():
        from .models import OrderGrabSingleRoundState
        parked_candidate = Q(status='PARKED', round__receipt_probes__round_phase='PARKED',
            round__receipt_probes__kind='SINGLE', round__receipt_probes__state='BEFORE',
            round__receipt_probes__single_admission__status='ACTIVE')
        due = OrderGrabSingleRoundState.objects.filter(due_rounds | committed_cancel | parked_candidate,
            round__pool__order__status=Order.Status.PENDING).values_list('round__pool__order_id', 'round_id').distinct()
        for order_id, round_id in due:
            enqueue_candidate(finalize_single_grab, order_id, round_id)
    from .grab_team_flow import enabled as team_enabled
    if team_enabled():
        from .models import OrderGrabTeamRoundState
        parked_candidate = (Q(status='PARKED', round__receipt_probes__round_phase='PARKED',
            round__receipt_probes__kind='CONFIRM', round__receipt_probes__state='BEFORE')
            | Q(status='PARKED', round__receipt_probes__round_phase='PARKED',
                round__receipt_probes__kind='WITHDRAW', round__receipt_probes__state='BEFORE',
                round__receipt_probes__withdrawn_team__isnull=True))
        due = OrderGrabTeamRoundState.objects.filter(due_rounds | committed_cancel | parked_candidate,
            round__pool__order__status=Order.Status.PENDING).values_list('round__pool__order_id', flat=True).distinct()
        for order_id in due:
            enqueue_candidate(finalize_team_grab, order_id)
    expired_ids = list(expired_order_candidates().values_list('id', flat=True))
    for order_id in expired_ids:
        enqueue_candidate(auto_cancel_pending_order, order_id)
    return len(expired_ids)


@shared_task
def recover_grab_opening_waiters(round_id):
    """Resume durable receipts only after the real activation was observed."""
    from .grab_round_opening import _resume_waiting
    _resume_waiting(round_id)


@shared_task
def open_committed_grab_order(order_id):
    from .grab_opening_intent import open_committed_payment
    return open_committed_payment(order_id)


@shared_task
def finalize_single_grab(order_id, expected_round_id=None):
    from .grab_single_flow import resolve
    if expected_round_id is None:
        # Legacy queue messages carry only the order ID. Bind them to round one.
        from .models import OrderGrabRound
        expected_round_id = OrderGrabRound.objects.filter(pool__order_id=order_id, number=1).values_list('pk', flat=True).first()
        if expected_round_id is None:
            return 'NOT_FOUND'
    return resolve(order_id, expected_round_id=expected_round_id)


@shared_task
def finalize_team_grab(order_id, expected_round_id=None):
    from .grab_team_flow import resolve
    return resolve(order_id, expected_round_id=expected_round_id)


@shared_task
def send_kook_dispatch(record_id: int) -> str:
    from .dispatching import deliver_dispatch
    return deliver_dispatch('KOOK', record_id)


@shared_task
def send_wecom_dispatch(record_id: int) -> str:
    from .dispatching import deliver_dispatch
    return deliver_dispatch('WECOM', record_id)


@shared_task
def recover_pool_group_dispatch() -> int:
    from .grab_group_recovery import recover_due
    return recover_due()
