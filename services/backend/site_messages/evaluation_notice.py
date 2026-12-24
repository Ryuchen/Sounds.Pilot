"""Deliver an evaluation reminder from the original completed-order evaluation."""
from stores.db import transaction

from .delivery import DeliveryDecision, account_matches_cycle, deliver_order_event
from .models import EvaluationNotice, LowRatingNotice
from .order_cycle import recipient_cycle


def record(evaluation, order):
    model = LowRatingNotice if evaluation.is_low_rating else EvaluationNotice
    intent = model.objects.create(evaluation=evaluation, account_id=evaluation.provider_account_id,
        business_cycle=recipient_cycle(order, evaluation.provider_account_id), title='收到新的服务评价',
        preview=f'「{order.service_name_snapshot}」收到评价，可在订单中查看并回复'[:255])
    transaction.on_commit(lambda: deliver(intent.pk, model=model), robust=True)


def schedule(evaluation, order):
    from .utils import create_cycle_message
    account_id = evaluation.provider_account_id
    cycle = recipient_cycle(order, account_id)
    user_id, order_id = evaluation.provider_id, order.pk
    preview = f'「{order.service_name_snapshot}」收到评价，可在订单中查看并回复'
    transaction.on_commit(lambda: create_cycle_message(recipient_id=user_id, recipient_account_id=account_id,
        recipient_business_cycle=cycle, title='收到新的服务评价', preview=preview,
        msg_type='ORDER', related_order_id=order_id), robust=True)


def deliver(intent_id, *, model=EvaluationNotice):

    def evaluate(intent, ctx):
        account, order, evaluation = ctx
        cycle = intent.business_cycle
        valid = bool(
            order and evaluation and evaluation.voided_at is None
            and evaluation.is_low_rating == (model is LowRatingNotice)
            and evaluation.provider_account_id == intent.account_id and intent.account_id
            and recipient_cycle(order, intent.account_id) == cycle
            and account_matches_cycle(account, cycle, account_type='PROVIDER')
        )
        if not valid:
            return DeliveryDecision.skip('评价来源不可核验或收件账号周期已变化')
        return DeliveryDecision.order_notice(intent, account, order, recipient_id=evaluation.provider_id)

    deliver_order_event(intent_id, model, 'evaluation', evaluate)
