"""Exact refund calculations; all money is integer internal units.

Ten internal units equal one store coin. Points use hundredths of a point.
These functions calculate a proposal only; they never change wallets, points,
or order state and must be called with verified payment/participant snapshots.
"""
from dataclasses import dataclass
from fractions import Fraction
from typing import Mapping

from wallet.money import LEGACY_COIN_UNITS as COIN_UNIT
from .payment_calculation import SOURCE_ORDER, responsibility, waterfall
from .settlement import SettlementError


class RefundError(SettlementError):
    def __init__(self,message,*,code='REFUND_NOT_ALLOWED',data=None):
        super().__init__(message)
        self.code,self.data = code,data or {}


def proportional_targets(weights,total):
    """Exact monotone midpoint prefix, without floats or per-money-unit loops."""
    weights = {key:value for key,value in weights.items() if value > 0}
    if not 0 <= total <= sum(weights.values()):
        raise RefundError('累计退款分摊金额异常',code='REFUND_LEDGER_INCOMPLETE')
    if not weights or total == 0:
        return {key:0 for key in weights}
    if total == sum(weights.values()):
        return dict(weights)
    grid = 2*max(weights.values())**2+1
    def counts(at):
        return {key:min(value,(2*value*at+grid)//(2*grid)) for key,value in weights.items()}
    lo,hi = 0,grid
    while lo < hi:
        mid = (lo+hi)//2
        if sum(counts(mid).values()) >= total:
            hi = mid
        else:
            lo = mid+1
    result = counts(lo-1)
    missing = total-sum(result.values())
    positions = sorted((Fraction(2*result[key]+1,2*value),key) for key,value in weights.items() if result[key] < value)
    if not 0 <= missing <= len(positions):
        raise RefundError('累计退款整数分摊异常',code='REFUND_LEDGER_INCOMPLETE')
    for _,key in positions[:missing]:
        result[key] += 1
    return result


class RefundCalculationError(ValueError):
    pass


def _integer(value, label, *, positive=False):
    if type(value) is not int or value < (1 if positive else 0):
        raise RefundCalculationError(f'{label}必须是有效的正整数' if positive else f'{label}必须是有效的非负整数')
    return value


def _whole_coin(value, label, *, positive=False):
    _integer(value, label, positive=positive)
    if value % COIN_UNIT:
        raise RefundCalculationError(f'{label}必须是整数店币')
    return value


@dataclass(frozen=True)
class PaymentRefund:
    coin_units: int
    point_hundredths: int
    is_final: bool


@dataclass(frozen=True)
class WalletSourceRefund:
    prepaid_units: int
    gift_units: int
    compensation_units: int


def wallet_source_refund(*, coin_units, paid_prepaid_units, paid_gift_units,
                         paid_compensation_units, refunded_prepaid_units=0,
                         refunded_gift_units=0, refunded_compensation_units=0):
    """Return this request's coins in prepaid, gift, compensation order.

    Original and previous amounts must be verified snapshots from this order;
    account-wide current balances cannot identify what the order spent.
    """
    amount = _whole_coin(coin_units, '本次退回店币')
    paid = [_whole_coin(paid_prepaid_units, '本金支付'),
            _whole_coin(paid_gift_units, '赠送支付'),
            _whole_coin(paid_compensation_units, '赔付支付')]
    prior = [_whole_coin(refunded_prepaid_units, '已退本金'),
             _whole_coin(refunded_gift_units, '已退赠送'),
             _whole_coin(refunded_compensation_units, '已退赔付')]
    if any(refunded > original for original, refunded in zip(paid, prior)):
        raise RefundCalculationError('历史退款超过原钱包支付来源')
    remaining = [original - refunded for original, refunded in zip(paid, prior)]
    if amount > sum(remaining):
        raise RefundCalculationError('本次店币退款超过原钱包支付余额')
    restored, _ = waterfall(amount, dict(zip(SOURCE_ORDER, remaining)), SOURCE_ORDER)
    return WalletSourceRefund(*(restored[key] for key in SOURCE_ORDER))


def payment_refund(*, paid_coin_units, paid_point_hundredths, point_value_units,
                   refund_equivalent_units, previously_refunded_equivalent_units=0,
                   previously_refunded_coin_units=0, previously_refunded_point_hundredths=0):
    """Refund one request in the original payment ratio, then floor each asset.

    Previous refund facts must come from recorded successful refunds. Every
    partial request is rounded independently; the final request returns the
    remaining exact original assets, so repeated truncation cannot strand them.
    """
    coin = _whole_coin(paid_coin_units, '原店币支付')
    points = _integer(paid_point_hundredths, '原积分支付')
    point_value = _whole_coin(point_value_units, '原积分抵扣等值')
    requested = _whole_coin(refund_equivalent_units, '退款等值', positive=True)
    prior = _whole_coin(previously_refunded_equivalent_units, '历史退款等值')
    coin_returned = _whole_coin(previously_refunded_coin_units, '历史退回店币')
    points_returned = _integer(previously_refunded_point_hundredths, '历史退回积分')
    if bool(points) != bool(point_value):
        raise RefundCalculationError('原积分数量与抵扣等值不一致')
    total = coin + point_value
    if not total or prior + requested > total or coin_returned > coin or points_returned > points:
        raise RefundCalculationError('退款或历史退款超出原支付构成')
    # Per-request floors can only return less than (or equal to) the floor of
    # the cumulative exact proportion, never more. Reject inconsistent facts
    # before calculating even the final remainder.
    if (coin_returned > (coin * prior // (total * COIN_UNIT)) * COIN_UNIT
            or points_returned > points * prior // total):
        raise RefundCalculationError('历史退款构成不一致，请先核对')
    is_final = prior + requested == total
    if is_final:
        return PaymentRefund(coin - coin_returned, points - points_returned, True)
    coin_delta = (coin * requested // (total * COIN_UNIT)) * COIN_UNIT
    point_delta = points * requested // total
    if coin_delta > coin - coin_returned or point_delta > points - points_returned:
        raise RefundCalculationError('历史退款构成不一致，请先核对')
    return PaymentRefund(coin_delta, point_delta, False)


@dataclass(frozen=True)
class ProviderBurden:
    # IDs are assignment/segment IDs supplied by the caller, not account IDs.
    amounts: dict[int, int]
    rounding_to_store_units: int


def provider_refund_burden(*, refund_equivalent_units, original_price_weights: Mapping[int, int]):
    """Allocate one refund by original-price shares, rounding each provider up.

    A caller that negotiated a specific affected participant supplies only that
    participant's verified share. Do not use this function to infer affected
    participants or original shares from later payments or today's catalog.
    """
    requested = _whole_coin(refund_equivalent_units, '退款等值', positive=True)
    return _allocate_provider_burden(requested, original_price_weights)


def paid_coin_refund_burden(*, coin_units, original_price_weights: Mapping[int, int]):
    """Allocate the store coins actually returned, including a points-only refund."""
    requested = _whole_coin(coin_units, '本次退回店币')
    return _allocate_provider_burden(requested, original_price_weights)


def _allocate_provider_burden(requested, original_price_weights):
    if not isinstance(original_price_weights, Mapping) or not original_price_weights:
        raise RefundCalculationError('缺少可核验的陪玩原价份额')
    for key, weight in original_price_weights.items():
        _integer(key, '履约份额编号', positive=True)
        _integer(weight, '原价份额', positive=True)
    amounts = responsibility(requested, original_price_weights, units=COIN_UNIT)
    return ProviderBurden(amounts, sum(amounts.values()) - requested)
