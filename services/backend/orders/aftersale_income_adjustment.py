"""Store evidence and platform decision for an offline-verified income adjustment."""
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from club_accounts.models import ClubAccount, LegacyAccountMap
from console.permissions import get_account_permissions, is_console_account
from engagement.confirmation import aftersale_deadline, refund_within_aftersale_window
from stores.db import transaction
from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
from wallet.deposit_amounts import deposit_pool_balance
from wallet.models import Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import WalletAddressingError, get_wallet

from .payment_calculation import recoverable, waterfall
from .financial_lock import lock_order_money
from .models import AfterSale, AfterSaleIncomeAdjustment, Order
from .refunds import RefundError, request_fingerprint, reverse_order_entry_locked


STORE_PERMISSION = 'aftersale:income_adjustment'
PLATFORM_PERMISSION = 'aftersale_income_adjustment:review'


class AdjustmentConflict(APIException):
    status_code = 409
    default_code = 'AFTERSALE_INCOME_ADJUSTMENT_CONFLICT'


class ApprovalRefused(AdjustmentConflict):
    default_code = 'AFTERSALE_ADJUSTMENT_APPROVAL_REFUSED'


class AlreadyReviewed(AdjustmentConflict):
    default_code = 'AFTERSALE_ADJUSTMENT_ALREADY_REVIEWED'


def _scope(case, key, provider_id):
    history = case.history
    if not isinstance(history, list):
        raise AdjustmentConflict('原售后记录待核对')
    openings = [row for row in history if isinstance(row, dict) and row.get('status') == 'OPEN'
                and not row.get('event') and row.get('client_request_id') == key and not row.get('resolved_at')]
    opened_at = None
    if len(openings) == 1 and isinstance(openings[0].get('created_at'), str):
        try:
            opened_at = parse_datetime(openings[0]['created_at'])
        except ValueError:
            pass
    order = case.order
    cutoff = aftersale_deadline(order)
    if (not opened_at or timezone.is_naive(opened_at) or not cutoff or not order.in_service_at
            or not order.in_service_at <= opened_at < cutoff or case.account_id != order.customer_account_id):
        raise AdjustmentConflict('原售后须有截止前的开案记录')
    if (openings[0].get('addon_payment_id') is not None
            or (case.client_request_id == key and case.addon_payment_id is not None)):
        raise AdjustmentConflict('原售后轮次仅关联加购，不能调整主单收益')
    latest = [row for row in history if isinstance(row, dict) and row.get('client_request_id') == key
              and row.get('created_at') == openings[0]['created_at'] and 'affected_provider_account_ids' in row]
    if not latest:
        raise AdjustmentConflict('原售后的陪玩范围待核对')
    scope = latest[-1]['affected_provider_account_ids']
    if scope is not None and (not isinstance(scope, list) or provider_id not in scope):
        raise ValidationError('只能针对原工单涉及的陪玩申请调账')
    return opened_at


