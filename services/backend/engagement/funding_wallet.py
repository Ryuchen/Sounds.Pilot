"""Locked source-ledger operations for the new boss payment flow.

The caller must include these operations, wallet debit/refund, transaction
records and order changes in one outer store transaction. Service payment
entry points use them when the corresponding funding flow is enabled.
"""
from django.conf import settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from wallet.adjustment_receipts import has_unverified_principal_adjustment
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.models import RechargeRecord, Wallet
from .funding_plan import (AvailablePart, FundingPlanError, RefundablePart,
                           plan_payment, plan_refund)
from .models import ClubOperationConfig, OrderFundingAllocation, PointFundingLot, VipTier
from .services import _funding_lot_parts, _restore_legacy_funding_lot, config, locked_profile, wallet_funding_parts


def parse_funding_selection(data, *, units=LEGACY_COIN_UNITS):
    limit = coin_amount_limit(units)
    values = []
    for key in ('gift_balance_amount', 'compensation_balance_amount'):
        value = data.get(key, 0)
        if isinstance(value, str) and len(value) <= len(str(limit)) and value.isascii() and value.isdigit():
            value = int(value)
        if type(value) is not int or value < 0 or value > limit or value % units:
            raise ValidationError('赠送和赔付金额须为非负整数店币')
        values.append(convert_coin_units(value, units, LEGACY_COIN_UNITS))
    if any(values) and not getattr(settings, 'BOSS_FUNDING_SELECTION_ENABLED', False):
        raise ValidationError('赠送和赔付余额选择暂未开放')
    return tuple(values)


def settlement_cash(wallet, amount, gift, compensation):
    from orders.compensation import checkout_cash
    units = wallet.coin_units_per_coin if wallet else LEGACY_COIN_UNITS
    principal = convert_coin_units(amount - gift - compensation, LEGACY_COIN_UNITS, units)
    return principal + checkout_cash(wallet, convert_coin_units(compensation, LEGACY_COIN_UNITS, units))


def funding_quote(wallet, amount, gift, compensation, *, default_wallet_units=False, precise_provider=None,
                  store_funding_required=0, account_id=None, check_adjustment_principal=False):
    """Quote against the wallet and its verified owner, including an unbound legacy wallet."""
    if gift + compensation > amount:
        raise ValidationError('赠送和赔付不能超过应付金额')
    enabled = bool(getattr(settings, 'BOSS_FUNDING_SELECTION_ENABLED', False) and amount > 0)
    units = wallet.coin_units_per_coin if wallet else LEGACY_COIN_UNITS
    if units != LEGACY_COIN_UNITS and precise_provider is None and (not default_wallet_units or enabled):
        raise ValidationError('该付款方式的钱包记账单位待核对')
    if enabled and amount % LEGACY_COIN_UNITS:
        raise ValidationError('订单金额不是整数店币，请联系门店核对价格')
    if wallet:
        owner_id = wallet.account_id if account_id is None else account_id
        if not owner_id or wallet.account_id not in (None, owner_id):
            raise ValidationError('钱包余额与资金来源不一致，请联系门店核对')
        rows = list(PointFundingLot.objects.filter(account_id=owner_id, remaining__gt=0)
                    .values('remaining', 'coin_units_per_coin', 'kind', 'gift_remaining', 'source_key'))
        if (any(row['coin_units_per_coin'] > units for row in rows)
                or sum(convert_coin_units(row['remaining'], row['coin_units_per_coin'], units) for row in rows) != wallet.balance):
            raise ValidationError('钱包余额与资金来源不一致，请联系门店核对')
        if units != LEGACY_COIN_UNITS and any(row['kind'] == PointFundingLot.Kind.RECHARGE
                                             and row['gift_remaining'] is None for row in rows):
            raise ValidationError('充值资金来源缺少赠送快照，请先核对')
        if check_adjustment_principal:
            _check_adjustment_principal(wallet.pk, (row['source_key'] for row in rows
                                                  if row['kind'] == PointFundingLot.Kind.PREPAID))
    balances = wallet_funding_parts(wallet, account_id=account_id) if wallet else {
        'prepaid_balance': 0, 'gift_balance': 0, 'compensation_balance': 0}
    gift, compensation = (gift, compensation) if enabled else (0, 0)
    principal = convert_coin_units(amount - gift - compensation, LEGACY_COIN_UNITS, units)
    available = settlement_cash(wallet, amount, gift, compensation) if precise_provider is not None else principal
    gift = convert_coin_units(gift, LEGACY_COIN_UNITS, units)
    compensation = convert_coin_units(compensation, LEGACY_COIN_UNITS, units)
    sufficient = bool(wallet and wallet.is_active and balances['gift_balance'] >= gift
                      and balances['compensation_balance'] >= compensation and balances['prepaid_balance'] >= principal
                      and (precise_provider is None or available + store_funding_required >= precise_provider))
    return {'funding_selection_enabled': enabled, 'balance_sufficient': sufficient, **balances,
            **({'store_funding_required': store_funding_required} if store_funding_required else {}),
            **({'funding_error': '本单本金不足以覆盖陪玩收益，请调低赠送或赔付使用量'}
               if precise_provider is not None and available + store_funding_required < precise_provider else {})}


