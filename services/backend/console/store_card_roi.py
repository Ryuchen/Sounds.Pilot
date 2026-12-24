"""Operating cost from a single original provider's posted card-service income."""
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db.models import Exists, OuterRef, Q
from rest_framework.exceptions import ValidationError

from orders.models import Order
from orders.settlement import SettlementError
from orders.store_card_evidence import verified_card_settlement
from wallet.models import Transaction

from .roi_period import CARD_PRINCIPAL_ORDER


def card_cost_orders(order_ids, start, end):
    credits = Transaction.objects.filter(order_id=OuterRef('pk'), created_at__gte=start, created_at__lt=end,
                                         tx_type__in=('INCOME', 'SHOP_INCOME'))
    return Order.objects.filter(CARD_PRINCIPAL_ORDER, direct_payment__isnull=True, is_gift_snapshot=False).filter(
        Q(pk__in=order_ids) | Q(settled_at__gte=start, settled_at__lt=end) | Q(Exists(credits)))


def costs(order, start, end):
    """Return one verified cost event, timed by the actual credit."""
    try:
        _, credit, _ = verified_card_settlement(order)
    except (ValidationError, SettlementError, ValueError, ObjectDoesNotExist, MultipleObjectsReturned):
        return None
    return {'provider': credit.amount if credit and start <= credit.created_at < end else 0,
            'referral': 0, 'gift_compensation': 0}