def _original_credit(order, provider_id, income_id, *, refund_id=None):
    from wallet.settlement_display import SETTLED, order_settlement_status, precise_provider_income
    from .addon_funding_models import OrderAddonSettlement
    from .precise_settlement_models import OrderPreciseSettlementShare

    if order.is_gift_snapshot:
        raise ValidationError('本入口用于原服务收益调账')
    cycles = set(order.providers.filter(provider_account_id=provider_id).values_list('provider_business_cycle', flat=True))
    cycle = next(iter(cycles)) if len(cycles) == 1 else None
    credit = Transaction.objects.select_related('wallet').filter(pk=income_id, order=order,
        wallet__account_id=provider_id, tx_type=Transaction.TxType.INCOME, status=Transaction.Status.SUCCESS,
        reversal_of__isnull=True, amount__gt=0, remark=f'订单收入：{order.order_no}').first()
    if (not cycle or not credit or not credit.wallet.user_id or credit.balance_before + credit.amount != credit.balance_after
            or credit.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or credit.reversals.exists() or not LegacyAccountMap.objects.filter(account_id=provider_id,
                                                                               legacy_user_id=credit.wallet.user_id).exists()):
        raise AdjustmentConflict('原陪玩实际到账凭证待核对')
    service_credits = OrderPreciseSettlementShare.objects.filter(settlement__order=order, provider_account_id=provider_id,
        provider_id=credit.wallet.user_id, provider_business_cycle=cycle, income_transaction__isnull=False)
    if (OrderAddonSettlement.objects.filter(income_transaction_id=income_id).exists()
            or (service_credits.exists() and not service_credits.filter(income_transaction_id=income_id).exists())):
        raise AdjustmentConflict('原流水不属于该陪玩在主单的服务收益')
    original = convert_coin_units(credit.amount, credit.coin_units_per_coin, COIN_HUNDREDTHS)
    precise = precise_provider_income(order, provider_id, credit.wallet.user_id, include_addons=False)
    if precise is None:
        # A partial refund puts the general display in REVIEW. Only the signed
        # refund flow can continue, after _refund_limit verifies every prior debit.
        continuation = (refund_id and order.has_wallet_split and order.settled_at
                        and order.status == 'COMPLETED' and order.payment_status == 'PARTIALLY_REFUNDED'
                        and order.refund_records.exists())
        valid = bool(credit.coin_units_per_coin == LEGACY_COIN_UNITS
            and (continuation or order_settlement_status(order) == SETTLED)
            and order.providers.filter(provider_account_id=provider_id,
            provider_id=credit.wallet.user_id, provider_business_cycle=cycle, settled_at__isnull=False,
            provider_income=credit.amount).exists())
    else:
        posted = precise['posted_income']
        valid = bool(precise['posted_at'] and posted is not None and
                     convert_coin_units(posted, precise['coin_units_per_coin'], COIN_HUNDREDTHS) == original)
    if not valid:
        raise AdjustmentConflict('原陪玩已入账收益无法确认')
    return credit, cycle, original


def _intent(case_id, case_key, provider_id, income_id, amount, reason, reference, refund_id=None, refund_amount=None, customer=None):
    facts = [case_id, case_key, provider_id, income_id, reference]
    if customer is not None:
        facts.extend(['COMPENSATION', *customer])
    if refund_id is not None:
        facts.append(refund_id)
        if refund_amount is not None:
            facts.append(refund_amount)
    return request_fingerprint(amount, reason, facts)


