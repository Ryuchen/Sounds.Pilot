"""Shared transactional delivery, idempotency, and recovery helpers for site_messages notices."""
from dataclasses import dataclass
from typing import Any, Callable, Optional

from django.utils import timezone
from stores.db import transaction


@dataclass(frozen=True)
class DeliveryDecision:
    """Explicit outcome returned by per-notice provenance and eligibility evaluation."""

    action: str
    reason: str = ''
    account: Any = None
    business_cycle: Optional[int] = None
    title: str = ''
    preview: str = ''
    msg_type: str = 'SYSTEM'
    recipient_id: Optional[int] = None
    detail: str = ''
    action_url: str = ''
    related_order_id: Optional[int] = None
    assignment_alert: Optional[bool] = None

    @classmethod
    def send(
        cls,
        *,
        account,
        business_cycle: int,
        title: str,
        preview: str = '',
        msg_type: str = 'SYSTEM',
        recipient_id: Optional[int] = None,
        detail: str = '',
        action_url: str = '',
        related_order_id: Optional[int] = None,
        assignment_alert: Optional[bool] = None,
    ) -> 'DeliveryDecision':
        return cls(
            action='send',
            account=account,
            business_cycle=business_cycle,
            title=title,
            preview=preview,
            msg_type=msg_type,
            recipient_id=recipient_id,
            detail=detail,
            action_url=action_url,
            related_order_id=related_order_id,
            assignment_alert=assignment_alert,
        )

    @classmethod
    def order_notice(cls, intent, account, order, *, recipient_id=None, detail='', action_url='', assignment_alert=None):
        return cls.send(account=account, business_cycle=intent.business_cycle, msg_type='ORDER',
                        title=intent.title, preview=intent.preview, related_order_id=order.pk,
                        recipient_id=recipient_id, detail=detail, action_url=action_url, assignment_alert=assignment_alert)

    @classmethod
    def skip(cls, reason: str) -> 'DeliveryDecision':
        return cls(action='skip', reason=reason)

    @classmethod
    def review(cls, reason: str) -> 'DeliveryDecision':
        return cls(action='review', reason=reason)

    @classmethod
    def defer(cls) -> 'DeliveryDecision':
        return cls(action='defer')


def require_atomic(error_message: str) -> None:
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(error_message)


def account_matches_cycle(
    account,
    cycle,
    *,
    account_type: Optional[str] = None,
    account_types: Optional[tuple[str, ...]] = None,
    require_login: bool = False,
) -> bool:
    if type(cycle) is not int or cycle <= 0 or not account:
        return False
    if account_type is not None and account.account_type != account_type:
        return False
    if account_types is not None and account.account_type not in account_types:
        return False
    if not account.license_membership_active or account.business_cycle != cycle:
        return False
    if require_login and (not account.is_active or not account.can_login):
        return False
    return True


def record_intent(
    model,
    *,
    lookup: dict,
    defaults: dict,
    mismatch_error: Optional[str] = None,
    schedule: Optional[Callable[[int], Any]] = None,
    only_if_created: bool = False,
):
    intent, created = model.objects.get_or_create(**lookup, defaults=defaults)
    if not created and mismatch_error and any(getattr(intent, key) != value for key, value in defaults.items()):
        raise ValueError(mismatch_error)
    if schedule is not None and (created or not only_if_created):
        transaction.on_commit(lambda pk=intent.pk: schedule(pk), robust=True)
    return intent, created


def _create_and_notify(decision: DeliveryDecision, *, notifier=None):
    from .models import Message
    if notifier is None:
        from .notifier import notify_messages_after_commit as notifier

    kwargs = {
        'recipient_account': decision.account,
        'recipient_business_cycle': decision.business_cycle,
        'type': decision.msg_type,
        'title': str(decision.title)[:100],
        'preview': str(decision.preview)[:255],
    }
    if decision.recipient_id is not None:
        kwargs['recipient_id'] = decision.recipient_id
    if decision.detail:
        kwargs['detail'] = decision.detail
    if decision.action_url:
        kwargs['action_url'] = decision.action_url[:255]
    if decision.related_order_id is not None:
        kwargs['related_order_id'] = decision.related_order_id
    if decision.assignment_alert is not None:
        kwargs['assignment_alert'] = bool(decision.assignment_alert)

    message = Message.objects.create(**kwargs)
    notify_kwargs = {'business_cycle': decision.business_cycle}
    if decision.assignment_alert is not None:
        notify_kwargs['assignment_message_id'] = message.pk if decision.assignment_alert else None
    notifier(decision.account.pk, **notify_kwargs)
    return message


