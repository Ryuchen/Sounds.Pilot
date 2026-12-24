"""原付款历史拆账及多人份额。新版本的计费基数和顺序由 payment_calculation 决定。"""
from dataclasses import dataclass

from .payment_calculation import _clamp_rate, compute_provider_income, distribute, margin_referral
from .referral import original


@dataclass(frozen=True)
class OrderSplit:
    commission_rate: int       # 平台抽成率快照(%)
    provider_income: int       # 陪玩实得（内部账务单位）
    inviter_commission: int    # 推荐人分佣（内部账务单位）
    shop_income: int           # 店铺/平台留存（内部账务单位）
    funding_required: int = 0  # 陪玩和佣金超过实付时的门店缺口


@dataclass(frozen=True)
class ProviderShare:
    """单个打手的结算份额快照，与 OrderProvider 行一一对应。"""

    settlement_base: int       # 分配给该打手的结算基数（内部账务单位）
    commission_type: str       # 'PERCENT' | 'FIXED'
    commission_rate: int       # 抽成率(%)，百分比方式生效
    commission_fixed: int      # 固定抽成额，固定金额方式生效
    provider_income: int       # 该打手实得（内部账务单位）


class SettlementError(Exception):
    """拆账口径异常：资金不守恒或入参非法。"""


def compute_split(
    amount,
    commission_rate,
    inviter_commission_rate=0,
    commission_type='PERCENT',
    commission_fixed=0,
):
    """计算订单拆账。

    Args:
        amount: 订单实付金额（内部账务单位，非负整数）
        commission_rate: 平台抽成率(%) 0-100，百分比方式生效
        inviter_commission_rate: 推荐人分佣率(%) 0-100，按门店正收益计提
        commission_type: 'PERCENT'(百分比) 或 'FIXED'(固定金额)
        commission_fixed: 固定抽成额（内部账务单位），固定金额方式生效

    Returns:
        OrderSplit，资金缺口须由门店补足后才能结算。
    """
    amount = max(int(amount or 0), 0)
    commission_rate = _clamp_rate(commission_rate)
    inviter_commission_rate = _clamp_rate(inviter_commission_rate)

    provider_income = compute_provider_income(amount, commission_type, commission_rate, commission_fixed)
    _, inviter_commission = margin_referral(amount - provider_income, inviter_commission_rate * 100)
    cash = distribute(principal=amount, income=provider_income, referral=inviter_commission)

    return OrderSplit(
        commission_rate=commission_rate,
        provider_income=provider_income,
        inviter_commission=inviter_commission,
        shop_income=cash.shop,
        funding_required=cash.required,
    )


def split_settlement_bases(amount, provider_count):
    """把订单实付均分成 ``provider_count`` 份结算基数，余数依次给靠前的打手。

    Returns:
        list[int]，长度等于 provider_count，且 sum(结果) == amount
    """
    amount = max(int(amount or 0), 0)
    provider_count = max(int(provider_count or 0), 0)
    if provider_count == 0:
        return []
    base, remainder = divmod(amount, provider_count)
    return [base + (1 if idx < remainder else 0) for idx in range(provider_count)]


def build_provider_shares(amount, provider_specs):
    """为多打手订单生成每人的结算份额。

    Args:
        amount: 订单实付金额（内部账务单位）
        provider_specs: list[dict]，每项可含
            ``commission_type`` / ``commission_rate`` / ``commission_fixed``

    Returns:
        list[ProviderShare]，与入参顺序一一对应。
        保证 sum(settlement_base) == amount，且每人 provider_income <= 自己的基数。
    """
    bases = split_settlement_bases(amount, len(provider_specs))
    shares = []
    for base, spec in zip(bases, provider_specs):
        ctype = (spec.get('commission_type') or 'PERCENT').upper()
        if ctype == 'FIXED':
            fixed = min(max(int(spec.get('commission_fixed') or 0), 0), base)
            rate = 0
        else:
            ctype = 'PERCENT'
            fixed = 0
            rate = _clamp_rate(spec.get('commission_rate'))
        shares.append(
            ProviderShare(
                settlement_base=base,
                commission_type=ctype,
                commission_rate=rate,
                commission_fixed=fixed,
                provider_income=compute_provider_income(base, ctype, rate, fixed),
            )
        )
    return shares


def ordinary_income_matches(order, assignments, *, payment=None):
    from .referral import provider_basis
    basis = provider_basis(order, order.amount, payment=payment)
    income = sum(row.provider_income for row in assignments)
    return (sum(row.settlement_base for row in assignments) == basis and income <= basis
            and min(order.amount, income) == order.provider_income)


def aggregate_order_split(amount, shares, inviter_commission_rate=0, primary_rate=0, *, order=None):
    """把多打手份额汇总成订单级拆账（写入 Order 的 4 个分账字段）。

    推荐佣金只按主单汇总后的收益计提一次。
    """
    amount = max(int(amount or 0), 0)
    total_provider_income = sum(s.provider_income for s in shares)
    if total_provider_income > amount:
        raise SettlementError(
            f'打手实得合计 {total_provider_income} 超过订单实付 {amount}，拒绝拆账'
        )
    if order is None:
        _, inviter_commission = margin_referral(amount - total_provider_income, _clamp_rate(inviter_commission_rate) * 100)
    else:
        inviter_commission = original(order, income=total_provider_income)
    cash = distribute(principal=amount, income=total_provider_income, referral=inviter_commission)
    return OrderSplit(
        commission_rate=_clamp_rate(
            shares[0].commission_rate if shares else primary_rate
        ),
        provider_income=total_provider_income,
        inviter_commission=inviter_commission,
        shop_income=cash.shop,
        funding_required=cash.required,
    )


def assert_order_conserved(amount, provider_incomes, inviter_commission, shop_income):
    """结算前的最后一道闸门：校验实际将要流出的资金不超过订单实付。

    单条 CheckConstraint 只能看一行，拦不住「双陪两行各拿全额」这种跨行超付，
    所以在真正给钱包加钱之前必须做一次跨行汇总校验。

    Raises:
        SettlementError: 总流出 > 实付
    """
    amount = max(int(amount or 0), 0)
    total_out = (
        sum(max(int(x or 0), 0) for x in provider_incomes)
        + max(int(inviter_commission or 0), 0)
        + max(int(shop_income or 0), 0)
    )
    if total_out > amount:
        raise SettlementError(
            f'分账超额：待入账合计 {total_out} 超过订单实付 {amount}，已阻断结算'
        )
    return total_out
