"""Versioned single-provider principal payments on the tenths ledger."""
from dataclasses import replace

from django.conf import settings
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import prefetch_related_objects
from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import verified_sources
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .payment_calculation import Policy, RefundSplit, Share, calculate, refund_split
from .payment_policy import _identity, _require_sandbox, configured
from .settlement import SettlementError

SALT = 'orders.wallet-split.v1'


def _hundredths(value):
    return convert_coin_units(value, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def _tenths(value):
    return convert_coin_units(value, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)


def _terms(order, payment):
    return [*_identity(order, payment), order.provider_account_id, order.provider_id, order.commission_rate,
            order.inviter_account_id, order.inviter_id, order.inviter_commission_rate_snapshot, order.amount]


def _plan(order, payment, policy, *, published):
    if (payment.status != 'SUCCESS' or payment.tx_type != 'PAY' or payment.amount != -order.amount
            or payment.wallet.account_id != order.customer_account_id or payment.reversal_of_id
            or payment.balance_before + payment.amount != payment.balance_after
            or payment.coin_units_per_coin != LEGACY_COIN_UNITS or order.commission_type != 'PERCENT'):
        raise SettlementError('原付款、老板或抽成凭证不符')
    if not order.inviter_account_id:
        policy = replace(policy, referral_bps=0)
    elif not published and policy.referral_bps != order.inviter_commission_rate_snapshot * 100:
        raise SettlementError('推荐比例与原单不符')
    provider = order.provider_account_id
    result = calculate(policy, original=_hundredths(order.original_amount),
                       sources=dict(PREPAID=_hundredths(order.amount), GIFT=0, COMPENSATION=0),
                       shares=[Share(provider, _hundredths(order.original_amount), 'PERCENT', order.commission_rate)])
    if not result['gross_by_account'][provider]:
        raise SettlementError('本次试切需要可核对的陪玩原收益')
    if result['funding_required']:
        raise SettlementError('活动本金不足，须核对实际补资凭证')
    return tuple(_tenths(value) for value in (result['gross_by_account'][provider], result['referral'],
                                               result['shop_posting'])), result


def _amounts(order):
    return order.provider_income, order.inviter_commission, order.shop_income


def capture_wallet_split(order, payment):
    """Call after assignment and source allocation, before serializing the successful checkout."""
    if order.required_provider_count != 1 or not order.provider_account_id:
        return
    config, version = configured()
    if not config or config.get('version') != version:
        return
    if (order.commission_rate == 100 or order.source_order_id or order.is_gift_snapshot or order.experience_kind or order.funding_terms is not None
            or order.commission_type != 'PERCENT' or order.settlement_mode != 'REPORT_APPROVAL'
            or order.inviter_id and not order.inviter_account_id or order.service_deposit_percent is None
            or order.original_amount < order.amount or order.amount <= 0):
        return
    _require_sandbox(order)
    from .platform_service_fee import RATE_BPS

    try:
        policy = Policy.parse(config)
        if (len(policy.fees) != 1 or policy.fees[0].basis != 'PLATFORM' or policy.fees[0].rate_bps != RATE_BPS
                or not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED
                or policy.recovery_order != ('PENDING', 'WALLET', 'DEPOSIT')):
            return
        snapshot = getattr(order, 'default_points_snapshot', None)
        if not snapshot or snapshot.coin_units_per_coin != LEGACY_COIN_UNITS:
            return
        sources = verified_sources(order, snapshot, lock=False)
        if any(s.kind != 'PREPAID' or s.refunded_amount for s in sources):
            return
        from .payment_rules import current
        revision = current()
        published = revision is not None and revision.policy == config
        amounts, result = _plan(order, payment, policy, published=published)
    except ValueError as exc:
        raise ValidationError('配置或入账精度无效，不能切换') from exc
    if order.has_wallet_split or sum(amounts) != order.amount:
        raise SettlementError('订单分账快照冲突')
    row = order.providers.get(provider_account_id=order.provider_account_id, released_at=None)
    if (not row.provider_business_cycle or row.settled_at or row.commission_rate != order.commission_rate or row.provider_income != order.provider_income
            or row.settlement_base != order.amount or row.commission_type != 'PERCENT'):
        raise SettlementError('派单快照与付款不一致')
    order.wallet_split_snapshot = signing.dumps(dict(
        identity=_terms(order, payment), published=published, policy=config, original=list(_amounts(order)), assignment=row.pk, cycle=row.provider_business_cycle,
        sources=[[s.pk, s.allocation.lot_id, s.amount] for s in sources],
        split=list(amounts), fee=result['fees'][0]['amount']), salt=SALT)
    order.provider_income, order.inviter_commission, order.shop_income = amounts
    order.save(update_fields=['wallet_split_snapshot', 'provider_income', 'inviter_commission', 'shop_income'])
    row.provider_income = order.provider_income
    row.save(update_fields=['provider_income'])


def verify_wallet_split(funds, payment, *, writing=False):
    """Payment version survives configuration changes. Never infer one for earlier orders."""
    order = funds.order
    if writing:
        _require_sandbox(order)
    try:
        saved = signing.loads(order.wallet_split_snapshot, salt=SALT)
        if saved['identity'] != _terms(order, payment):
            raise SettlementError('原付款身份或分账版本待核对')
        policy = Policy.parse(saved['policy'])
        amounts, result = _plan(order, payment, policy, published=saved.get('published', False))
        sources = funds.sources
        if (saved['sources'] != [[s.pk, s.allocation.lot_id, s.amount] for s in sources]
                or any(s.kind != 'PREPAID' for s in sources)
                or saved['split'] != list(amounts) or saved['fee'] != result['fees'][0]['amount']
                or amounts != _amounts(order)
                or not any(row.pk == saved['assignment'] and row.provider_account_id == order.provider_account_id
                           and row.provider_id == order.provider_id and row.provider_business_cycle == saved['cycle']
                           and row.provider_income == amounts[0] and row.released_at is None
                           and row.commission_rate == order.commission_rate and row.settlement_base == order.amount
                           for row in funds.providers)):
            raise SettlementError('原分账与凭证不一致')
        if writing:
            from .transfer_lifecycle import lock_active_cycle
            if lock_active_cycle(order.provider_account_id) != saved['cycle']:
                raise SettlementError('原陪玩营业周期已变化，暂停入账和追缴')
        return saved, policy
    except (ObjectDoesNotExist, signing.BadSignature, TypeError, KeyError, ValueError, ValidationError) as exc:
        raise SettlementError('钱包原分账凭证无效') from exc


def _refund_part(order, policy, returned, amount):
    if policy.refund_compensation_bps is None:
        if amount % LEGACY_COIN_UNITS:
            raise SettlementError('旧版追缴须为整数店币')
        return RefundSplit(_hundredths(amount), 0, 0)
    return refund_split(paid=_hundredths(order.amount), income=_hundredths(order.provider_income),
                        original=_hundredths(order.original_amount), cut_bps=None, rate_bps=policy.refund_compensation_bps,
                        returned=_hundredths(returned), amount=_hundredths(amount))


def refund_approval(funds, amount, *, writing, exclude=None, applying=False, records=None):
    """Only an explicitly linked, reviewed and already collected adjustment can fund a settled refund."""
    from .aftersale_income_adjustment import AdjustmentConflict, verify_refund_approval
    from .referral_evidence import paid_referral_credits

    order = funds.order
    rows = funds.successful
    saved, policy = (verify_wallet_split(funds, funds.payment, writing=True) if writing else funds.wallet_split)
    credits = [t for t in rows if t.tx_type in ('INCOME', 'SHOP_INCOME') and t.amount > 0]
    referrals = paid_referral_credits(order, credits, expected_amount=order.inviter_commission)
    service = [t for t in credits if t.tx_type == 'INCOME' and t not in referrals]
    if (order.addon_intents.exists() or sum(t.tx_type == 'SHOP_INCOME' for t in credits) > 1
            or len(service) != 1 or service[0].wallet.account_id != order.provider_account_id
            or service[0].amount != order.provider_income or service[0].remark != f'订单收入：{order.order_no}'
            or any(t.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                   for t in credits if t.tx_type == 'SHOP_INCOME') or order.referral_refund_funding.exists()
            or sum(t.amount for t in credits) != order.amount
            or any(t.balance_before + t.amount != t.balance_after or t.coin_units_per_coin != LEGACY_COIN_UNITS
                   for t in credits)):
        raise SettlementError('原分账或补资凭证不一致')
    shop = [t for t in credits if t.tx_type == 'SHOP_INCOME']
    unused = {}
    reversals = set()
    for item in funds.adjustments.values():
        if item.status == 'REJECTED' or item.pk == exclude:
            continue
        try:
            verify_refund_approval(item, order, service[0], saved['cycle'])
        except AdjustmentConflict as exc:
            raise SettlementError('有未审批或无法核对的追缴') from exc
        if item.shop_reversal_id:
            if len(shop) != 1 or item.shop_reversal.reversal_of_id != shop[0].pk:
                raise SettlementError('门店冲回与原分账不符')
            reversals.add(item.shop_reversal_id)
        unused[item.pk] = item
    returned = shop_used = 0
    linked = set()
    seen_debits = set()
    if records is None:
        records = funds.refunds
    else:
        prefetch_related_objects(records, 'recovery_lines')
    by_id = {tx.pk: tx for tx in rows}
    for record in records:
        part = _refund_part(order, policy, returned, record.amount)
        returned += record.amount
        shop_used += part.shop_return
        lines = list(record.recovery_lines.all())
        if len(lines) != int(bool(part.shop_return)):
            raise SettlementError('门店冲回凭证笔数不符')
        applied = unused.pop(record.approved_recovery_id, None)
        if lines:
            line = lines[0]
            if (not applied or line.source != 'COMMISSION' or line.original_transaction_id != shop[0].pk
                    or line.wallet_id != shop[0].wallet_id or line.reversal_transaction_id != applied.shop_reversal_id
                    or line.amount != -_tenths(part.shop_return)):
                raise SettlementError('门店冲回与原审批不一致')
        tx = by_id.get(record.customer_transaction_id)
        if (not applied or applied.adjustment_id in seen_debits or applied.refund_request_id != record.client_request_id
                or applied.amount_hundredths != part.provider_due
                or (applied.refund_amount_hundredths or applied.amount_hundredths) != _hundredths(record.amount)
                or record.recovered_amount != record.amount or record.recovered_coin_units_per_coin != LEGACY_COIN_UNITS
                or not tx or tx.tx_type != 'REFUND'
                or tx.wallet_id != funds.payment.wallet_id or tx.amount != record.amount
                or tx.coin_units_per_coin != LEGACY_COIN_UNITS or tx.operator_account_id != record.operator_account_id
                or tx.balance_before + tx.amount != tx.balance_after):
            raise SettlementError('追缴核销与老板退款凭证不一致')
        linked.add(tx.pk)
        seen_debits.add(applied.adjustment_id)
    if reversals != {t.pk for t in rows if t.reversal_of_id}:
        raise SettlementError('存在未关联的额外冲正')
    if linked != {t.pk for t in rows if t.tx_type == 'REFUND'} or len(unused) > 1:
        raise SettlementError('退款或已收款未唯一关联')
    approval = next(iter(unused.values()), None)
    if approval and approval.adjustment_id in seen_debits:
        raise SettlementError('追缴已用于原退款')
    part = _refund_part(order, policy, returned, amount)
    if shop_used + part.shop_return > _hundredths(order.shop_income):
        raise SettlementError('门店原分账不足以冲回，须核对已发佣金和补资')
    if amount:
        # Never debit an approval whose counterpart cannot be posted exactly.
        _tenths(part.shop_return)
        if not applying and (not approval or approval.amount_hundredths != part.provider_due
                             or (approval.refund_amount_hundredths or approval.amount_hundredths) != _hundredths(amount)):
            raise SettlementError('须先按本次责任金额完成原工单的财务审批和追缴')
    return approval, part, _tenths(shop_used)
