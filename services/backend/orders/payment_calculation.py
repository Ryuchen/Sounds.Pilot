"""One original payment. Integer coin hundredths, rates in basis points, no I/O."""
from dataclasses import asdict, dataclass
from fractions import Fraction

def _clamp_rate(rate):
    try:
        rate = int(rate)
    except (TypeError, ValueError):
        return 0
    return min(max(rate, 0), 100)


def compute_provider_income(
    settlement_base,
    commission_type='PERCENT',
    commission_rate=0,
    commission_fixed=0,
):
    """按打手自己的抽成规则，从其结算基数中算出实得（向下取整，不超过基数）。"""
    settlement_base = max(int(settlement_base or 0), 0)
    if commission_type == 'FIXED':
        cut = min(max(int(commission_fixed or 0), 0), settlement_base)
    else:
        cut = settlement_base * _clamp_rate(commission_rate) // 100
    return settlement_base - cut


def integer(value, maximum=None):
    if type(value) is not int or value < 0 or (maximum is not None and value > maximum):
        raise ValueError('金额、顺序或费率无效')
    return value


def proportion(amount, rate, rounding, *, scale=1):
    result, remainder = divmod(amount * integer(rate, 10000), 10000 * scale)
    if rounding == 'EXACT' and remainder:
        raise ValueError('费用超出账本精度')
    return result + int(rounding == 'HALF_UP' and remainder >= 5000 * scale)


@dataclass(frozen=True)
class Fee:
    code: str
    basis: str
    phase: str
    position: int
    rate_bps: int
    fixed: int
    minimum: int
    maximum: int | None
    rounding: str
    refund: str

    def __post_init__(self):
        if (type(self.code) is not str or not self.code or self.code.strip() != self.code
                or self.basis not in ('PLATFORM', 'NET_PAID', 'FIXED')
                or self.phase not in ('BEFORE', 'AFTER') or self.refund not in ('REPRICE', 'KEEP', 'FULL_ONLY')
                or self.rounding not in ('FLOOR', 'HALF_UP', 'EXACT')):
            raise ValueError('费项、计佣阶段或退款规则无效')
        integer(self.position)
        integer(self.rate_bps, 10000)
        integer(self.fixed)
        integer(self.minimum, None if self.maximum is None else integer(self.maximum))
        if (self.basis == 'FIXED' and self.rate_bps) or (self.basis != 'FIXED' and self.fixed):
            raise ValueError('固定费与比例费不能混用')
        if self.basis == 'PLATFORM' and (self.refund != 'REPRICE' or self.rounding != 'EXACT'
                                         or self.minimum or self.maximum is not None):
            raise ValueError('平台费须按原授权和净原价核对')

    def charge(self, basis):
        amount = self.fixed if self.basis == 'FIXED' else proportion(basis, self.rate_bps, self.rounding)
        amount = max(self.minimum, amount)
        return min(self.maximum, amount) if self.maximum is not None else amount


@dataclass(frozen=True)
class Policy:
    version: str
    fees: tuple[Fee, ...]
    referral_bps: int
    referral_rounding: str
    recovery_order: tuple[str, ...]
    restore_order: tuple[str, ...]
    refund_compensation_bps: int | None = None  # absent on historical receipts

    def __post_init__(self):
        integer(self.referral_bps, 10000)
        if self.refund_compensation_bps is not None:
            integer(self.refund_compensation_bps, 10000)
        if (type(self.version) is not str or not self.version.strip() or self.referral_rounding not in ('FLOOR', 'HALF_UP')
                or type(self.fees) is not tuple or not all(isinstance(f, Fee) for f in self.fees)
                or len({f.code for f in self.fees}) != len(self.fees)
                or len({(f.phase, f.position) for f in self.fees}) != len(self.fees)
                or sum(f.basis == 'PLATFORM' for f in self.fees) > 1):
            raise ValueError('缺少版本或费项、顺序有冲突')
        if (type(self.recovery_order) is not tuple or type(self.restore_order) is not tuple
                or sorted(self.recovery_order) != ['DEPOSIT', 'PENDING', 'WALLET']
                or sorted(self.restore_order) != ['COMPENSATION', 'GIFT', 'PREPAID']):
            raise ValueError('承担或返还来源缺失或重复')

    @classmethod
    def parse(cls, data):
        try:
            if not all(type(data[k]) in (list, tuple) for k in ('fees', 'recovery_order', 'restore_order')):
                raise ValueError('费用和扣收顺序须为列表')
            return cls(**{**data, 'fees': tuple(Fee(**f) for f in data['fees']),
                          'recovery_order': tuple(data['recovery_order']), 'restore_order': tuple(data['restore_order'])})
        except (KeyError, TypeError) as exc:
            raise ValueError('资金方案字段不完整或类型错误') from exc