def _in_transaction():
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('资金来源变更必须与钱包及订单处于同一事务')


def _check_adjustment_principal(wallet_id, source_keys):
    if has_unverified_principal_adjustment(wallet_id, source_keys):
        raise ValidationError('原调账无法核实为本金，请先核对')


def _owned_wallet(order, wallet):
    if not order.pk or not order.customer_account_id or wallet.account_id != order.customer_account_id:
        raise ValidationError('订单和钱包的所属账号不一致')
    return Wallet.objects.select_for_update().get(pk=wallet.pk, account_id=order.customer_account_id)


def lock_refund_lots(account_id, lot_ids, error):
    _in_transaction()
    lots = {lot.pk: lot for lot in PointFundingLot.objects.select_for_update().filter(
        pk__in=lot_ids, account_id=account_id).order_by('pk')}
    if len(lots) != len(lot_ids):
        raise ValidationError(error)
    return lots


def restore_source_locked(row, lot, delta, source_units, wallet_units):
    # 原分配始终用付款单位累计，只有退回当前余额时才换算。
    _in_transaction()
    if type(delta) is not int or not 0 <= delta <= row.amount - row.refunded_amount:
        raise ValidationError('退款来源金额异常，请先核对')
    if not delta:
        return
    amount = convert_coin_units(delta, source_units, wallet_units)
    gift = amount if lot.kind == PointFundingLot.Kind.RECHARGE and row.kind == 'GIFT' else 0
    _restore_legacy_funding_lot(lot, amount, gift, units=wallet_units)
    row.refunded_amount += delta
    row.save(update_fields=['refunded_amount'])


def validate_order_funding_sources(order, rows):
    """Check every original source, including ones not used by this refund."""
    for row in rows:
        lot = row.lot
        allowed_kinds = ({'PREPAID', 'GIFT'} if lot.kind == PointFundingLot.Kind.RECHARGE
                         else {lot.kind} if lot.kind in OrderFundingAllocation.Kind.values else set())
        if (row.order_id != order.pk or lot.account_id != order.customer_account_id
                or (lot.source_key.startswith('compensation:') and row.kind != 'COMPENSATION')
                or row.kind not in allowed_kinds or row.amount <= 0
                or row.refunded_amount > row.amount
                or (lot.kind == PointFundingLot.Kind.RECHARGE and lot.gift_remaining is None)):
            raise ValidationError('订单资金来源类别或归属不一致，请先核对')


def _recharge_gifts(lots):
    ids = []
    for lot in lots:
        if lot.kind == PointFundingLot.Kind.RECHARGE:
            try:
                ids.append(int(lot.source_key.split(':')[1]))
            except (IndexError, ValueError):
                continue
    return {f'recharge:{pk}': gift for pk, gift in
            RechargeRecord.objects.filter(pk__in=ids).values_list('pk', 'gift_amount')}