def _refund_limit(order, case, case_key, credit, amount, refund_id, refund_amount, *, current=None):
    from .order_funds import OrderFunds
    from .wallet_split import refund_approval
    from .settlement import SettlementError

    if refund_amount is None:
        refund_amount = amount
    if (not isinstance(refund_id, str) or not refund_id.strip() or len(refund_id) > 64
            or not order.has_wallet_split or type(amount) is not int or amount <= 0
            or type(refund_amount) is not int or refund_amount <= 0 or refund_amount % COIN_HUNDREDTHS
            or order.status != 'COMPLETED' or not order.settled_at or order.payment_status not in ('PAID', 'PARTIALLY_REFUNDED')
            or case.status != 'OPEN' or case.client_request_id != case_key or case.resolved_at is not None
            or not refund_within_aftersale_window(order)
            or order.refund_records.filter(client_request_id=refund_id).exists()):
        raise AdjustmentConflict('原退款请求或金额无效')
    try:
        coins = convert_coin_units(refund_amount, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
        outstanding, part, _ = refund_approval(OrderFunds(order), coins,
                                               writing=True, exclude=current, applying=True)
        if part.provider_due != amount:
            raise AdjustmentConflict('陪玩追缴金额与原付款赔偿比例不一致')
    except (ValueError, SettlementError) as exc:
        raise AdjustmentConflict(str(exc)) from exc
    if outstanding or credit.wallet.account_id != order.provider_account_id:
        raise AdjustmentConflict('仍有未核销的原追缴')
    return convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def _collect_shop_return(order, row):
    """Both refund sources are collected under the same finance decision, before either can be spent."""

    amount = (row.refund_amount_hundredths or row.amount_hundredths) - row.amount_hundredths
    wallets = Wallet.objects.select_for_update().filter(
        pk__in=order.transactions.values('wallet_id')).order_by('pk')
    locked = {wallet.pk: wallet for wallet in wallets}
    if any(w.coin_units_per_coin != LEGACY_COIN_UNITS for w in locked.values()):
        raise AdjustmentConflict('原钱包已换单位，须重新核对退款')
    if not amount:
        return
    original = order.transactions.get(tx_type='SHOP_INCOME', status='SUCCESS', reversal_of=None)
    shop = locked[original.wallet_id]
    debit = convert_coin_units(amount, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
    try:
        protected = deposit_pool_balance(shop)
    except ValueError as exc:
        raise ApprovalRefused('门店受保护押金精度待核对') from exc
    if not shop.is_active or debit <= 0 or shop.balance - max(protected, 0) < debit:
        raise ApprovalRefused('门店扣除受保护押金后余额不足，追缴仍待审核')
    try:
        row.shop_reversal = reverse_order_entry_locked(order, original, shop, -debit,
            source='COMMISSION', remark=f'售后门店分账冲回 #{row.pk}')
    except RefundError as exc:
        raise ApprovalRefused(str(exc)) from exc


def verify_refund_approval(row, order, credit, cycle):
    verify_adjustment_transaction(row)
    if (row.status != 'APPROVED' or not row.platform_reviewer_id or not row.decision_request_id
            or not row.offline_reference or not row.refund_request_id or row.original_income_id != credit.pk
            or row.provider_account_id != order.provider_account_id or row.provider_business_cycle != cycle
            or row.case.order_id != order.pk or row.case_opened_at != _scope(row.case, row.case_request_id,
                                                                            row.provider_account_id)
            or row.request_fingerprint != _intent(row.case_id, row.case_request_id, row.provider_account_id,
                    credit.pk, row.amount_hundredths, row.reason, row.offline_reference, row.refund_request_id, row.refund_amount_hundredths)):
        raise AdjustmentConflict('原申请、财务审批与责任追缴不符')


def _request_proof(row, order):
    customer = None
    if row.compensation_customer_id:
        if row.compensation_customer_id != order.customer_account_id or row.refund_request_id is not None:
            raise AdjustmentConflict('原订单与赔付收款人不符')
        customer = (order.pk, order.customer_account_id, order.business_cycle)
    return _intent(row.case_id, row.case_request_id, row.provider_account_id, row.original_income_id,
                   row.amount_hundredths, row.reason, row.offline_reference, row.refund_request_id,
                   row.refund_amount_hundredths, customer)


def _pay_compensation(row, order):
    from engagement.models import PointFundingLot
    from wallet.money import coin_amount_limit
    from wallet.notifier import notify_wallet_update

    try:
        buyer = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id,
                           for_update=True, create=False, bind_missing=False)
    except WalletAddressingError as exc:
        raise AdjustmentConflict('老板钱包归属待核对') from exc
    if (not buyer or not buyer.is_active or buyer.account_id != order.customer_account_id
            or buyer.user_id != order.customer_id or buyer.account.account_type != ClubAccount.AccountType.BOSS
            or buyer.account.business_cycle != order.business_cycle):
        raise ApprovalRefused('老板钱包或原业务周期待核对')
    units = buyer.coin_units_per_coin
    try:
        amount = convert_coin_units(row.amount_hundredths, COIN_HUNDREDTHS, units)
    except ValueError as exc:
        raise ApprovalRefused('老板钱包无法精确登记赔付金额') from exc
    before = buyer.balance
    if before + amount > coin_amount_limit(units):
        raise ApprovalRefused('赔付后余额超过系统范围')
    buyer.balance += amount
    buyer.save(update_fields=['balance'])
    row.compensation_credit = Transaction.objects.create(wallet=buyer, tx_type=Transaction.TxType.ADJUST,
        amount=amount, coin_units_per_coin=units, balance_before=before, balance_after=buyer.balance,
        remark=f'售后赔付 #{row.pk}')
    row.compensation_lot = PointFundingLot.objects.create(account_id=buyer.account_id,
        source_key=f'compensation:{row.pk}', remaining=amount, coin_units_per_coin=units, kind='COMPENSATION')
    transaction.on_commit(lambda: notify_wallet_update(buyer))


def verify_adjustment_transaction(row):
    if row.status != AfterSaleIncomeAdjustment.Status.APPROVED:
        return
    difference = (row.refund_amount_hundredths or row.amount_hundredths) - row.amount_hundredths
    debit = row.shop_reversal
    if difference < 0 or bool(difference) != bool(debit):
        raise AdjustmentConflict('审批与门店冲回金额不一致')
    if debit:
        original = debit.reversal_of
        if (not original or original.order_id != row.case.order_id or original.wallet_id != debit.wallet_id
                or original.tx_type != 'SHOP_INCOME' or original.status != 'SUCCESS' or original.reversal_of_id
                or original.coin_units_per_coin != LEGACY_COIN_UNITS or original.amount < -debit.amount
                or debit.order_id != row.case.order_id or debit.tx_type != 'SHOP_INCOME' or debit.status != 'SUCCESS'
                or debit.coin_units_per_coin != LEGACY_COIN_UNITS or convert_coin_units(
                    debit.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) != -difference
                or debit.balance_before + debit.amount != debit.balance_after
                or debit.remark != f'售后门店分账冲回 #{row.pk}' or debit.reversals.exists()):
            raise AdjustmentConflict('门店分账冲回凭证待核对')
    posted = row.adjustment
    if (not posted or posted.wallet_id != row.original_income.wallet_id or posted.order_id is not None
            or posted.tx_type != Transaction.TxType.ADJUST or posted.status != Transaction.Status.SUCCESS
            or posted.reversal_of_id or posted.reversals.exists() or posted.operator_account_id or posted.operator_id
            or not row.decided_at or not row.created_at <= posted.created_at <= row.decided_at
            or posted.remark != f'售后收益调账 #{row.pk}'
            or posted.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or posted.balance_before + posted.amount != posted.balance_after
            or convert_coin_units(posted.amount, posted.coin_units_per_coin, COIN_HUNDREDTHS) != -row.amount_hundredths):
        raise AdjustmentConflict('已审批调账的实扣流水待核对')
    if not row.compensation_customer_id:
        return
    order = row.case.order
    original, credit, lot = row.original_income, row.compensation_credit, row.compensation_lot
    if (not credit or not lot or row.request_fingerprint != _request_proof(row, order)
            or not row.platform_reviewer_id or not row.decision_request_id
            or original.order_id != order.pk or original.wallet.account_id != row.provider_account_id
            or original.tx_type != 'INCOME' or original.status != 'SUCCESS' or original.reversal_of_id
            or original.remark != f'订单收入：{order.order_no}' or original.reversals.exists()
            or original.balance_before + original.amount != original.balance_after
            or original.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or convert_coin_units(original.amount, original.coin_units_per_coin, COIN_HUNDREDTHS) < row.amount_hundredths
            or credit.wallet.account_id != row.compensation_customer_id or credit.wallet.user_id != order.customer_id
            or credit.tx_type != 'ADJUST' or credit.status != 'SUCCESS' or credit.reversal_of_id or credit.order_id
            or credit.reversals.exists() or credit.operator_id or credit.operator_account_id
            or not posted.created_at <= credit.created_at <= row.decided_at or credit.remark != f'售后赔付 #{row.pk}'
            or credit.balance_before + credit.amount != credit.balance_after
            or credit.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or convert_coin_units(credit.amount, credit.coin_units_per_coin, COIN_HUNDREDTHS) != row.amount_hundredths
            or lot.kind != 'COMPENSATION' or lot.account_id != row.compensation_customer_id
            or lot.source_key != f'compensation:{row.pk}' or lot.coin_units_per_coin not in (credit.coin_units_per_coin, COIN_HUNDREDTHS)
            or convert_coin_units(lot.remaining, lot.coin_units_per_coin, COIN_HUNDREDTHS) > row.amount_hundredths):
        raise AdjustmentConflict('赔付发放与责任人实扣不一致')


def serialize(row):
    verify_adjustment_transaction(row)
    result = {'id': row.pk, 'case_id': row.case_id, 'order_id': row.case.order_id,
            'provider_account_id': row.provider_account_id, 'income_transaction_id': row.original_income_id,
            'amount': row.amount_hundredths, 'coin_units_per_coin': COIN_HUNDREDTHS,
            'status': row.status, 'offline_reference': row.offline_reference, 'reason': row.reason,
            'case_opened_at': row.case_opened_at, 'created_at': row.created_at,
            'decision_reason': row.decision_reason, 'decided_at': row.decided_at, 'adjustment_transaction_id': row.adjustment_id}
    if row.compensation_customer_id:
        result.update(customer_account_id=row.compensation_customer_id,
                      compensation_transaction_id=row.compensation_credit_id, compensation_lot_id=row.compensation_lot_id)
    return result


def _confirmed_amount(credit):
    rows = AfterSaleIncomeAdjustment.objects.filter(original_income=credit, status=AfterSaleIncomeAdjustment.Status.APPROVED)
    total = 0
    for row in rows.select_related('adjustment', 'original_income'):
        verify_adjustment_transaction(row)
        total += row.amount_hundredths
    return total


def _remaining(credit, original):
    try:
        return recoverable(original, _confirmed_amount(credit))
    except ValueError as exc:
        raise AdjustmentConflict('原收益与累计追缴待核对') from exc


def original_service_sources(case, case_key):
    order = case.order
    names = dict(order.providers.exclude(provider_account_id=None).values_list(
        'provider_account_id', 'provider_name_snapshot'))
    candidates = order.transactions.filter(wallet__account_id__in=names, tx_type=Transaction.TxType.INCOME,
        status=Transaction.Status.SUCCESS, amount__gt=0, remark=f'订单收入：{order.order_no}').order_by('pk')
    sources = []
    for income_id, provider_id in candidates.values_list('pk', 'wallet__account_id'):
        try:
            _scope(case, case_key, provider_id)
            credit, _, original = _original_credit(order, provider_id, income_id)
            remaining = _remaining(credit, original)
        except (AdjustmentConflict, ValidationError):
            continue
        if remaining > 0:
            sources.append({'provider_account_id': provider_id, 'provider_name': names[provider_id],
                'income_transaction_id': income_id, 'amount': original, 'recoverable_amount': remaining,
                'coin_units_per_coin': COIN_HUNDREDTHS, 'posted_at': credit.created_at})
    return sources


@transaction.atomic
def submit(case, *, actor, provider_id, income_id, amount, reference, reason, key, case_key=None, refund_request_id=None,
           refund_amount_hundredths=None, compensation=False):
    alias = transaction.get_connection().alias
    if case._state.db != alias or actor._state.db != alias:
        raise AdjustmentConflict('工单与经办账号须属于本店')
    order = Order.objects.select_for_update().get(pk=case.order_id)
    case = AfterSale.objects.select_for_update().get(pk=case.pk, order=order)
    current = ClubAccount.objects.filter(pk=actor.pk, account_type=ClubAccount.AccountType.STAFF,
        business_cycle=actor.business_cycle, is_active=True, can_login=True, license_membership_active=True).first()
    if not is_console_account(current) or STORE_PERMISSION not in get_account_permissions(current):
        raise PermissionDenied('当前账号无权从售后发起收益调账')
    saved = case.income_adjustments.filter(client_request_id=key).first()
    if case_key is None:
        case_key = saved.case_request_id if saved else case.client_request_id
    if refund_amount_hundredths is not None and refund_request_id is None:
        raise AdjustmentConflict('退款金额须关联原退款请求')
    if refund_request_id is not None:
        if type(amount) is not int or amount <= 0 or not isinstance(reference, str) or len(reference) > 160:
            raise AdjustmentConflict('退款金额或线下凭证不符')
        if not reference.strip() or not reason.strip():
            raise AdjustmentConflict('须提供原线下凭证和退款原因')
        reason = f'退款追缴 [{refund_request_id}] {reason}'
        if len(reason) > 255:
            raise AdjustmentConflict('退款说明过长')
    if compensation and (not order.customer_account_id or refund_request_id is not None):
        raise AdjustmentConflict('赔付须有原订单老板，不能同时用于退款追缴')
    customer = (order.pk, order.customer_account_id, order.business_cycle) if compensation else None
    fingerprint = _intent(case.pk, case_key, provider_id, income_id, amount, reason, reference,
                          refund_request_id, refund_amount_hundredths, customer)
    if saved:
        if (saved.request_fingerprint, saved.requested_by_id, saved.requester_business_cycle) != (
                fingerprint, current.pk, current.business_cycle):
            raise AdjustmentConflict('操作编号已用于其他调账申请')
        return saved
    opened_at = _scope(case, case_key, provider_id)
    credit, cycle, original = _original_credit(order, provider_id, income_id, refund_id=refund_request_id)
    if refund_request_id is not None:
        original = _refund_limit(order, case, case_key, credit, amount, refund_request_id, refund_amount_hundredths)
    elif order.has_wallet_split:
        raise AdjustmentConflict('该试切单须明确关联原退款请求')
    if amount > _remaining(credit, original):
        raise AdjustmentConflict('申请金额超过此笔原到账可追回金额')
    if case.income_adjustments.filter(original_income=credit, offline_reference=reference).exclude(status='REJECTED').exists():
        raise AdjustmentConflict('该线下核对凭证已有调账申请')
    return AfterSaleIncomeAdjustment.objects.create(case=case, case_opened_at=opened_at, case_request_id=case_key,
        provider_account_id=provider_id, provider_business_cycle=cycle, original_income=credit, amount_hundredths=amount,
        refund_request_id=refund_request_id, refund_amount_hundredths=refund_amount_hundredths,
        compensation_customer_id=order.customer_account_id if compensation else None,
        request_fingerprint=fingerprint, offline_reference=reference, reason=reason, requested_by=current,
        requester_business_cycle=current.business_cycle, client_request_id=key)


@transaction.atomic
def review(candidate, *, current_reviewer, decision, reason, key):
    if candidate._state.db != transaction.get_connection().alias:
        raise AdjustmentConflict('审批单不属于本店')
    if candidate.status == AfterSaleIncomeAdjustment.Status.PENDING:
        try:
            admit_wallet_write()
        except WalletBookWritePaused:
            candidate.refresh_from_db(fields=['status'])
            if candidate.status == AfterSaleIncomeAdjustment.Status.PENDING:
                raise
    order = Order.objects.select_for_update().get(pk=candidate.case.order_id)
    row = AfterSaleIncomeAdjustment.objects.select_for_update().get(pk=candidate.pk, case__order=order)
    if row.compensation_customer_id != candidate.compensation_customer_id:
        raise AdjustmentConflict('审批用途或收款账号已变化')
    actor = current_reviewer()
    target = AfterSaleIncomeAdjustment.Status.APPROVED if decision == 'APPROVE' else AfterSaleIncomeAdjustment.Status.REJECTED
    if row.status != AfterSaleIncomeAdjustment.Status.PENDING:
        verify_adjustment_transaction(row)
        if (row.platform_reviewer_id, row.decision_request_id) != (actor.pk, key):
            raise AlreadyReviewed('该申请已由另一审核操作处理，请查看审核记录')
        if (row.status, row.decision_reason) != (target, reason):
            raise AdjustmentConflict('该调账已审核，请按原内容核对')
        return row
    if AfterSaleIncomeAdjustment.objects.filter(platform_reviewer_id=actor.pk, decision_request_id=key).exists():
        raise AdjustmentConflict('操作编号已用于其他调账审批')
    if target == AfterSaleIncomeAdjustment.Status.APPROVED:
        if row.refund_request_id is not None or row.compensation_customer_id:
            lock_order_money()
        case = AfterSale.objects.select_for_update().get(pk=row.case_id, order=order)
        fingerprint = _request_proof(row, order)
        if (row.request_fingerprint != fingerprint or row.case_opened_at != _scope(case, row.case_request_id, row.provider_account_id)):
            raise AdjustmentConflict('原调账申请或售后轮次待核对')
        credit, cycle, original = _original_credit(order, row.provider_account_id, row.original_income_id,
                                                   refund_id=row.refund_request_id)
        if row.refund_request_id is not None:
            original = _refund_limit(order, case, row.case_request_id, credit, row.amount_hundredths,
                                     row.refund_request_id, row.refund_amount_hundredths, current=row.pk)
        elif order.has_wallet_split:
            raise AdjustmentConflict('该试切单缺少退款请求')
        if cycle != row.provider_business_cycle or row.amount_hundredths > _remaining(credit, original):
            raise AdjustmentConflict('原业务周期或可追回金额已变化')
        try:
            wallet = get_wallet(account_id=row.provider_account_id, user_id=credit.wallet.user_id,
                                for_update=True, create=False, bind_missing=False)
        except WalletAddressingError as exc:
            raise AdjustmentConflict('原陪玩钱包归属待核对') from exc
        if (not wallet or wallet.pk != credit.wallet_id or not wallet.is_active
                or not ClubAccount.objects.filter(pk=row.provider_account_id, account_type=ClubAccount.AccountType.PROVIDER,
                                                   business_cycle=cycle).exists()):
            raise AdjustmentConflict('原陪玩钱包归属或业务周期已变化')
        try:
            amount = convert_coin_units(row.amount_hundredths, COIN_HUNDREDTHS, wallet.coin_units_per_coin)
        except ValueError as exc:
            raise AdjustmentConflict('原陪玩钱包尚不能精确登记该笔调账') from exc
        deductions, missing = waterfall(amount, {'WALLET': max(wallet.balance, 0)}, ('WALLET',))
        if missing:
            raise ApprovalRefused('陪玩可用余额不足，调账仍待审核')
        actor = current_reviewer()
        if row.refund_request_id is not None:
            _collect_shop_return(order, row)
        before = wallet.balance
        wallet.balance -= deductions['WALLET']
        wallet.save(update_fields=['balance'])
        # The approval links the independent provider debit to its original service credit.
        row.adjustment = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.ADJUST,
            amount=-amount, coin_units_per_coin=wallet.coin_units_per_coin, balance_before=before,
            balance_after=wallet.balance, remark=f'售后收益调账 #{row.pk}')
        from wallet.notifier import notify_wallet_update
        if row.compensation_customer_id:
            _pay_compensation(row, order)
            if current_reviewer().pk != actor.pk:
                raise PermissionDenied('赔付审批人已变化')
        transaction.on_commit(lambda: notify_wallet_update(wallet))
    row.status, row.platform_reviewer_id, row.decision_request_id = target, actor.pk, key
    row.decision_reason, row.decided_at = reason, timezone.now()
    row.save(update_fields=['status', 'platform_reviewer_id', 'decision_request_id', 'decision_reason', 'decided_at', 'adjustment', 'shop_reversal',
                            'compensation_credit', 'compensation_lot'])
    verify_adjustment_transaction(row)
    return row