@dataclass(frozen=True)
class Share:
    account: int
    original: int
    kind: str
    cut: int  # percent for PERCENT, coin hundredths for FIXED

    def income(self):
        if not integer(self.account) or self.kind not in ('PERCENT', 'FIXED'):
            raise ValueError('陪玩或抽成类型无效')
        rate = integer(self.cut, 100) if self.kind == 'PERCENT' else 0
        return compute_provider_income(integer(self.original), self.kind, rate, integer(self.cut))


# These helpers preserve the input ledger unit. Convert once at the payment boundary.
RECOVERY_ORDER = ('PENDING', 'WALLET', 'DEPOSIT')
SOURCE_ORDER = ('PREPAID', 'GIFT', 'COMPENSATION')


@dataclass(frozen=True)
class Funding:
    required: int
    remaining: int
    release: int
    shop: int


def funding(margin, allocated=0, *, reserved=0):
    """Match verified funding to a signed payout margin, without treating it as revenue."""
    integer(allocated)
    if type(margin) is not int:
        raise ValueError('收支必须为整数')
    required = max(integer(reserved) - margin, 0)
    return Funding(required, max(required - allocated, 0), max(allocated - required, 0), margin + required)


def distribute(*, principal, income, referral, recovered=0, allocated=0, reserved=0):
    return funding(integer(principal) + integer(recovered) - integer(income) - integer(referral),
                   allocated, reserved=reserved)


def margin_referral(margin, bps, rounding='FLOOR', *, before=0, scale=1):
    """费用用原精度，佣金只在目标账本舍入一次。"""
    base = max(margin * scale - integer(before), 0)
    return base // scale, proportion(base, bps, rounding, scale=scale)


def historical_referral(paid, percent):
    """Only for payment versions that explicitly used the old paid-coin basis."""
    return proportion(integer(paid), integer(percent, 100) * 100, 'FLOOR')


def waterfall(amount, available, order):
    if len(available) != len(order) or set(available) != set(order):
        raise ValueError('扣收或退回凭证不完整')
    remaining, used = integer(amount), {}
    for key in order:
        used[key] = min(remaining, integer(available[key]))
        remaining -= used[key]
    return used, remaining


def recoverable(original, confirmed):
    """Cap a reviewed adjustment at the original credit net of verified collections."""
    return integer(original) - integer(confirmed, original)


def recovery(policy, obligation, already_collected, available):
    """Apply once per liable account and obligation, independently of any referral income."""
    due = recoverable(obligation, already_collected)
    deductions, missing = waterfall(due, available, policy.recovery_order)
    return dict(due=due, deductions=deductions, shortfall=missing, executable=not missing)


