"""Arithmetic for allocating verified points-funding, with no ledger writes.

The caller must obtain and validate the locked receipt and order records from
the same tenant and write the allocation atomically. This helper does not
establish receipt authenticity, permissions, idempotency or settlement readiness.
All amounts use integer wallet units (ten units = one store coin).
"""
from dataclasses import dataclass

from .payment_calculation import distribute, funding, waterfall


class PointsFundingAllocationError(ValueError):
    pass


@dataclass(frozen=True)
class AllocationResult:
    receipt_remaining: int
    order_remaining: int


@dataclass(frozen=True)
class ReleasePart:
    allocation_id: int
    amount: int


@dataclass(frozen=True)
class RebalanceResult:
    allocated_before: int
    required: int
    release_parts: tuple
    allocated_after: int
    remaining: int


def plan_rebalance(*, allocations, required):
    """Plan a funding revision from individually verified, net allocations.

    This is arithmetic only: callers must prove the order change, lock and
    verify each source receipt, and commit release evidence before reusing it.
    """
    if type(required) is not int or not 0 <= required <= 2147483647:
        raise PointsFundingAllocationError('订单补资需求无效')
    # plan_release validates IDs, per-allocation release totals and bounds,
    # including when no further release is needed.
    plan_release(allocations=allocations, amount=0)
    net = sum(amount - released for _, amount, released in allocations)
    if net > 2147483647:
        raise PointsFundingAllocationError('订单已分配资金超出范围')
    balance = funding(-required, net)
    released = balance.release
    parts = tuple(plan_release(allocations=allocations, amount=released))
    return RebalanceResult(net, required, parts, net - released, balance.remaining)


def plan_round_change(before, allocations, *, provider_delta, coin_delta=0, principal_delta=0,
                      gift_delta=0, compensation_delta=0, collected_delta=0, external_delta=0, rounding_delta=0):
    """按本次变动重算补资。历史佣金和已释放金额沿用原凭证。"""
    principal = before['net_principal_units'] + principal_delta
    gift = before['net_gift_units'] + gift_delta
    compensation = before['net_compensation_units'] + compensation_delta
    collected = before.get('collected_units', 0) + collected_delta
    coin = before['net_coin_units'] + coin_delta
    provider = before['provider_income_units'] + provider_delta
    external = before['planned_provider_external_units'] + external_delta
    reserved = before['rounding_reserved_units'] + rounding_delta
    if (min(principal, gift, compensation, provider, external, reserved) < 0
            or not 0 <= collected <= compensation or coin != principal + gift + compensation):
        raise PointsFundingAllocationError('多轮退款后原付款构成异常')
    try:
        totals = distribute(principal=principal + collected, income=provider, referral=before['inviter_income_units'],
                            recovered=external, reserved=reserved, allocated=before['allocated_units'])
    except ValueError as exc:
        raise PointsFundingAllocationError('多轮退款后资金构成异常') from exc
    balance = plan_rebalance(allocations=allocations, required=totals.required)
    if balance.allocated_before != before['allocated_units']:
        raise PointsFundingAllocationError('多轮退款后补资余额已变化')
    after = dict(before, net_coin_units=coin, net_principal_units=principal, net_gift_units=gift,
        net_compensation_units=compensation, provider_income_units=provider, planned_provider_external_units=external,
        rounding_reserved_units=reserved, store_income_units=totals.shop, required_units=totals.required,
        release_units=totals.release, remaining_units=totals.remaining)
    if collected:
        after['collected_units'] = collected
    else:
        after.pop('collected_units', None)
    if principal + collected + external + totals.required != provider + before['inviter_income_units'] + totals.shop:
        raise PointsFundingAllocationError('多轮退款后资金不守恒')
    return after, balance.release_parts


def plan_allocation(*, receipt_amount, receipt_allocated, order_required, order_allocated, amount):
    values = (receipt_amount, receipt_allocated, order_required, order_allocated, amount)
    if any(type(value) is not int or value < 0 or value > 2147483647 for value in values):
        raise PointsFundingAllocationError('补资金额必须是有效的整数记账单位')
    if not receipt_amount or not amount:
        raise PointsFundingAllocationError('到账和分配金额必须大于零')
    if receipt_allocated > receipt_amount or order_allocated > order_required:
        raise PointsFundingAllocationError('历史分配金额异常，需要核对')
    remaining = receipt_amount - receipt_allocated
    outstanding = funding(-order_required, order_allocated).remaining
    if amount > remaining:
        raise PointsFundingAllocationError('分配金额超过到账未分配余额')
    if amount > outstanding:
        raise PointsFundingAllocationError('分配金额超过订单待补资金')
    return AllocationResult(receipt_remaining=remaining - amount, order_remaining=outstanding - amount)


def plan_shared_receipt_allocation(*, receipt_amount, pass_allocated, points_allocated,
                                   order_required, order_allocated, amount):
    """Use one receipt balance for pass repayments and points funding.

    Both allocation totals must be read while the same receipt row is locked;
    callers must check actual, durable allocation evidence for both purposes.
    """
    for value in (pass_allocated, points_allocated):
        if type(value) is not int or value < 0 or value > 2147483647:
            raise PointsFundingAllocationError('补资金额必须是有效的整数记账单位')
    return plan_allocation(receipt_amount=receipt_amount, receipt_allocated=pass_allocated + points_allocated,
                           order_required=order_required, order_allocated=order_allocated, amount=amount)


def plan_release(*, allocations, amount):
    """Return reserved allocations in descending ID order, without writes.

    Each tuple contains a verified (allocation ID, original amount, amount
    already released). This does not prove the refund or that any allocation
    is unconsumed; the posting path must lock and verify those facts itself.
    """
    if type(amount) is not int or amount < 0 or amount > 2147483647:
        raise PointsFundingAllocationError('释放金额无效')
    if not isinstance(allocations, (list, tuple)):
        raise PointsFundingAllocationError('补资分配记录格式无效')
    verified = {}
    for row in allocations:
        if not isinstance(row, (list, tuple)) or len(row) != 3:
            raise PointsFundingAllocationError('补资分配记录格式无效')
        pk, allocated, released = row
        if (type(pk) is not int or pk <= 0 or pk in verified
                or type(allocated) is not int or not 0 < allocated <= 2147483647
                or type(released) is not int or not 0 <= released <= allocated):
            raise PointsFundingAllocationError('补资分配或历史释放记录异常')
        verified[pk] = allocated - released
    if amount > sum(verified.values()):
        raise PointsFundingAllocationError('释放金额超过订单已分配余额')
    released, _ = waterfall(amount, verified, sorted(verified, reverse=True))
    return [ReleasePart(pk, value) for pk, value in released.items() if value]
