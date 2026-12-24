"""服务主单的推荐条款。原付款冻结费序，分次退款始终从累计余额复算。"""
from dataclasses import dataclass

from django.conf import settings
from django.core import signing
from rest_framework.exceptions import ValidationError

from stores.context import current_store, current_database, default_store_slug

from .payment_calculation import Policy, historical_referral, integer, margin_referral

MARKER = 'referral_payment_v1'
PREFIX = 'referral-v1:'
SALT = 'orders.referral.margin.v1'


def _identity(order):
    store = current_store()
    if order._state.db != current_database() or (not store and settings.ISOLATED_CONTROL_PLANE):
        raise ValidationError('推荐佣金原付款门店不一致')
    return [store.slug if store else default_store_slug(), order.business_cycle, order.order_no, order.pk, order.customer_account_id, order.inviter_id, order.inviter_account_id,
            order.inviter_commission_rate_snapshot, order.original_amount, order.amount]


def _payment(payment):
    return [payment.pk, payment.tx_no, payment.wallet_id, payment.amount, payment.coin_units_per_coin]


def provider_basis(order, deal, *, payment=None):
    """新付款按原价分配，历史成交价凭证仍按原版本回放。"""
    frozen = terms(order, payment=payment)
    if not frozen or not frozen.get('provider_original'):
        return deal
    if (not 0 < order.amount <= deal <= order.original_amount
            or order.original_amount - order.boss_discount - order.promo_discount - order.coupon_discount != deal):
        raise ValidationError('陪玩原价份额与原付款不一致')
    return order.original_amount


def terms(order, *, payment=None):
    if order.funding_terms is not None and not isinstance(order.funding_terms, dict):
        raise ValidationError('推荐佣金付款依据异常')
    marker = (order.funding_terms or {}).get(MARKER)
    snapshot = order.wallet_split_snapshot
    if not isinstance(snapshot, str) or not snapshot.startswith(PREFIX):
        if marker is not None:
            raise ValidationError('缺少原付款推荐条款')
        return None
    try:
        saved = signing.loads(snapshot[len(PREFIX):], salt=SALT)
        if (saved['identity'] != _identity(order) or saved['marker'] != marker
                or (payment is not None and (payment.order_id != order.pk or payment._state.db != order._state.db
                    or saved['payment'] != _payment(payment)))):
            raise ValueError
        return saved
    except (signing.BadSignature, ValueError, KeyError, TypeError) as exc:
        raise ValidationError('推荐佣金与原付款条款不一致') from exc


def freeze(order, *, payment=None, points=False):
    from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
    original_share = (order.funding_terms is not None and payment is not None
                      and payment.coin_units_per_coin == LEGACY_COIN_UNITS
                      and order.original_amount > order.amount and not order.is_gift_snapshot)
    invited = bool(order.inviter_id or order.inviter_account_id)
    if not invited and not original_share:
        return
    from .payment_policy import configured
    from .payment_rules import DEFAULT

    gift = compensation = 0
    marker = None
    if order.funding_terms is not None:
        sources = list(order.funding_allocations.values_list('kind', 'amount'))
        if payment is None or sum(amount for _, amount in sources) != -payment.amount:
            raise ValidationError('推荐佣金付款来源与原付款不一致')
        gift, compensation = (convert_coin_units(sum(amount for kind, amount in sources if kind == key),
            payment.coin_units_per_coin, LEGACY_COIN_UNITS) for key in ('GIFT', 'COMPENSATION'))
        marker = order.funding_terms[MARKER] = payment.pk
    if order.wallet_split_snapshot is not None or gift + compensation > order.amount:
        raise ValidationError('推荐佣金付款来源或版本冲突')
    config, version = configured()
    policy = Policy.parse(config) if config and config.get('version') == version else None
    fee = None
    if invited and settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        platform = [item for item in (policy or DEFAULT).fees if item.basis == 'PLATFORM']
        if len(platform) != 1 or platform[0].rate_bps != DEFAULT.fees[0].rate_bps:
            raise ValidationError('平台费版本待核对')
        if platform[0].phase == 'BEFORE':
            fee = platform[0].rate_bps
    if invited and policy and any(item.basis != 'PLATFORM' for item in policy.fees):
        raise ValidationError('其他费项尚缺实际扣费凭证')
    data = dict(identity=_identity(order), gift=gift, compensation=compensation, points=points,
                payment=_payment(payment) if payment else None, marker=marker,
                bps=policy.referral_bps if policy else integer(order.inviter_commission_rate_snapshot, 100) * 100,
                rounding=policy.referral_rounding if policy else 'FLOOR', platform_before=fee,
                version=policy.version if policy else 'account')
    if not invited:
        data['bps'] = 0
    if original_share:
        data['provider_original'] = True
    order.wallet_split_snapshot = PREFIX + signing.dumps(data, salt=SALT)
    if order.provider_income is not None:
        order.inviter_commission = original(order)
        order.shop_income = max(order.amount - order.provider_income - order.inviter_commission, 0)
    order.save(update_fields=['funding_terms', 'wallet_split_snapshot', 'inviter_commission', 'shop_income'])