def snapshot_payment_funding_terms(account_id, paid_at):
    """Freeze the buyer's membership and switch state inside a payment transaction."""
    from club_accounts.models import ClubAccount
    from users.models import BossType
    _in_transaction()
    config()  # Establish the singleton before locking it.
    operation = ClubOperationConfig.objects.select_for_update().get(pk=1)
    account = ClubAccount.objects.select_for_update().get(pk=account_id)
    profile = locked_profile(account)
    tier = None
    if account.boss_type_id:
        boss_type = BossType.objects.select_for_update().filter(pk=account.boss_type_id, is_active=True).first()
        if boss_type:
            tier = VipTier.objects.select_for_update().filter(boss_type_id=boss_type.pk, active=True).first()
    rate = tier.points_rate if tier else operation.base_points_rate
    if type(rate) is not int or not 0 <= rate <= 1000:
        raise ValidationError('门店会员积分倍率无效，请联系管理员核对')
    day = timezone.localtime(paid_at).date()
    birthday = profile.birthday
    from .vip_policy import birthday_points_multiplier
    birthday_multiplier = birthday_points_multiplier(operation, tier, birthday, day)
    return {'vip_enabled': operation.vip_enabled, 'points_enabled': operation.points_enabled,
        'vip_tier_id': tier.pk if tier else None, 'vip_level': tier.level if tier else None,
        'points_rate': rate, 'birthday_multiplier': birthday_multiplier}


def snapshot_service_funding_terms(order, *, paid_at, precise_payment=None, store_funding_required=0,
                                   staff_grab=False, staff_personal_limit=None, staff_level_rules=None):
    """Freeze membership terms using the actual payment event's time."""
    _in_transaction()
    if not order.funding_allocations.exists():
        raise ValidationError('订单未记录资金来源')
    order.funding_terms = snapshot_payment_funding_terms(order.customer_account_id, paid_at)
    if precise_payment is not None:
        from .selected_funding_precision import fingerprint_rows, source_facts
        order.funding_terms.update(coin_units_per_coin=COIN_HUNDREDTHS, payment_id=precise_payment.pk,
                                    sources=fingerprint_rows(source_facts(order)))
        if staff_grab:
            from orders.staff_grab_funding import PERSONAL_COMMISSION_KEY, VERSION_KEY
            order.funding_terms[VERSION_KEY] = 1
            if staff_level_rules is not None:
                from orders.staff_grab_level_commission import PAYMENT_KEY, sign_evidence

                order.funding_terms[PAYMENT_KEY] = sign_evidence(order, PAYMENT_KEY, staff_level_rules)
            elif staff_personal_limit is not None:
                order.funding_terms[PERSONAL_COMMISSION_KEY] = {
                    'payment_snapshot': order.game_commission_snapshot, 'maximum_shortfall': staff_personal_limit}
        else:
            order.funding_terms['deposit_mode'] = 'CASH'
        if store_funding_required:
            from orders.precise_discount_funding import PRESTART_RELEASE_KEY, SHORTFALL_KEY
            order.funding_terms[SHORTFALL_KEY] = store_funding_required
            order.funding_terms[PRESTART_RELEASE_KEY] = 1
    order.save(update_fields=['funding_terms'])


