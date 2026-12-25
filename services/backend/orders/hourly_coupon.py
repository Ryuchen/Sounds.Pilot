"""Payment-time snapshot of a single-provider hourly reservation threshold coupon.

A single-provider hourly threshold coupon reuses the existing
``SharedHourlyCouponPayment`` ledger row as its immutable payment-time snapshot.
One payment has at most one such row (OneToOne primary key), and single- and
double-provider hourly coupons are mutually exclusive by order mode. Ordinary
coupon payments never read or write this table, so there is no side effect.
"""
from django.core import signing
from rest_framework.exceptions import ValidationError

from coupons.models import Coupon, SharedHourlyCouponPayment
from stores.context import current_store
from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
from .points_coupon_payment import capture as redeemed_coupon, verify_facts
from .reservation_pricing import HOURLY_UNITS
from .settlement import SettlementError


SALT = 'orders.single-hourly-coupon.v1'
KIND = 'SINGLE_HOURLY_THRESHOLD_V1'


def capture(order, payment, reservation, coupon):
    if (not coupon or coupon.coupon.discount_type != Coupon.DiscountType.THRESHOLD
            or order.required_provider_count != 1 or order.escort_mode != order.EscortMode.SINGLE
            or order.price_unit_snapshot not in HOURLY_UNITS or not order.coupon_discount
            or order.boss_discount or order.promo_discount or order.promotion_id
            or not reservation or reservation.order_id != order.pk):
        return
    try:
        coupon_facts = redeemed_coupon(order, coupon)
    except ValidationError:
        return
    store = current_store()
    if not store or order._state.db != store.database_alias:
        return
    facts = {
        'version': 1, 'kind': KIND, 'store': store.slug,
        'order': order.pk, 'reservation': reservation.pk, 'service': order.service_id,
        'payment': payment.pk, 'units': payment.coin_units_per_coin,
        'paid': -payment.amount, 'amount': order.amount, 'original': order.original_amount,
        'coupon_discount': order.coupon_discount, 'minutes': reservation.duration_minutes,
        'threshold': coupon.coupon.threshold, 'face': coupon.coupon.amount, 'coupon': coupon_facts,
    }
    SharedHourlyCouponPayment.objects.create(
        payment=payment, coupon=coupon,
        signed_terms=signing.dumps(facts, salt=SALT, compress=True))


def verified(order, payment, reservation, coupon, *, lock=False):
    snapshots = SharedHourlyCouponPayment.objects.filter(payment=payment)
    snapshot = (snapshots.select_for_update() if lock else snapshots).first()
    if snapshot is None or coupon is None or snapshot.coupon_id != coupon.pk:
        raise SettlementError('原小时单满减券条款或核销凭证待核对')
    try:
        facts = signing.loads(snapshot.signed_terms, salt=SALT)
    except signing.BadSignature as exc:
        raise SettlementError('原小时单满减券条款签名待核对') from exc
    store = current_store()
    expected = {
        'version': 1, 'kind': KIND, 'store': store.slug if store else None,
        'order': order.pk, 'reservation': reservation.pk, 'service': order.service_id,
        'payment': payment.pk, 'units': payment.coin_units_per_coin,
        'paid': -payment.amount, 'amount': order.amount, 'original': order.original_amount,
        'coupon_discount': order.coupon_discount, 'minutes': reservation.duration_minutes,
    }
    if (not isinstance(facts, dict)
            or any(facts.get(key) != value for key, value in expected.items())
            or not store or order._state.db != store.database_alias
            or facts.get('coupon_discount') != convert_coin_units(
                order.coupon_discount, LEGACY_COIN_UNITS, LEGACY_COIN_UNITS)
            or not 0 < order.coupon_discount <= facts.get('face', 0)
            or type(facts.get('threshold')) is not int or not 0 <= facts['threshold'] <= order.original_amount
            or type(facts.get('face')) is not int
            or not isinstance(facts.get('coupon'), dict)
            or facts['coupon'].get('user_coupon_id') != snapshot.coupon_id):
        raise SettlementError('原小时单满减券条款与当前订单不符，须核对')
    try:
        verify_facts(order, facts['coupon'], lock=lock)
    except ValidationError as exc:
        raise SettlementError('原小时单满减券核销待核对') from exc
    return facts