def _before(order, frozen, paid, *, proposed=None, through=None, rounds=0):
    if not frozen['platform_before'] or not paid:
        return 0
    from .platform_service_fee import fee_hundredths
    returned = order.amount - paid
    net = (order.original_amount - returned) * 10
    try:
        if frozen['points'] and (returned or proposed or through or rounds != 0):
            from .platform_service_fee_points import returned_points_value
            from .payment_compare import verified_returned_points
            receipt = order.points_redemption
            rows = receipt.refunds.order_by('pk').select_related('points_ledger')
            if through is not None:
                if through.redemption_id != receipt.pk or not through.pk:
                    raise ValueError
                rows = rows.filter(pk__lte=through.pk)
            elif not proposed and rounds is not None:
                rows = rows[:rounds]
            points = proposed.point_hundredths if proposed else 0
            coins = proposed.coin_units if proposed else 0
            last = None
            for row in rows:
                last = row.pk
                points += verified_returned_points(order, row)
                coins += row.coin_units
            if coins != returned or (through is not None and through.pk != last):
                raise ValueError
            net -= returned_points_value(receipt, points)
        return fee_hundredths(integer(net), frozen['platform_before'])
    except ValueError as exc:
        raise ValidationError('计佣前平台费金额或退款依据待核对') from exc


def verify_fee(order, paid):
    """在同一结算事务内核对计佣前费用，缺凭证不可确认入账。"""
    frozen = terms(order)
    if not frozen or not frozen['platform_before']:
        return
    from .settlement import SettlementError
    expected = _before(order, frozen, paid, rounds=None)
    from .platform_service_fee_evidence import accrued_amount
    fees = list(order.platform_service_fees.filter(payment_id=frozen['payment'][0], settled_at=order.settled_at,
            status='ACCRUED' if expected else 'NOT_DUE', fee_coin_hundredths=expected,
            original_coin_hundredths=order.original_amount * 10, rate_bps=frozen['platform_before'])[:2])
    if len(fees) != 1 or accrued_amount(fees[0]) != expected:
        raise SettlementError('推荐佣金与实际平台费待核对')


@dataclass(frozen=True)
class CommissionBasis:
    paid: int
    principal: int
    bps: int
    rounding: str = 'FLOOR'
    before: int = 0
    historical: bool = False

    def split(self, retained):
        if self.historical:
            return self.paid, historical_referral(self.paid, self.bps // 100)
        return margin_referral(self.principal - retained, self.bps, self.rounding, before=self.before, scale=10)


def load_commission_basis(order, *, paid, principal, rate=None, proposed=None, through=None, rounds=0):
    if order is None:
        return CommissionBasis(paid, principal, integer(rate, 100) * 100)
    frozen = terms(order)
    percent = order.inviter_commission_rate_snapshot if order.inviter_id or order.inviter_account_id else 0
    if rate is not None and rate != percent:
        raise ValidationError('推荐比例与原付款不一致')
    if frozen is None:
        return CommissionBasis(paid, principal, integer(percent, 100) * 100, historical=True)
    if not 0 <= principal <= paid <= order.amount:
        raise ValidationError('计佣本金与主单实付不一致')
    before = _before(order, frozen, paid, proposed=proposed, through=through, rounds=rounds)
    return CommissionBasis(paid, principal, frozen['bps'], frozen['rounding'], before)


def commission(order, *, paid, principal, retained, rate=None, proposed=None, through=None, rounds=0):
    basis = load_commission_basis(order, paid=paid, principal=principal, rate=rate, proposed=proposed,
                                  through=through, rounds=rounds)
    return basis.split(retained)


def original(order, *, income=None, payment=None):
    frozen = terms(order, payment=payment)
    from .compensation import collected
    principal = order.amount
    if frozen:
        principal -= frozen['gift'] + frozen['compensation'] - collected(order, frozen['compensation'])
    return commission(order, paid=order.amount, principal=principal,
                      retained=order.provider_income if income is None else income)[1]


def after_refund(order, refunded, *, retained=None, principal=None):
    """普通协商由陪玩承担已核实的退款，混付与分段须传实际的净本金和应得。"""
    paid = order.amount - refunded
    if retained is None:
        retained = order.provider_income - refunded
    return commission(order, paid=paid, principal=paid if principal is None else principal, retained=retained)[1]


def history(order, sources, income, refunds):
    """按主单的已核凭证复算付款和每轮退款时的应计佣金，不含加购或补资。"""
    principal = sum(row.amount for row in sources if row.kind == 'PREPAID')
    paid = order.amount
    from .compensation import collected
    compensation = sum(row.amount for row in sources if row.kind == 'COMPENSATION')
    amounts = [commission(order, paid=paid, principal=principal + collected(order, compensation), retained=income)[1]]
    for number, (returned, prepaid, burden) in enumerate(refunds, 1):
        paid -= integer(returned, paid)
        principal -= integer(prepaid, min(principal, returned))
        income -= integer(burden)
        available = principal + collected(order, min(compensation, paid))
        amounts.append(commission(order, paid=paid, principal=available, retained=income, rounds=number)[1])
    return amounts