def allocate_locked_order_funding(order, wallet, *, gift=0, compensation=0, points_checkout=False,
                                  precise_provider=None, precise_points_provider=None, store_funding_required=0,
                                  check_adjustment_principal=False):
    """Record and deduct sources while the caller holds the enclosing txn.

    Wallet remains unchanged: the caller must debit it before committing.
    A failed plan raises and rolls back its savepoint. Unknown funds are never
    inferred to be principal because that would understate the store liability.
    """
    _in_transaction()
    if getattr(settings, 'BOSS_FUNDING_SELECTION_ENABLED', False):
        from orders.points_checkout import ordinary_settlement_enabled, require_isolated_checkout
        if points_checkout:
            from orders.points_business_access import bind_checkout_order, permits
            if permits(account=order.customer_account, service=order.service,
                       phase='checkout', kind='service'):
                bind_checkout_order(order, order.customer_account, order.service)
            else:
                require_isolated_checkout()
        elif not ordinary_settlement_enabled():
            raise ValidationError('订单资金结算尚未开放，请联系门店')
    with transaction.atomic():
        wallet = _owned_wallet(order, wallet)
        units = wallet.coin_units_per_coin
        required_principal = precise_points_provider if points_checkout else precise_provider
        if units != LEGACY_COIN_UNITS and required_principal is None:
            raise ValidationError('订单资金来源的付款单位待核对')
        if precise_points_provider is not None and (not points_checkout or units != COIN_HUNDREDTHS or gift or compensation):
            raise ValidationError('积分百分位付款的本金来源待核对')
        available = settlement_cash(wallet, order.amount, gift, compensation) if required_principal is not None else None
        amount = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
        gift = convert_coin_units(gift, LEGACY_COIN_UNITS, units)
        compensation = convert_coin_units(compensation, LEGACY_COIN_UNITS, units)
        if store_funding_required:
            from orders.precise_discount_funding import supported_at_checkout
            if (points_checkout or units != COIN_HUNDREDTHS or precise_provider is None
                    or not supported_at_checkout(store_funding_required)
                    or available + store_funding_required != precise_provider):
                raise ValidationError('本单门店补资金额待核对')
        if required_principal is not None and available + store_funding_required < required_principal:
            raise ValidationError('本单本金不足以覆盖陪玩收益')
        if not wallet.is_active or amount <= 0 or wallet.balance < amount:
            raise ValidationError('钱包不可用或余额不足')
        if order.funding_allocations.exists() or order.point_allocations.exists():
            raise ValidationError('订单资金来源已记录，请勿重复扣款')
        lots = list(PointFundingLot.objects.select_for_update().filter(
            account_id=order.customer_account_id, remaining__gt=0).order_by('id'))
        if check_adjustment_principal:
            _check_adjustment_principal(wallet.pk, (lot.source_key for lot in lots
                                                  if lot.kind == PointFundingLot.Kind.PREPAID))
        if units != LEGACY_COIN_UNITS and any(row.kind == PointFundingLot.Kind.RECHARGE and row.gift_remaining is None
                                              for row in lots):
            raise ValidationError('充值资金来源缺少赠送快照，请先核对')
        from .services import funding_lot_in_units
        updated_fields = {lot.pk: funding_lot_in_units(lot, units) for lot in lots}
        tracked = sum(lot.remaining for lot in lots)
        if tracked != wallet.balance:
            raise ValidationError('钱包余额与资金来源不一致，请先核对')
        gifts = _recharge_gifts(lots)
        balances = {lot.pk: _funding_lot_parts(lot, gifts) for lot in lots}
        by_key = {'PREPAID': 'prepaid_balance', 'GIFT': 'gift_balance', 'COMPENSATION': 'compensation_balance'}
        parts = [AvailablePart(lot.pk, kind, balances[lot.pk][key]) for lot in lots
                 for kind, key in by_key.items() if balances[lot.pk][key]]
        try:
            plan = plan_payment(parts, amount, gift=gift, compensation=compensation, units=units)
        except FundingPlanError as exc:
            raise ValidationError(str(exc)) from exc
        selected = {}
        for part in plan:
            values = selected.setdefault(part.lot_id, {'total': 0, 'gift': 0})
            values['total'] += part.amount
            if part.kind == 'GIFT':
                values['gift'] += part.amount
        for lot in lots:
            amounts = selected.get(lot.pk)
            if not amounts:
                continue
            if lot.source_key.startswith('compensation:') or lot.kind == 'COMPENSATION':
                from orders.compensation import verified_award
                verified_award(lot, wallet.pk)
            fields = {'remaining', *updated_fields[lot.pk]}
            if lot.kind == PointFundingLot.Kind.RECHARGE:
                lot.gift_remaining = balances[lot.pk]['gift_balance'] - amounts['gift']
                fields.add('gift_remaining')
            lot.remaining -= amounts['total']
            lot.save(update_fields=fields)
        OrderFundingAllocation.objects.bulk_create([
            OrderFundingAllocation(order=order, lot_id=part.lot_id, kind=part.kind, amount=part.amount)
            for part in plan
        ])
        return plan


