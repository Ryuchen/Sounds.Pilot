from django.db.models import Case, CharField, Exists, OuterRef, Q, Value, When

from .direct_payment_models import DirectPaymentIntent
from .models import OrderStatusLog


def order_source_expression():
    """Derive source from creation facts, never from the dispatch route."""
    create_logs = OrderStatusLog.objects.filter(order_id=OuterRef('pk'), action=OrderStatusLog.Action.CREATE)
    staff_created = Exists(create_logs.filter(operator_account__account_type='STAFF'))
    boss_created = Exists(create_logs.filter(operator_account__account_type='BOSS'))
    reservation_created = Exists(create_logs.filter(reason__startswith='预约转单：'))
    direct_created = Exists(DirectPaymentIntent.objects.filter(order_id=OuterRef('pk')))
    return Case(
        When(Q(is_gift_snapshot=True) | Q(source_order_id__isnull=False), then=Value('GIFT')),
        When(Q(reservation__isnull=False) | reservation_created, then=Value('RESERVATION')),
        When(staff_created, then=Value('STAFF_MANUAL')),
        When(boss_created | direct_created, then=Value('BOSS_H5')),
        default=Value(None),
        output_field=CharField(max_length=16),
    )