def responsibility(refunded, weights, *, units=100):
    """D105 rounds each person's part of each refund up to a whole coin."""
    integer(refunded)
    if not weights or not all(integer(k) and integer(v) for k, v in weights.items()):
        raise ValueError('责任人及分摊依据不完整')
    if type(units) is not int or units not in (10, 100):
        raise ValueError("未知店币单位")
    divisor = sum(weights.values()) * units
    return {account: ((refunded * weight + divisor - 1) // divisor) * units for account, weight in sorted(weights.items())}


@dataclass(frozen=True)
class RefundSplit:
    income_return: int
    extra_compensation: int
    shop_return: int

    @property
    def provider_due(self):
        return self.income_return + self.extra_compensation


def refund_split(*, paid, income, cut_bps, rate_bps, returned, amount, original=None):
    """Allocate cumulative cents, then subtract the preceding snapshot. Never round each instalment."""
    if not integer(paid):
        raise ValueError('缺少实付店币')
    integer(returned, paid)
    integer(amount, paid - returned)
    integer(rate_bps, 10000)
    margin = max(0, paid - integer(income))
    if original is None:
        cap = integer(cut_bps, 10000)
        numerator = min(rate_bps, cap)
    else:
        # Keep the effective commission as a rational number, including fixed cuts.
        cap = (integer(original) - integer(income, original)) * 10000
        numerator = min(rate_bps * original, cap)
    if not cap and margin:
        raise ValueError('零抽成与原收益不符')
    divisor = paid * (cap or 1)
    full_extra = (paid * margin * numerator + divisor // 2) // divisor
    balance = paid - full_extra

    def cumulative(refund):
        # Round compensation once. Apportion the remaining cents between the
        # original income and the store, so two half-cent ties cannot overdraw.
        extra = (refund * margin * numerator + divisor // 2) // divisor
        rest = refund - extra
        shop = (rest * (margin - full_extra) + balance // 2) // balance if balance else 0
        return rest - shop, extra, shop

    return RefundSplit(*(end - start for end, start in zip(cumulative(returned + amount), cumulative(returned))))


def _apportion(amount, weights):
    """Highest averages with a deterministic tie break. Adding a cent never reduces a seat."""
    total = sum(weights.values())
    if not total or not all(integer(k) and integer(v) for k, v in weights.items()):
        raise ValueError('原价份额或责任席位无效')
    result = {k: amount * v // total for k, v in weights.items()}
    for _ in range(amount - sum(result.values())):
        winner = max(weights, key=lambda k: (Fraction(weights[k], result[k] + 1), -k))
        result[winner] += 1
    return result


def seat_refunds(shares, paid, rate_bps, rounds):
    """Amounts in hundredths. Each round selects confirmed account IDs, never client-supplied weights."""
    seats = {s.account: s for s in shares}
    if not seats or len(seats) != len(shares):
        raise ValueError('责任席位缺失或重复')
    bases = {k: integer(s.original) for k, s in seats.items()}
    budgets = _apportion(integer(paid, sum(bases.values())), bases)
    used = dict.fromkeys(seats, 0)
    by_scope = {}
    results = []
    for amount, accounts in rounds:
        scope = tuple(sorted(accounts))
        if (not scope or len(set(scope)) != len(scope)
                or any(not integer(k) or k not in seats for k in scope)):
            raise ValueError('退款责任人未参与本笔服务')
        weights = {k: bases[k] for k in scope}
        # A previous, narrower agreement may have exhausted one seat. Allocate
        # only within this agreement and cap cumulative quotas at remaining credit.
        prior = by_scope.setdefault(scope, dict.fromkeys(scope, 0))
        left = integer(amount)
        if left > sum(budgets[k] - used[k] for k in scope):
            raise ValueError('退款超过已确认责任席位的剩余实付份额')
        allocation = {}
        while weights:
            target = _apportion(left + sum(prior[k] for k in weights), weights)
            capped = [k for k in weights if target[k] - prior[k] > budgets[k] - used[k]]
            if not capped:
                allocation.update({k: target[k] - prior[k] for k in weights})
                break
            for k in capped:
                allocation[k] = budgets[k] - used[k]
                left -= allocation[k]
                del weights[k]
        rows = []
        for account in scope:
            seat = seats[account]
            coins = integer(allocation[account])
            prior[account] += coins
            if not budgets[account]:
                continue
            income = seat.income()
            split = refund_split(paid=budgets[account], income=income, original=seat.original,
                                 cut_bps=None, rate_bps=rate_bps, returned=used[account], amount=coins)
            rows.append(dict(account_id=account, refunded=coins, original=seat.original, income=income,
                             provider_due=split.provider_due, **asdict(split)))
            used[account] += coins
        results.append(rows)
    return results


def calculate(policy, *, original, sources, shares, refunds=(), points_discount=0, compensation_collected=0,
              referral_paid=None, funding_received=0, cancelled=False):
    """Cumulative results. Refund rows are (returned coins, original points equivalent, liability weights)."""
    if not integer(original) or not shares or sum(integer(s.original) for s in shares) != original:
        raise ValueError('原价份额不守恒')
    if type(cancelled) is not bool:
        raise ValueError('取消状态无效')
    paid = sum(integer(v) for v in sources.values())
    if not paid or paid + integer(points_discount) > original:
        raise ValueError('实付与原价或积分不符')
    incomes = {}
    for share in shares:
        incomes[share.account] = incomes.get(share.account, 0) + share.income()
    rate = policy.refund_compensation_bps
    seat_rounds = []
    if rate is not None and not cancelled:
        refunds = list(refunds)
        seat_rounds = seat_refunds(shares, paid, rate, [(coins, weights) for coins, _, weights in refunds if coins])
    breakdown = []
    liability = dict.fromkeys(incomes, 0)
    refunded = points_returned = 0
    for coins, points, weights in refunds:
        refunded += integer(coins, paid - refunded)
        points_returned += integer(points, points_discount - points_returned)
        if not cancelled and coins:
            if rate is not None:
                rows = seat_rounds[len(breakdown)]
                for row in rows:
                    liability[row['account_id']] += row['provider_due']
                breakdown.append({key: sum(r[key] for r in rows) for key in
                                  ('income_return', 'extra_compensation', 'shop_return', 'provider_due')})
                continue
            for account, amount in responsibility(coins, weights).items():
                if account not in incomes:
                    raise ValueError('退款责任人未参与本笔服务')
                liability[account] += amount
    full = refunded == paid and points_returned == points_discount
    if cancelled and not full:
        raise ValueError('未履约取消须核对全退凭证')
    restored, missing = waterfall(refunded, sources, policy.restore_order)
    if missing:
        raise ValueError('实退超过实扣')
    retained = {k: v - restored[k] for k, v in sources.items()}
    compensation = retained['COMPENSATION']
    verified = integer(compensation_collected, sources['COMPENSATION'])
    unresolved = max(compensation - verified, 0)
    net_paid = paid - refunded
    net_original = 0 if full else original - refunded - points_returned
    if cancelled:
        incomes = dict.fromkeys(incomes, 0)
    provider = sum(incomes.values()) - sum(liability.values())
    margin = net_paid - retained['GIFT'] - unresolved - provider
    fees = []
    before = after = 0
    for fee in sorted(policy.fees, key=lambda f: (f.phase == 'AFTER', f.position)):
        base = original if fee.basis == 'PLATFORM' else paid
        net = net_original if fee.basis == 'PLATFORM' else net_paid
        if fee.refund != 'REPRICE':
            net = base
        amount = 0 if cancelled or (full and fee.refund != 'KEEP') else fee.charge(net)
        fees.append(dict(code=fee.code, phase=fee.phase, basis=net, amount=amount,
                         reversed=0 if cancelled else fee.charge(base) - amount))
        if fee.phase == 'BEFORE':
            before += amount
        else:
            after += amount
    referral_base, calculated = margin_referral(margin, policy.referral_bps, policy.referral_rounding, before=before)
    referral = calculated if referral_paid is None else integer(referral_paid)
    # Fees are booked separately from the service payout. A top-up never increases margin.
    wallet_margin = margin - referral
    balance = funding(wallet_margin, funding_received)
    profit = wallet_margin - before - after
    return dict(version=policy.version, original=original, paid=paid, net_paid=net_paid, net_original=net_original,
                restored=restored, gift_cost=retained['GIFT'], compensation_unverified=unresolved,
                gross_by_account=incomes, liability=liability, refund_splits=breakdown, seat_refunds=seat_rounds,
                rounding_surplus=sum(liability.values()) + sum(r['shop_return'] for r in breakdown) - refunded
                if not cancelled else 0, provider_retained=provider, margin=margin, fees=fees,
                referral_base=referral_base, referral=referral, referral_due=None if unresolved else
                (referral if referral_paid is None else 0), shop_posting=balance.shop,
                store_profit=profit, loss=max(-profit, 0), funding_required=balance.required, funding_shortfall=balance.remaining,
                unused_funding=balance.release)