def refund_locked_order_funding(order, wallet, amount, *, verified_precise_wallet=False, selected_principal_payment=None,
                                allow_mixed_principal_refund=False, allow_nonprincipal_return=False,
                                legacy_signed_principal=False, native_points_partial=False, prior_selected_refund=None):
    """Restore this order's original source lots; caller credits the wallet."""
    _in_transaction()
    with transaction.atomic():
        wallet = _owned_wallet(order, wallet)
        from .selected_funding_precision import uses_precise_funding, verify_principal_for_negotiation
        from orders.points_service_payment import uses_native_payment, verify_payment_source_units
        native_points = uses_native_payment(order)
        source_units = COIN_HUNDREDTHS if uses_precise_funding(order) or native_points else LEGACY_COIN_UNITS
        principal_negotiation = selected_principal_payment is not None
        if legacy_signed_principal and (source_units != LEGACY_COIN_UNITS
                or wallet.coin_units_per_coin != COIN_HUNDREDTHS or not 0 < amount < order.amount
                or list(order.refund_records.values_list('amount', flat=True)) != [amount]):
            raise ValidationError('旧协商本金返款凭证待核对')
        if native_points_partial and (not native_points or wallet.coin_units_per_coin != COIN_HUNDREDTHS
                or not 0 < amount < order.amount or list(order.refund_records.values_list('amount', flat=True)) != [amount]):
            raise ValidationError('百分位积分单的首笔部分退款待核对')
        returned_before = 0
        if principal_negotiation:
            refunds = list(order.refund_records.order_by('pk').values_list('pk', 'amount'))
            expected = [amount]
            if prior_selected_refund is not None:
                returned_before = prior_selected_refund.amount
                expected.insert(0, returned_before)
                if prior_selected_refund.order_id != order.pk or not refunds or refunds[0][0] != prior_selected_refund.pk:
                    raise ValidationError('选择式本金协商的前轮退款凭证待核对')
            if (source_units != COIN_HUNDREDTHS or wallet.coin_units_per_coin != COIN_HUNDREDTHS
                    or selected_principal_payment.wallet_id != wallet.pk or [units for _, units in refunds] != expected):
                raise ValidationError('选择式本金协商的原付款与退款待核对')
        if (wallet.coin_units_per_coin != LEGACY_COIN_UNITS and not (
                verified_precise_wallet and wallet.coin_units_per_coin == COIN_HUNDREDTHS
                and amount == order.amount) and not (principal_negotiation or legacy_signed_principal or native_points_partial)):
            raise ValidationError('订单资金来源的退款单位待核对')
        if source_units > wallet.coin_units_per_coin:
            raise ValidationError('原付款单位高于当前钱包，请先核对')
        rows = (verify_principal_for_negotiation(order, selected_principal_payment, lock=True,
                                                returned=convert_coin_units(returned_before, LEGACY_COIN_UNITS, source_units),
                                                allow_mixed=allow_mixed_principal_refund,
                                                allow_nonprincipal_return=allow_nonprincipal_return)
                if principal_negotiation else list(order.funding_allocations.select_for_update().order_by('id')))
        if native_points:
            full_return = verified_precise_wallet and amount == order.amount
            if not (full_return or native_points_partial) or any(row.refunded_amount for row in rows):
                raise ValidationError('百分位积分订单须按原付款全额退回本金')
            verify_payment_source_units(order, order.points_redemption.payment, rows)
        if not rows or sum(row.amount for row in rows) != convert_coin_units(order.amount, LEGACY_COIN_UNITS, source_units):
            raise ValidationError('订单资金来源不完整，请先核对')
        if legacy_signed_principal and any(row.kind != 'PREPAID' or row.refunded_amount for row in rows):
            raise ValidationError('旧协商的原本金批次待核对')
        try:
            targets = plan_refund([RefundablePart(row.pk, row.kind, row.amount, row.refunded_amount)
                                   for row in rows], convert_coin_units(amount, LEGACY_COIN_UNITS, source_units), units=source_units)
        except FundingPlanError as exc:
            raise ValidationError(str(exc)) from exc
        if principal_negotiation and not allow_nonprincipal_return and any(
                targets[row.pk] for row in rows if row.kind != 'PREPAID'):
            raise ValidationError('百分位协商须按原本金退回，赠送和赔付仍保留原扣款')
        lots = lock_refund_lots(order.customer_account_id, {row.lot_id for row in rows},
                                '原资金来源不属于订单账号，请先核对')
        # Validate every original allocation against the locked current lot,
        # not just sources consumed by this particular partial refund. Mixed
        # recharge lots can supply only prepaid or gift, never compensation.
        for row in rows:
            row.lot = lots[row.lot_id]
        validate_order_funding_sources(order, rows)
        if (principal_negotiation or legacy_signed_principal) and any(
                lot.coin_units_per_coin != wallet.coin_units_per_coin for lot in lots.values()):
            raise ValidationError('原本金批次记账单位待核对')
        for row in rows:
            restore_source_locked(row, row.lot, targets[row.pk], source_units, wallet.coin_units_per_coin)
        return targets
