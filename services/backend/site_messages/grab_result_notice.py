"""Recover committed grab results without repeating allocation."""
import logging

from django.utils import timezone
from stores.db import transaction

from .delivery import (
    DeliveryDecision,
    account_matches_cycle,
    deliver_delivery_record,
    deliver_intent_batch,
)

log = logging.getLogger(__name__)


def _provider_source(state, intent, account_id, cycle, team):
    from orders.models import OrderGrabSingleAdmission, OrderGrabTeamDraft
    from .grab_cycle import receipt_cycle, team_cycle
    if team:
        draft = OrderGrabTeamDraft.objects.filter(pk=intent.get('team_id'), round_id=state.round_id).first()
        return (draft and account_id in (draft.captain_id, draft.partner_id)
                and team_cycle(draft, account_id) == cycle
                and bool(intent.get('assignment_alert')) == (state.winner_id == draft.pk))
    admission = OrderGrabSingleAdmission.objects.select_related('receipt').filter(
        receipt_id=intent.get('receipt_id'), round_id=state.round_id, account_id=account_id).first()
    return (admission and receipt_cycle(admission.receipt, account_id, round_id=state.round_id, kind='SINGLE') == cycle
            and bool(intent.get('assignment_alert')) == (state.winner_id == admission.receipt_id))


def _winner_matches(state, assignments, operator_id, team):
    from .grab_cycle import receipt_cycle, team_cycle
    winner = state.winner
    if not winner:
        return False
    if team:
        members = {winner.captain_id, winner.partner_id}
        return (winner.round_id == state.round_id and operator_id == winner.captain_id
                and len(members) == len(assignments) == 2 and {row[0] for row in assignments} == members
                and all(cycle and team_cycle(winner, pk) == cycle for pk, cycle in assignments))
    cycle = receipt_cycle(winner, winner.actor_id, round_id=state.round_id, kind='SINGLE')
    return cycle and operator_id == winner.actor_id and assignments == [(winner.actor_id, cycle)]


def _deliver_one(state_model, state_id, position, intent, team):
    from club_accounts.models import ClubAccount
    from orders.models import Order

    hint = state_model.objects.filter(pk=state_id).values('round__pool__order_id').first()
    if not hint:
        return

    def lock_and_get_or_create():
        order = Order.objects.select_for_update().filter(pk=hint['round__pool__order_id']).first()
        account_id = intent.get('account_id') if isinstance(intent, dict) else None
        account = (ClubAccount.objects.select_for_update().filter(pk=account_id).first()
                   if type(account_id) is int and account_id > 0 else None)
        state = state_model.objects.select_for_update().filter(
            pk=state_id, status__in=('ASSIGNED', 'REOPENED')).first()
        if (not state or not isinstance(state.notification_intents, list)
                or position >= len(state.notification_intents) or state.notification_intents[position] != intent):
            return None, False, None
        delivery, created = state.notice_deliveries.get_or_create(position=position)
        return delivery, created, (order, account_id, account, state)

    def evaluate(ctx):
        order, account_id, account, state = ctx
        cycle = intent.get('business_cycle') if isinstance(intent, dict) else None
        role = intent.get('account_type') if isinstance(intent, dict) else None
        source_ok = False
        if role == 'PROVIDER':
            source_ok = _provider_source(state, intent, account_id, cycle, team)
        elif role == 'BOSS':
            source_ok = bool(
                order and state.status == 'ASSIGNED' and state.winner_id
                and order.customer_account_id == account_id and order.customer_id == intent.get('user_id')
                and order.business_cycle == cycle
            )
        if not source_ok or not order or not account_matches_cycle(account, cycle, account_type=role):
            return DeliveryDecision.skip('原抢单来源不可核验或收件账号周期已变化')
        if state.status == 'ASSIGNED' and (role == 'BOSS' or intent.get('assignment_alert') is True):
            assignments = list(order.providers.filter(released_at__isnull=True).values_list(
                'provider_account_id', 'provider_business_cycle'))
            logs = list(order.status_logs.filter(created_at__lte=state.updated_at).order_by('-pk')[:1])
            proof = (logs and logs[0].action == 'GRAB' and logs[0].from_status == 'PENDING'
                     and logs[0].to_status == 'GRABBED'
                     and _winner_matches(state, assignments, logs[0].operator_account_id, team))
            changed = bool(logs and order.status_logs.filter(
                pk__gt=logs[0].pk, action__in=('REJECT', 'TRANSFER', 'CANCEL', 'REFUND')).exists())
            if (not proof or changed or order.status not in (Order.Status.GRABBED, Order.Status.IN_SERVICE)
                    or order.payment_status != Order.PaymentStatus.PAID
                    or (role == 'PROVIDER' and order.status != Order.Status.GRABBED)):
                return DeliveryDecision.skip('分配事实、原席位或当前订单状态待核对')
        elif state.status == 'REOPENED':
            latest = state_model.objects.filter(round__pool_id=state.round.pool_id).order_by(
                '-round__number').first()
            if (order.status != Order.Status.PENDING or order.payment_status != Order.PaymentStatus.PAID
                    or not latest or latest.round.number <= state.round.number
                    or latest.status not in ('OPEN', 'PARKED')):
                return DeliveryDecision.skip('重开轮次已结束或订单状态已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='ORDER',
            recipient_id=intent.get('user_id'),
            title=str(intent.get('title', '')),
            preview=str(intent.get('preview', '')),
            related_order_id=order.pk,
            assignment_alert=intent.get('assignment_alert') is True,
        )

    deliver_delivery_record(lock_and_get_or_create=lock_and_get_or_create, evaluate=evaluate)


def deliver(state_id, *, team=False):
    from orders.models import OrderGrabSingleRoundState, OrderGrabTeamRoundState
    from .models import GrabResultNoticeBatch, GrabTeamResultNoticeBatch

    state_model = OrderGrabTeamRoundState if team else OrderGrabSingleRoundState
    batch_model = GrabTeamResultNoticeBatch if team else GrabResultNoticeBatch

    state = state_model.objects.filter(pk=state_id, status__in=('ASSIGNED', 'REOPENED')).first()
    intents = state.notification_intents if state else None

    def finalize_batch():
        locked = state_model.objects.select_for_update().filter(pk=state_id).first()
        if not locked or locked.notification_intents != intents:
            return
        positions = set(locked.notice_deliveries.values_list('position', flat=True))
        if positions == set(range(len(intents))):
            batch, _ = batch_model.objects.get_or_create(state=locked)
            if not batch.completed_at:
                batch.completed_at = timezone.now()
                batch.save(update_fields=['completed_at'])

    deliver_intent_batch(
        intents=intents,
        deliver_item=lambda position, intent: _deliver_one(state_model, state_id, position, intent, team),
        finalize_batch=finalize_batch,
        logger=log,
        item_error_message='抢单结果通知待恢复 state=%s position=%s',
        item_error_args=lambda position, _intent: (state_id, position),
        batch_error_message='抢单结果通知批次待恢复 state=%s',
        batch_error_args=(state_id,),
    )


def schedule(state_id, *, team=False):
    transaction.on_commit(lambda: deliver(state_id, team=team), robust=True)