def _apply_intent_decision(intent, decision: DeliveryDecision, *, status_tracked: bool, notifier=None) -> None:
    if decision.action == 'send':
        intent.message = _create_and_notify(decision, notifier=notifier)
        if status_tracked:
            intent.status = 'SENT'
    elif decision.action == 'review':
        if not status_tracked:
            raise ValueError('Non-status intent cannot transition to REVIEW')
        intent.status = 'REVIEW'
        intent.note = decision.reason
    elif decision.action == 'skip':
        if status_tracked:
            intent.status = 'SKIPPED'
            intent.note = decision.reason
        else:
            intent.skipped_reason = decision.reason
    else:
        raise ValueError(f'Unsupported delivery decision action: {decision.action}')

    intent.completed_at = timezone.now()
    update_fields = (
        ['status', 'note', 'message', 'completed_at']
        if status_tracked else ['message', 'skipped_reason', 'completed_at']
    )
    intent.save(update_fields=update_fields)


def deliver_intent(
    intent_id,
    *,
    model,
    initial_fields: tuple[str, ...],
    lock_targets: Callable[[dict], tuple[Any, Any]],
    evaluate: Callable[[Any, Any], Optional[DeliveryDecision]],
    status_tracked: bool = False,
    notifier=None,
):
    """Deliver one persisted notice intent under atomic row locking and idempotent completion."""
    initial = model.objects.filter(pk=intent_id).values(*initial_fields).first()
    if not initial:
        return None
    with transaction.atomic():
        intent, context = lock_targets(initial)
        if not intent:
            return None
        if status_tracked:
            if intent.status != 'PENDING':
                return None
        elif intent.completed_at:
            return None
        decision = evaluate(intent, context)
        if decision is None or decision.action == 'defer':
            return None
        _apply_intent_decision(intent, decision, status_tracked=status_tracked, notifier=notifier)
        return intent


def deliver_order_event(intent_id, model, source, evaluate, *, order_path='order', status_tracked=False):
    """只用于依次锁定收件账号、订单、业务凭证和通知的投递。"""
    from club_accounts.models import ClubAccount
    from orders.models import Order

    field = model._meta.get_field(source)
    events = field.related_model.objects

    def lock_targets(initial):
        account = ClubAccount.objects.select_for_update().filter(pk=initial['account_id']).first()
        event_id = initial[field.attname]
        order_id = events.filter(pk=event_id).values_list(f'{order_path}_id', flat=True).first()
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        event = events.select_for_update().filter(pk=event_id, **{order_path: order}).first() if order else None
        intent = model.objects.select_for_update().filter(pk=intent_id, **initial).first()
        return intent, (account, order, event)

    return deliver_intent(intent_id, model=model, initial_fields=('account_id', field.attname),
                          lock_targets=lock_targets, evaluate=evaluate, status_tracked=status_tracked)


def deliver_delivery_record(
    *,
    lock_and_get_or_create: Callable[[], tuple[Any, bool, Any]],
    evaluate: Callable[[Any], Optional[DeliveryDecision]],
    logger=None,
    error_message: str = '',
    error_args: tuple = (),
    notifier=None,
):
    """Create at most one delivery row for a committed source fact, logging unexpected failures if requested."""
    def _run():
        with transaction.atomic():
            delivery, created, context = lock_and_get_or_create()
            if not delivery or not created:
                return None
            decision = evaluate(context)
            if decision is None or decision.action == 'defer':
                return None
            if decision.action == 'send':
                delivery.message = _create_and_notify(decision, notifier=notifier)
                delivery.save(update_fields=['message'])
            elif decision.action == 'skip':
                delivery.skipped_reason = decision.reason
                delivery.save(update_fields=['skipped_reason'])
            else:
                raise ValueError(f'Unsupported delivery record action: {decision.action}')
            return delivery

    if logger is None:
        return _run()
    try:
        return _run()
    except Exception:
        logger.exception(error_message, *error_args)
        return None


def deliver_intent_batch(
    *,
    intents,
    deliver_item: Callable[[int, Any], Any],
    finalize_batch: Callable[[], Any],
    logger,
    item_error_message: str,
    item_error_args: Callable[[int, Any], tuple],
    batch_error_message: str,
    batch_error_args: tuple = (),
) -> None:
    """Deliver a list of indexed notice intents independently and mark the batch complete once all finish."""
    if not isinstance(intents, list) or not intents:
        return
    for position, intent in enumerate(intents):
        try:
            deliver_item(position, intent)
        except Exception:
            logger.exception(item_error_message, *item_error_args(position, intent))
    try:
        with transaction.atomic():
            finalize_batch()
    except Exception:
        logger.exception(batch_error_message, *batch_error_args)


def refresh_sent_messages(queryset, resolve_content, *, atomic_error: Optional[str] = None, notifier=None) -> None:
    """Update title and preview on already-sent notice messages and re-notify recipients."""
    if atomic_error:
        require_atomic(atomic_error)
    if notifier is None:
        from .notifier import notify_messages_after_commit as notifier
    for notice in queryset.select_for_update().select_related('message'):
        content = resolve_content(notice)
        if not content:
            continue
        title, preview = content
        notice.message.title = str(title)[:100]
        notice.message.preview = str(preview)[:255]
        notice.message.save(update_fields=['title', 'preview'])
        notifier(notice.account_id, business_cycle=notice.business_cycle)
