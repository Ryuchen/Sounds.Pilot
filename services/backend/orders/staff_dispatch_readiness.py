"""Staff queue candidates require full quote verification on direct payments."""
from django.db.models import Case, Exists, F, OuterRef, Q, When
from django.utils import timezone

from .models import Order, OrderProvider
from .team_rules import required_team_size


# D93 新单进池，待跟进不代表可直接指派。
DIRECT_ASSIGNMENT_BLOCK = "客服安排的新单由抢单池自动分发，不能直接指定陪玩；已安排订单请使用改派或转单流程"


def staff_dispatch_filters(*, now):
    from .direct_payment import test_domain_available
    team = (Q(escort_mode=Order.EscortMode.DOUBLE) | Q(required_provider_count=2)
            | Q(escort_mode=Order.EscortMode.SINGLE, required_provider_count__isnull=True,
                gameplay_snapshot__fulfillment_provider_count=2)
            | (Q(escort_mode=Order.EscortMode.SINGLE, required_provider_count__isnull=True,
                 gameplay_snapshot__billing_provider_count=2)
               & ~Q(gameplay_snapshot__has_key='fulfillment_provider_count')))
    any_provider = Exists(OrderProvider.objects.filter(order_id=OuterRef('pk')))
    payment_candidate = Q(direct_payment__isnull=True)
    if test_domain_available():
        payment_candidate |= Q(
            direct_payment__status='PAID', direct_payment__evidence_risk_at__isnull=True,
            direct_payment__fee_quote__contract_version='FEE_QUOTE_V2',
            direct_payment__fee_quote__service_units=F('amount'),
            direct_payment__fee_quote__total_fen=F('direct_payment__amount_fen'),
        )
    base = (
        Q(dispatch_route=Order.DispatchRoute.STAFF,
          status=Order.Status.PENDING, payment_status=Order.PaymentStatus.PAID,
          provider__isnull=True, provider_account__isnull=True)
        & (Q(auto_cancel_at__isnull=True) | Q(auto_cancel_at__gt=now))
    )
    # 老单快照缺键时 JSON 比较会返回 SQL NULL，CASE 与 required_team_size 一样回落单陪。
    assigned_team = Case(When(team, then=any_provider), default=False)
    return base, base & ~assigned_team & payment_candidate


def staff_queue_ready(order, *, now=None):
    if (order.dispatch_route != Order.DispatchRoute.STAFF
            or order.status != Order.Status.PENDING or order.payment_status != Order.PaymentStatus.PAID
            or order.provider_id or order.provider_account_id
            or (order.auto_cancel_at and order.auto_cancel_at <= (now or timezone.now()))):
        return False
    size = required_team_size(order)
    if size not in (1, 2):
        return False
    if size == 2 and order.providers.exists():
        return False
    from .direct_payment_models import DirectPaymentIntent
    from .direct_payment_quote import quote_matches_intent
    if 'direct_payment' in order._state.fields_cache:
        intent = order._state.fields_cache['direct_payment']
    else:
        intent = DirectPaymentIntent.objects.filter(order=order).first()
    return (intent is None or (intent.status == DirectPaymentIntent.Status.PAID
            and intent.evidence_risk_at is None and quote_matches_intent(intent, order)))
