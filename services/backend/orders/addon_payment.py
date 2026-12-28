"""Transactional add-on debit, limited by the enabled feature and order scope.

Payment records funding sources; provider income is released by settlement.
"""

from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError

from club_accounts.models import ClubAccount
from console.permissions import get_account_permissions
from engagement.funding_plan import AvailablePart, FundingPlanError, plan_payment
from engagement.models import PointFundingLot
from engagement.services import _funding_lot_parts, funding_lot_in_units
from stores.db import transaction
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookGateUnavailable, WalletBookWritePaused, admit_wallet_write
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import get_wallet, resolve_identity

from .addon_intents import _commission, _hash
from .addon_offers import AddonSelectionError, validate_selection
from .financial_lock import lock_order_money, lock_payroll_if_enabled
from .models import Order, OrderAddonFundingAllocation, OrderAddonIntent, OrderAddonPayment, OrderFinancialLock
from .points_funding_plan import PointsFundingPlanError, plan_service_funding
from .settlement import ProviderShare
from common import db_schema


class AddonWalletUnitChanged(APIException):
    status_code = 409
    default_code = 'WALLET_UNIT_CHANGED'
    default_detail = '加购付款的原报价与钱包单位待核对，请重新报价确认'


def payment_table_exists():
    """A persisted payment must remain visible after a feature is disabled."""
    connection = transaction.get_connection()
    with connection.cursor() as cursor:
        tables = set(db_schema.table_names(connection, cursor))
    if OrderAddonPayment._meta.db_table in tables:
        return True
    if ('django_migrations' not in tables or MigrationRecorder.Migration.objects.using(connection.alias)
            .filter(app='orders', name='0175_orderaddonfundingallocation_orderaddonpayment_and_more').exists()):
        raise DatabaseError('加购付款凭证表缺失，须先核对数据库')
    return False


def _debit_evidence(order):
    query = Transaction.objects.filter(remark=f'订单 {order.order_no} 加购支付')
    if order.customer_account_id:
        return query.filter(wallet__account_id=order.customer_account_id)
    if order.customer_id:
        return query.filter(wallet__user_id=order.customer_id)
    return query


def guard_main_settlement(order):
    """Keep posted payments pending until add-on settlement is implemented."""
    from .settlement import SettlementError
    locked = transaction.get_connection().in_atomic_block
    receipts = OrderAddonPayment.objects.filter(intent__order=order)
    if locked:
        receipts = receipts.select_for_update()
    pending = payment_table_exists() and receipts.exists()
    if not pending:
        # The debit is deliberately not attached to the main order. Its
        # system-generated remark is independent evidence if a receipt or
        # even the entire receipt table has been lost.
        debits = _debit_evidence(order)
        pending = (debits.select_for_update() if locked else debits).exists()
    if pending:
        raise SettlementError('加购资金尚未纳入整单结算，请先核对')


def addon_payment_period(*, end, start=None):
    scope = Q(paid_at__lt=end) | Q(buyer_transaction__created_at__lt=end)
    if start is not None:
        scope = (Q(paid_at__gte=start, paid_at__lt=end)
                 | Q(buyer_transaction__created_at__gte=start, buyer_transaction__created_at__lt=end))
    return scope


def verify_order_debit_links(order, *, table_exists, lock=False, before=None):
    """Do not describe an orphaned successful debit as an unpaid intent."""
    debits_query = _debit_evidence(order)
    receipts_query = OrderAddonPayment.objects.filter(intent__order=order) if table_exists else None
    if before is not None:
        debits_query = debits_query.filter(created_at__lt=before)
        if receipts_query is not None:
            receipts_query = receipts_query.filter(addon_payment_period(end=before))
            if receipts_query.filter(paid_at__gte=before).exists():
                raise ValidationError('加购原付款与实际扣款跨经营截止时间')
    if lock:
        if not transaction.get_connection().in_atomic_block:
            raise RuntimeError('加购付款核对必须在订单事务中进行')
        debits_query = debits_query.select_for_update()
        if receipts_query is not None:
            receipts_query = receipts_query.select_for_update()
    debits = set(debits_query.values_list('pk', flat=True))
    receipts = set(receipts_query.values_list('buyer_transaction_id', flat=True)) if receipts_query is not None else set()
    if debits != receipts:
        raise ValidationError('加购支付流水与凭证不一致，请联系门店核对')


def _unlinked_addon_debits(debits):
    return debits.filter(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS,
        order__isnull=True, amount__lt=0, reversal_of__isnull=True).exclude(
            pk__in=OrderAddonPayment.objects.values('buyer_transaction_id'))


def has_later_unlinked_precise_addon_debit(order, before):
    return _unlinked_addon_debits(_debit_evidence(order)).filter(coin_units_per_coin=COIN_HUNDREDTHS,
        created_at__gte=before, created_at__lt=timezone.now()).exists()


def unlinked_addon_debit_orders(start, end, *, coin_units_per_coin=None):
    prefix, suffix = '订单 ', ' 加购支付'
    debits = _unlinked_addon_debits(Transaction.objects.filter(created_at__gte=start, created_at__lt=end,
        remark__startswith=prefix, remark__endswith=suffix))
    if coin_units_per_coin is not None:
        debits = debits.filter(coin_units_per_coin=coin_units_per_coin)
    owners = defaultdict(set)
    for remark, account, user in debits.values_list('remark', 'wallet__account_id', 'wallet__user_id'):
        owners[remark.removeprefix(prefix).removesuffix(suffix)].add((account, user))
    orders = Order.objects.filter(order_no__in=owners, direct_payment__isnull=True).values_list(
        'pk', 'order_no', 'customer_account_id', 'customer_id')
    return {pk for pk, number, account, user in orders if any(
        (wallet_account == account if account else wallet_user == user)
        for wallet_account, wallet_user in owners[number])}


def _authorization(actor, intent):
    if (not actor or actor._state.db != transaction.get_connection().alias
            or not actor.is_active or not actor.can_login):
        raise ValidationError('账号不可用')
    if actor.account_type == ClubAccount.AccountType.BOSS and actor.pk == intent.buyer_id:
        return
    if (actor.account_type == ClubAccount.AccountType.STAFF
            and 'order:dispatch' in get_account_permissions(actor)):
        return
    raise ValidationError('无权支付该加购')


def _selection(intent):
    return {'addon_id': intent.addon_id, 'unit': intent.unit, 'quantity': intent.quantity,
            'configuration_version': intent.config_version, 'provider_account_id': intent.provider_id}


def _verify_intent(intent, order):
    """Bind the recorded amount, parties, sources and manual confirmation."""
    staff = intent.operator.account_type == ClubAccount.AccountType.STAFF
    if not staff and (intent.operator.account_type != ClubAccount.AccountType.BOSS or intent.operator_id != intent.buyer_id):
        raise ValidationError('加购申请人身份待核对')
    units = intent.confirmation_coin_units_per_coin or LEGACY_COIN_UNITS
    body = {**_selection(intent), 'request_id': intent.request_id,
            'expected_amount': convert_coin_units(intent.amount, LEGACY_COIN_UNITS, units),
            'gift_balance_amount': convert_coin_units(intent.gift, LEGACY_COIN_UNITS, units),
            'compensation_balance_amount': convert_coin_units(intent.compensation, LEGACY_COIN_UNITS, units)}
    if intent.confirmation_coin_units_per_coin is not None:
        body['coin_units_per_coin'] = units
    if staff:
        confirmation = intent.confirmation
        if (not isinstance(confirmation, dict) or not confirmation.get('recorded_at')
                or any(not isinstance(confirmation.get(key), str) or len(confirmation[key]) < 2
                       for key in ('method', 'content', 'review_note'))):
            raise ValidationError('老板确认及客服核验记录待核对')
        body.update(confirmation_method=confirmation['method'], confirmation_content=confirmation['content'],
                    review_note=confirmation['review_note'])
        from console.models import AdminAuditLog
        audit = AdminAuditLog.objects.filter(resource='order-addon-intent', object_id=str(intent.pk),
                                              operator_account_id=intent.operator_id, status_code=200).first()
        if (not audit or not isinstance(audit.request_body, dict)
                or audit.request_body.get('order_id') != order.pk
                or audit.request_body.get('request_id') != intent.request_id
                or audit.request_body.get('selection') != _selection(intent)
                or audit.request_body.get('amount') != intent.amount
                or audit.request_body.get('gift') != intent.gift
                or audit.request_body.get('compensation') != intent.compensation
                or audit.request_body.get('confirmation_coin_units_per_coin') != intent.confirmation_coin_units_per_coin
                or audit.request_body.get('confirmation') != confirmation):
            raise ValidationError('加购客服核验审计待核对')
    elif intent.confirmation or intent.condition_mode != 'NONE':
        raise ValidationError('加购购买条件待核对')
    if (intent.request_hash != _hash({'actor_id': intent.operator_id, 'staff': staff, 'body': body})
            or intent.buyer_id != order.customer_account_id or intent.segment.attribution.order_id != order.pk
            or intent.provider_id != intent.segment.provider_account_id
            or intent.amount != intent.unit_price * intent.quantity
            or intent.principal + intent.gift + intent.compensation != intent.amount):
        raise ValidationError('加购申请内容已变化，请重新核对')


def _commission_plan(intent, inviter_rate, *, wallet=None, payment=None):
    from .compensation import checkout_cash, collected
    covered = 0
    if intent.compensation:
        if payment:
            covered = collected(intent.order, intent.compensation, payment=payment)
        else:
            units = wallet.coin_units_per_coin
            selected = convert_coin_units(intent.compensation, LEGACY_COIN_UNITS, units)
            try:
                covered = convert_coin_units(checkout_cash(wallet, selected), units, LEGACY_COIN_UNITS)
            except ValueError as exc:
                raise ValidationError('赔付实扣合计超出加购账本精度') from exc
    snapshot = intent.commission_snapshot
    if not isinstance(snapshot, dict):
        raise ValidationError('陪玩抽成快照待核对')
    if snapshot.get('type') == 'PERCENT':
        rate = snapshot.get('rate')
        if type(rate) is not int or not 0 <= rate <= 100:
            raise ValidationError('陪玩抽成比例无效')
        fee = intent.amount * rate // 100
    elif snapshot.get('type') == 'FIXED':
        fixed, base = snapshot.get('fixed_rule_total'), snapshot.get('order_deal_amount')
        if type(fixed) is not int or fixed < 0 or type(base) is not int or base <= 0:
            raise ValidationError('主单固定抽成比例待核对')
        fee = min(intent.amount, intent.amount * fixed // base)
    else:
        raise ValidationError('陪玩抽成类型无效')
    share = ProviderShare(intent.amount, 'FIXED', 0, fee, intent.amount-fee)
    try:
        plan = plan_service_funding(deal_units=intent.amount, point_discount_units=0, shares=[share],
            inviter_rate=inviter_rate, principal_units=intent.principal, gift_units=intent.gift,
            compensation_units=intent.compensation, addon_collected=covered)
    except PointsFundingPlanError as exc:
        raise ValidationError(str(exc)) from exc
    return fee, plan, covered


def _plan_lots(wallet, intent, *, lock):
    query = PointFundingLot.objects.filter(account_id=intent.buyer_id, remaining__gt=0).order_by('pk')
    lots = list(query.select_for_update() if lock else query)
    units = wallet.coin_units_per_coin
    if any(lot.coin_units_per_coin > units for lot in lots):
        raise ValidationError('资金来源单位高于钱包单位，请先核对')
    if sum(convert_coin_units(lot.remaining, lot.coin_units_per_coin, units) for lot in lots) != wallet.balance:
        raise ValidationError('钱包余额与资金来源不一致，请先核对')
    if any(lot.kind not in PointFundingLot.Kind.values or
           (lot.kind == PointFundingLot.Kind.RECHARGE and lot.gift_remaining is None) for lot in lots):
        raise ValidationError('钱包资金来源待核对')
    parts = {lot.pk: _funding_lot_parts(lot, {}) for lot in lots}
    names = {'PREPAID': 'prepaid_balance', 'GIFT': 'gift_balance', 'COMPENSATION': 'compensation_balance'}
    available = [AvailablePart(lot.pk, kind, convert_coin_units(parts[lot.pk][name], lot.coin_units_per_coin, units)) for lot in lots
                 for kind, name in names.items() if parts[lot.pk][name]]
    try:
        total, gift, compensation = (convert_coin_units(value, LEGACY_COIN_UNITS, units)
                                     for value in (intent.amount, intent.gift, intent.compensation))
        plan = plan_payment(available, total, gift=gift, compensation=compensation, units=units)
    except FundingPlanError as exc:
        raise ValidationError(str(exc)) from exc
    return lots, plan


def _consume_lots(lots, plan, *, units):
    selected = defaultdict(lambda: {'total': 0, 'gift': 0})
    for part in plan:
        selected[part.lot_id]['total'] += part.amount
        if part.kind == 'GIFT':
            selected[part.lot_id]['gift'] += part.amount
    for lot in lots:
        used = selected.get(lot.pk)
        if not used:
            continue
        fields = {'remaining', *funding_lot_in_units(lot, units)}
        lot.remaining -= used['total']
        if lot.kind == PointFundingLot.Kind.RECHARGE:
            lot.gift_remaining -= used['gift']
            fields.add('gift_remaining')
        lot.save(update_fields=fields)


def _precise_source_receipt(payment, rows):
    return {'version': 1, 'payment_id': payment.pk, 'buyer_transaction_id': payment.buyer_transaction_id,
            'coin_units_per_coin': COIN_HUNDREDTHS,
            'allocations': [[row.pk, row.lot_id, row.kind, row.amount] for row in rows]}


def requires_mixed_precise_receipt(payment):
    return ((payment.coin_units_per_coin == COIN_HUNDREDTHS
             and bool(payment.intent.gift or payment.intent.compensation))
            or (isinstance(payment.benefit_terms, dict) and 'mixed_precise_sources' in payment.benefit_terms))


def requires_precise_refund_receipt(payment):
    from .precise_addon import PRECISE_PRINCIPAL_SPLIT

    return (payment.coin_units_per_coin == COIN_HUNDREDTHS
            or payment.buyer_transaction.coin_units_per_coin == COIN_HUNDREDTHS
            or requires_mixed_precise_receipt(payment)
            or (isinstance(payment.benefit_terms, dict) and PRECISE_PRINCIPAL_SPLIT in payment.benefit_terms))


def verify_original_payment(payment):
    """Reconcile the immutable debit and original funding allocations."""
    from .precise_addon_store_funding import PRINCIPAL_SOURCES

    intent, tx = payment.intent, payment.buyer_transaction
    if (tx.order_id is not None or tx.wallet.account_id != intent.buyer_id or tx.tx_type != 'PAY'
            or tx.status != 'SUCCESS' or not payment.matches_buyer_debit_amount() or tx.reversal_of_id
            or tx.reversals.exists() or tx.balance_after != tx.balance_before + tx.amount
            or tx.operator_account_id != payment.operator_id or payment.principal != intent.principal
            or not isinstance(payment.benefit_terms, dict)):
        raise ValidationError('加购支付流水待核对')
    fee, plan, covered = _commission_plan(intent, payment.inviter_rate, payment=payment)
    if (payment.collected_units != covered or payment.inviter_rate != 0 or payment.commission_fee != fee or payment.provider_income != plan.provider_income_units
            or payment.inviter_income != plan.inviter_income_units or payment.store_income != plan.store_income_units
            or payment.funding_required != plan.additional_store_funding_units
            or (payment.inviter_rate and not payment.inviter_id)):
        raise ValidationError('加购支付分账待核对')
    totals = defaultdict(int)
    from .points_receipt_usage import addon_rows
    rows = addon_rows(payment, verify_original_payment, payment.allocations.select_related('lot').order_by('pk'))
    for row in rows:
        allowed = {'PREPAID', 'GIFT'} if row.lot.kind == 'RECHARGE' else {row.lot.kind}
        if (row.lot.account_id != intent.buyer_id or row.kind not in allowed
                or (row.lot.source_key.startswith('compensation:') and row.kind != 'COMPENSATION')):
            raise ValidationError('加购资金来源待核对')
        totals[row.kind] += row.amount
    units = payment.coin_units_per_coin
    if (totals['PREPAID'], totals['GIFT'], totals['COMPENSATION']) != tuple(
            convert_coin_units(value, LEGACY_COIN_UNITS, units) for value in (intent.principal, intent.gift, intent.compensation)):
        raise ValidationError('加购支付来源合计不一致')
    source_receipt = payment.benefit_terms.get('mixed_precise_sources')
    from .precise_addon import _principal_intent, is_precise_team_payment, original_principal_split

    team = is_precise_team_payment(payment)
    if team and units != COIN_HUNDREDTHS:
        raise ValidationError('双陪加购原付款须使用百分位单位')
    if units == COIN_HUNDREDTHS and (intent.gift or intent.compensation):
        from .precise_addon import _original_provider
        from .precise_addon_store_funding import verify as verify_own_funding
        from .settlement import SettlementError

        _verify_intent(intent, intent.order)
        funding = verify_own_funding(payment)
        if (bool(payment.funding_required) != bool(funding) or tx.wallet.user_id != intent.order.customer_id
                or (team and (payment.paid_at != tx.created_at or payment.funding_required))
                or any(row.lot.coin_units_per_coin != units for row in rows)
                or source_receipt != _precise_source_receipt(payment, rows)):
            raise ValidationError('百分位混合加购的原扣款或资金批次待核对')
        if team:
            try:
                _original_provider(intent.order, intent, intent.order.precise_settlement)
            except SettlementError as exc:
                raise ValidationError(str(exc)) from exc
    elif 'mixed_precise_sources' in payment.benefit_terms:
        raise ValidationError('混合加购原付款单位或来源待核对')
    if (original_principal_split(payment) or (team and _principal_intent(intent))
            or PRINCIPAL_SOURCES in payment.benefit_terms):
        _verify_intent(intent, intent.order)
        if (not _principal_intent(intent) or units != COIN_HUNDREDTHS or tx.wallet.user_id != intent.order.customer_id
                or payment.paid_at != tx.created_at
                or any(row.lot.coin_units_per_coin != units for row in rows)
                or payment.benefit_terms.get(PRINCIPAL_SOURCES) != _precise_source_receipt(payment, rows)):
            raise ValidationError('加购原百分位支付归属、时点或批次待核对')
    return rows


def _verify_ordinary_main_deductions(payment, refunds, *, mixed, grouped, refund_as_of=None):
    from .precise_settlement_models import OrderPreciseSettlementShare

    intent = payment.intent
    shares = list(OrderPreciseSettlementShare.objects.filter(settlement__order_id=intent.order_id)
                  .select_related('assignment')[:2])
    if len(shares) != 1 or shares[0].provider_account_id != intent.provider_id:
        raise ValidationError('加购退款缺少本人原主单待结收益')
    share = shares[0]
    if not share.posted_at:
        return
    if refund_as_of is not None and share.posted_at >= refund_as_of:
        if share.income_transaction_id and share.income_transaction.created_at < refund_as_of:
            raise ValidationError('原主单收益早于成熟时点')
        return
    if share.income_transaction_id:
        if any(refund.created_at > share.posted_at or refund.buyer_transaction_id >= share.income_transaction_id
               for refund in refunds):
            raise ValidationError('加购退款时该主单收益已入账')
        return
    if not (mixed or grouped) or not share.zero_addon_refund_id:
        raise ValidationError('加购退款的主单零收益缺少原承担')
    if grouped:
        refunds = intent.order.addon_refunds.filter(Q(main_pending_deduction__gt=0)
            | Q(proposal__precise_pending_plan__main_pending_deduction__gt=0))
        if refund_as_of is not None:
            refunds = refunds.filter(Q(created_at__lt=refund_as_of) | Q(buyer_transaction__created_at__lt=refund_as_of))
        refunds = list(refunds.select_related('proposal', 'buyer_transaction', 'provider_transaction')
                       .order_by('buyer_transaction_id'))
    exhaustion = []
    main_total = 0
    for refund in refunds:
        plan = refund.proposal.precise_pending_plan
        if plan is not None and not isinstance(plan, dict):
            raise ValidationError('加购退款的主单零收益待核对')
        plan = plan or {}
        amount = plan.get('main_pending_deduction', convert_coin_units(
            refund.main_pending_deduction, LEGACY_COIN_UNITS, COIN_HUNDREDTHS))
        before = plan.get('main_income_before', 0)
        if type(amount) is not int or type(before) is not int or min(amount, before) < 0:
            raise ValidationError('加购退款的主单零收益金额待核对')
        if amount == before > 0:
            exhaustion.append(refund.pk)
        main_total += amount
    if (exhaustion != [share.zero_addon_refund_id] or main_total != share.current_income
            or share.assignment.settled_at != share.posted_at
            or any(refund.created_at >= share.posted_at or refund.buyer_transaction.created_at >= share.posted_at
                   or (refund.provider_transaction_id and refund.provider_transaction.created_at >= share.posted_at)
                   for refund in refunds)
            or intent.order.transactions.filter(tx_type=Transaction.TxType.INCOME,
                status=Transaction.Status.SUCCESS, remark=f'订单收入：{intent.order.order_no}').exists()):
        raise ValidationError('加购退款的主单零收益与原承担不符')
    from wallet.settlement_clocks import SettlementClockError, require_clock, verify

    try:
        verify(intent.order, 'PRECISE_SHARE', share.pk, 'PERSON', share.posted_at, require_clock())
    except SettlementClockError as exc:
        raise ValidationError('加购退款的主单零收益时钟待核对') from exc


def verify_receipt(payment, *, through_refund=None, mixed_refund_cutoff=None, refund_as_of=None):
    verified_receipt_rows(payment, through_refund=through_refund, mixed_refund_cutoff=mixed_refund_cutoff,
                          refund_as_of=refund_as_of)
    return payment


def verified_receipt_rows(payment, *, through_refund=None, mixed_refund_cutoff=None, refund_as_of=None):
    """返回本次核验使用的原付款分配和实退，避免上层再次取数。"""
    from .verification_cache import verification_scope
    key = (verified_receipt_rows, payment.pk, payment._state.db,
           through_refund.pk if through_refund is not None else None,
           mixed_refund_cutoff, refund_as_of)
    with verification_scope() as run:
        if run is not None and run.active() and payment._state.db == run.alias and key in run.cache:
            cached_rows, cached_refunds = run.cache[key]
            return list(cached_rows), list(cached_refunds)
        rows, refunds = _verified_receipt_rows(
            payment, through_refund=through_refund,
            mixed_refund_cutoff=mixed_refund_cutoff, refund_as_of=refund_as_of)
        if run is not None and run.active() and payment._state.db == run.alias:
            run.cache[key] = (tuple(rows), tuple(refunds))
        return rows, refunds


def _verified_receipt_rows(payment, *, through_refund=None, mixed_refund_cutoff=None, refund_as_of=None):
    """返回本次核验使用的原付款分配和实退，避免上层再次取数。"""
    from django.db.models import Prefetch
    from .points_receipt_usage import addon_rows
    from .models import (OrderAddonRefundParticipant, OrderAddonRefundMainSegmentDeduction,
                         OrderAddonRefundEarningDeduction, OrderParticipationSegment)
    from wallet.models import RefundDepositDeficit
    from .precise_addon import (is_precise_team_payment, mixed_refund_movements, uses_cash_deposit, uses_raw_deductions,
                                verify_mixed_refund_links)
    from .precise_addon_store_funding import funded_refund_payment, principal_group_payment

    rows = verify_original_payment(payment)
    intent, tx, units = payment.intent, payment.buyer_transaction, payment.coin_units_per_coin
    mixed = requires_mixed_precise_receipt(payment)
    team = is_precise_team_payment(payment)
    grouped = funded_refund_payment(payment) or (not team and refund_as_of is not None and principal_group_payment(payment))
    if refund_as_of is not None:
        if not (grouped or team) or through_refund is not None:
            raise ValidationError('经营期间的混合加购原付款待核对')
        mixed_refund_cutoff = refund_as_of - timedelta(microseconds=1)
    if mixed or grouped or team:
        verify_mixed_refund_links(payment, cutoff=mixed_refund_cutoff, team=team)
    refunds = payment.refund_records.select_related(
        'buyer_transaction', 'provider_transaction__wallet', 'proposal__case').order_by('buyer_transaction_id')
    later_refunds = False
    if refund_as_of is not None:
        in_scope = mixed_refund_movements(end=refund_as_of)
        later_refunds = refunds.exclude(in_scope).exists()
        refunds = refunds.filter(in_scope)
        if refunds.filter(Q(created_at__gte=refund_as_of) | Q(buyer_transaction__created_at__gte=refund_as_of)
                          | Q(provider_transaction__created_at__gte=refund_as_of)).exists():
            raise ValidationError('混合加购实退和原凭证跨经营截止时间')
    if through_refund is not None:
        from .points_service_payment import uses_native_payment

        if (not uses_native_payment(intent.order) or units != COIN_HUNDREDTHS
                or through_refund.payment_id != payment.pk or through_refund.order_id != intent.order_id):
            raise ValidationError('积分加购原退款回执归属待核对')
        later_refunds = refunds.filter(buyer_transaction_id__gt=through_refund.buyer_transaction_id).exists()
        refunds = refunds.filter(buyer_transaction_id__lte=through_refund.buyer_transaction_id)
    deficits = RefundDepositDeficit.objects.all()
    if team and refund_as_of is not None:
        deficits = deficits.filter(source_store_transaction__created_at__lt=refund_as_of)
    refunds = refunds.prefetch_related(
        Prefetch('proposal__participants', queryset=OrderAddonRefundParticipant.objects
                 .select_related('provider_transaction__wallet'), to_attr='receipt_people'),
        Prefetch('proposal__receipt_people__main_segment_deductions',
                 queryset=OrderAddonRefundMainSegmentDeduction.objects.select_related('segment__attribution'),
                 to_attr='receipt_main_parts'),
        Prefetch('earning_deductions', queryset=OrderAddonRefundEarningDeduction.objects
                 .select_related('payment__intent', 'segment', 'participant'), to_attr='receipt_deductions'),
        Prefetch('deposit_deficits', queryset=deficits, to_attr='receipt_deficits'),
        Prefetch('proposal__decisions', to_attr='receipt_decisions'))
    # 仅复用未裁剪的原始记录，截止时点、指定退款及计费校验各自执行。
    if through_refund is None and refund_as_of is None and mixed_refund_cutoff is None:
        refunds = addon_rows(payment, verified_receipt_rows, refunds)
    else:
        refunds = list(refunds)
    if through_refund is not None and (not refunds or refunds[-1].pk != through_refund.pk):
        raise ValidationError('加购缺少指定退款流水')
    matched = payment.funding_amount(sum(row.amount for row in refunds))
    recorded = sum(row.refunded_amount for row in rows)
    if recorded < matched or (not later_refunds and recorded != matched):
        raise ValidationError('加购退款与原资金来源不一致')
    precise_supplements = {}
    if units == COIN_HUNDREDTHS and refunds:
        from .addon_refund import _source_plan
        from .points_native_addon_refund import legacy_supplement, verify_cash_deposit_supplement
        from .points_service_payment import uses_native_payment
        from .precise_addon import pending_refund_deductions, verify_pending_plan, verify_refund_episode
        refunded_actual = defaultdict(int)
        refunded_before = 0
        main_usage = []
        for index, refund in enumerate(refunds):
            deductions = pending_refund_deductions(payment, refund.amount, refunded_before=refunded_before,
                                                   before=refund.proposal.created_at)
            precise = verify_pending_plan(refund.proposal, refunded_before=refunded_before)
            wallet_due = (precise or {}).get('wallet_deduction', 0)
            deposit_due = 0
            if uses_cash_deposit(precise):
                person = refund.proposal.participants.filter(account_id=intent.provider_id).first()
                if not person:
                    raise ValidationError('积分加购退款缺少原陪玩承担')
                wallet_due, _, _, gap = verify_cash_deposit_supplement(
                    refund, person, precise['wallet_or_deposit_deduction'])
                deposit_due = gap.amount if gap else 0
                if (gap and refund_as_of is not None
                        and max(gap.created_at, gap.source_store_transaction.created_at) >= refund_as_of):
                    raise ValidationError('混合加购实缴押金扣款跨经营截止时间')
            if wallet_due or deposit_due:
                precise_supplements[refund.pk] = (wallet_due, deposit_due)
            expected_supplement = (legacy_supplement(refund.amount, deductions, wallet_due, deposit_due)
                                   if deductions and (wallet_due or deposit_due) else (0, 0))
            if uses_native_payment(intent.order) and not wallet_due and refund.provider_transaction_id:
                raise ValidationError('积分加购退款多出陪玩扣款凭证')
            if (not deductions or refund.buyer_coin_units_per_coin != units
                    or (refund.wallet_deduction, refund.deposit_deduction) != expected_supplement or refund.rounding_surplus
                    or (refund.addon_pending_deduction, refund.main_pending_deduction) != deductions):
                raise ValidationError('百分位加购退款金额或原待结承担待核对')
            main_pending = precise['main_pending_deduction'] if precise else refund.main_pending_deduction
            if mixed or grouped:
                parts = list(refund.proposal.participants.filter(main_segment_deductions__isnull=False).values_list(
                    'account_id', 'main_segment_deductions__segment_id', 'main_segment_deductions__amount'))
                projected_main = refund.main_pending_deduction
                if (parts != ([(intent.provider_id, intent.segment_id, projected_main)] if projected_main else [])
                        or bool(refund.provider_transaction_id) != bool(wallet_due) or refund.rounding_transaction_id):
                    raise ValidationError('混合加购退款的主单待结承担待核对')
            if main_pending:
                main_usage.append(refund)
            next_opened_at = None
            if index + 1 < len(refunds):
                following = refunds[index + 1].proposal
                next_opened_at = following.case_opened_at
                if (following.case_id != refund.proposal.case_id or not next_opened_at or next_opened_at <= refund.created_at
                        or following.case_request_id == refund.proposal.case_request_id):
                    raise ValidationError('百分位加购退款的售后轮次待核对')
            verify_refund_episode(payment, refund, next_opened_at=next_opened_at, refund_as_of=refund_as_of)
            original = _source_plan(payment, refund.amount, original_allocations=rows, returned=refunded_actual)
            if refund.proposal.source_plan != original:
                raise ValidationError('百分位加购退款的原本金批次待核对')
            for entry in original:
                refunded_actual[entry['allocation_id']] += entry['amount_raw']
            refunded_before += refund.amount
        if any(not refunded_actual[row.pk] <= row.refunded_amount <= row.amount
               or (not later_refunds and row.refunded_amount != refunded_actual[row.pk]) for row in rows):
            raise ValidationError('百分位加购退款的原本金批次待核对')
        if main_usage and uses_native_payment(intent.order):
            from .points_native_addon import verify_main_deduction_history

            verify_main_deduction_history(intent.order, intent, main_usage)
        elif main_usage:
            _verify_ordinary_main_deductions(payment, main_usage, mixed=mixed, grouped=grouped, refund_as_of=refund_as_of)
    segment_ids = set()
    for refund in refunds:
        for person in refund.proposal.receipt_people:
            if not isinstance(person.share_plan, list):
                raise ValidationError('加购退款履约段分摊凭证异常')
            for entry in person.share_plan:
                if not isinstance(entry, dict) or any(type(entry.get(key)) is not int for key in (
                        'segment_id', 'basis', 'refund_basis', 'burden', 'burden_capacity')):
                    raise ValidationError('加购退款履约段分摊凭证异常')
                segment_ids.add(entry['segment_id'])
    segments = dict(addon_rows(payment, (OrderParticipationSegment, frozenset(segment_ids)),
        OrderParticipationSegment.objects.filter(attribution__order_id=intent.order_id, pk__in=segment_ids)
        .values_list('pk', 'provider_account_id')))
    for refund in refunds:
        customer_tx = refund.buyer_transaction
        if (refund.order_id != intent.order_id or refund.proposal.payment_id != payment.pk
                or refund.proposal.status != 'ACCEPTED'
                or customer_tx.wallet_id != tx.wallet_id or customer_tx.tx_type != 'REFUND'
                or customer_tx.order_id is not None or customer_tx.status != 'SUCCESS' or not refund.matches_buyer_credit_amount()
                or customer_tx.balance_after != customer_tx.balance_before + customer_tx.amount):
            raise ValidationError('加购退款流水待核对')
        people = refund.proposal.receipt_people
        deductions = refund.receipt_deductions
        by_account = defaultdict(int)
        for deficit in refund.receipt_deficits:
            by_account[deficit.account_id] += deficit.amount
        precise = refund.proposal.precise_pending_plan or {}
        cross = units == COIN_HUNDREDTHS and uses_raw_deductions(precise)
        mixed_cross = cross and precise['version'] == 6
        deduction_units = COIN_HUNDREDTHS if cross else LEGACY_COIN_UNITS
        if any(row.coin_units_per_coin != deduction_units for row in deductions):
            raise ValidationError('加购退款逐笔扣减单位待核对')
        if units == COIN_HUNDREDTHS:
            original_deduction = ([(payment.pk, intent.segment_id, refund.addon_pending_deduction)]
                                  if refund.addon_pending_deduction else [])
            if cross:
                original_deduction = [tuple(line) for line in precise['addon_deductions']]
            if ([person.account_id for person in people] != [intent.provider_id]
                    or sorted((row.payment_id, row.segment_id, row.amount) for row in deductions) != sorted(original_deduction)):
                raise ValidationError('百分位加购退款须核对原履约人与原履约段')
        wallet_due, deposit_due = precise_supplements.get(refund.pk, (0, refund.deposit_deduction))
        expected_addon_total = (precise['addon_pending_deduction'] if mixed_cross else
                                convert_coin_units(refund.addon_pending_deduction, LEGACY_COIN_UNITS, deduction_units))
        expected_decisions = {(intent.buyer_id, 'BOSS', True)} | {(row.account_id, 'PROVIDER', True) for row in people}
        decisions = {(item.account_id, item.role, item.accepted) for item in refund.proposal.receipt_decisions}
        if (not people or sum(row.burden for row in people) != refund.amount + refund.rounding_surplus
                or decisions != expected_decisions
                or sum(entry['refund_basis'] for person in people for entry in person.share_plan) != refund.amount
                or sum(row.addon_pending_deduction for row in people) != refund.addon_pending_deduction
                or sum(row.main_pending_deduction for row in people) != refund.main_pending_deduction
                or sum(row.wallet_deduction for row in people) != refund.wallet_deduction
                or sum(row.deposit_deduction for row in people) != refund.deposit_deduction
                or sum(row.amount for row in deductions) != expected_addon_total
                or any(row.payment.intent.order_id != intent.order_id or row.participant.proposal_id != refund.proposal_id
                       or row.segment.provider_account_id != row.participant.account_id for row in deductions)
                or sum(by_account.values()) != deposit_due):
            raise ValidationError('加购退款收益或押金承担待核对')
        for person in people:
            provider_tx = person.provider_transaction
            if wallet_due:
                from .points_native_addon_refund import verify_wallet_debit

                verify_wallet_debit(refund, person, wallet_due)
            main_parts = person.receipt_main_parts
            if (sum(part.amount for part in main_parts) != person.main_pending_deduction
                    or any(part.segment.attribution.order_id != intent.order_id
                           or part.segment.provider_account_id != person.account_id for part in main_parts)
                    or (units == COIN_HUNDREDTHS and any(part.segment_id != intent.segment_id for part in main_parts))):
                raise ValidationError('加购退款主单履约段扣减凭证异常')
            if (sum(entry['basis'] for entry in person.share_plan) != person.basis
                    or len({entry['segment_id'] for entry in person.share_plan}) != len(person.share_plan)
                    or any(segments.get(entry['segment_id']) != person.account_id for entry in person.share_plan)
                    or sum(entry['burden'] for entry in person.share_plan) + person.excess_burden != person.burden
                    or any(not (0 <= entry['refund_basis'] <= entry['basis'] and
                                0 <= entry['burden'] <= entry['burden_capacity'] <= entry['basis'])
                           for entry in person.share_plan)
                    or (person.excess_burden and sum(entry['burden'] for entry in person.share_plan) !=
                        sum(entry['burden_capacity'] for entry in person.share_plan))
                    or person.burden != person.addon_pending_deduction + person.main_pending_deduction +
                    person.wallet_deduction + person.deposit_deduction
                    or sum(row.amount for row in deductions if row.participant_id == person.pk) != (
                        expected_addon_total if mixed_cross else
                        convert_coin_units(person.addon_pending_deduction, LEGACY_COIN_UNITS, deduction_units))
                    or by_account[person.account_id]
                    != (deposit_due if refund.pk in precise_supplements else person.deposit_deduction)
                    or (not wallet_due and not person.wallet_deduction and provider_tx)
                    or (not wallet_due and person.wallet_deduction and (not provider_tx or provider_tx.tx_type != 'REFUND'
                        or provider_tx.status != 'SUCCESS' or provider_tx.amount != -person.wallet_deduction
                        or provider_tx.wallet.account_id != person.account_id or provider_tx.order_id is not None
                        or provider_tx.balance_after != provider_tx.balance_before + provider_tx.amount))):
                raise ValidationError('加购退款个人承担流水待核对')
    return rows, refunds


def _validate_unpaid(order, intent, wallet, *, lock, allow_precise=False):
    """Shared current-state check; the caller controls locking and mutation."""
    if (order.settled_at or not order.customer_account_id
            or order.customer_account.business_cycle != order.business_cycle):
        raise ValidationError('订单状态已变化，请重新核对')
    try:
        config, option, segment, amount = validate_selection(order, _selection(intent), lock=lock)
        from .points_business_access import permits as points_permits
        round_review = bool(lock and order.refund_records.count() >= 4
            and points_permits(order, phase='payment', kind='transfer_addon'))
        if round_review:
            from .points_round_funding import verify_active_segment_locked
            verify_active_segment_locked(order, segment)
        snapshot = _commission(segment, lock=lock, allow_refund_review=round_review)
    except AddonSelectionError as exc:
        raise ValidationError(str(exc)) from exc
    if (amount != intent.amount or option.price != intent.unit_price or segment.pk != intent.segment_id
            or config.addon.name != intent.addon_name or config.conditions != intent.condition_snapshot
            or config.condition_mode != intent.condition_mode or snapshot != intent.commission_snapshot):
        raise ValidationError('加购价格、人员或条件已变化，请重新核验并确认')
    from .aftersale_scope import applies_to
    if any(applies_to(case, intent.provider_id) for case in order.aftersales.filter(status='OPEN')):
        raise ValidationError('该陪玩的售后尚未处理，请先核对')
    units = intent.confirmation_coin_units_per_coin or LEGACY_COIN_UNITS
    if wallet and (wallet.coin_units_per_coin != units or (units != LEGACY_COIN_UNITS and not allow_precise)):
        raise ValidationError('加购付款的原报价与钱包单位待核对')
    if not wallet or not wallet.is_active or wallet.balance < convert_coin_units(intent.amount, LEGACY_COIN_UNITS, units):
        raise ValidationError('钱包不可用或余额不足')
    lots, allocations = _plan_lots(wallet, intent, lock=lock)
    fee, plan, covered = _commission_plan(intent, 0, wallet=wallet)
    return fee, plan, covered, lots, allocations



def _check_benefit_config(order, *, lock):
    from engagement.models import ClubOperationConfig, VipTier
    from users.models import BossType
    configs = ClubOperationConfig.objects
    if lock:
        configs = configs.select_for_update()
    operation = configs.filter(pk=1).first()
    if not operation:
        raise ValidationError('会员配置尚未初始化')
    account = order.customer_account
    boss_type = BossType.objects.filter(pk=account.boss_type_id, is_active=True).first() if account.boss_type_id else None
    tiers = VipTier.objects
    if lock:
        tiers = tiers.select_for_update()
    tier = tiers.filter(boss_type_id=boss_type.pk, active=True).first() if boss_type else None
    rate = tier.points_rate if tier else operation.base_points_rate
    if type(rate) is not int or not 0 <= rate <= 1000:
        raise ValidationError('门店会员积分倍率无效')


def _preview_funded_order(intent_id, *, actor):
    """Recheck existing funding without posting a debit or a funding release."""
    from django.db import DatabaseError
    from django.db.models import Q
    from wallet.models import Wallet
    from .financial_lock import lock_existing_order_money
    from .settlement import SettlementError
    from .ordinary_addon_production import eligible as ordinary_addon_eligible
    from .models import (OrderPointsFundingRelease, OrderPointsTransferFundingRelease,
                         ReservationPointsCancelFundingRelease)
    from .points_funding_evidence import _verified_allocations_for_locked_order
    from .addon_funding_release import addon_release_totals
    from .points_funding_allocation import PointsFundingAllocationError, plan_release
    from .service_funding_plan import plan_verified_ordinary_order
    # The payroll barrier must precede the order lock; _data may already be
    # inside an intent-creation transaction holding that lock. Remain cautious.
    if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
        return False
    try:
        with transaction.atomic():
            initial = OrderAddonIntent.objects.filter(pk=intent_id).values('order_id').first()
            if not initial:
                return False
            order_id = Order.objects.select_for_update().values_list('pk', flat=True).get(pk=initial['order_id'])
            # Never create a mutex from a read. Missing lock means unknown.
            lock_existing_order_money()
            order = Order.objects.select_for_update().select_related('customer_account', 'service').get(pk=order_id)
            if not ordinary_addon_eligible(order, allow_unpaid=True, payment_intent_id=intent_id):
                return False
            actor = ClubAccount.objects.select_for_update().filter(pk=getattr(actor, 'pk', None)).first()
            intent = OrderAddonIntent.objects.select_for_update().select_related('segment__attribution', 'operator').get(pk=intent_id, order=order)
            if OrderAddonPayment.objects.select_for_update().filter(intent=intent).exists():
                return False
            _authorization(actor, intent)
            _verify_intent(intent, order)
            verify_order_debit_links(order, table_exists=True, lock=True)
            wallets = list(Wallet.objects.select_for_update().filter(
                Q(account_id=intent.buyer_id) | Q(user_id=order.customer_id))[:2])
            if (len(wallets) != 1 or wallets[0].account_id != intent.buyer_id
                    or wallets[0].user_id != order.customer_id):
                return False
            _validate_unpaid(order, intent, wallets[0], lock=True)
            _check_benefit_config(order, lock=True)
            # This is the same original-order and platform/tenant receipt
            # evidence used by the payment's funding-release path. Both run
            # under order -> money -> receipt locks; no release is posted here.
            main = plan_verified_ordinary_order(order.pk)
            from .addon_funding import include_paid_addons
            # Existing purchases contribute their own verified funding needs.
            # Comparing against the main order alone rejects a valid later
            # payment whenever an earlier add-on needed store funding.
            combined = include_paid_addons(order, main)
            allocations = _verified_allocations_for_locked_order(order)
            if (OrderPointsFundingRelease.objects.filter(allocation__in=allocations).exists()
                    or ReservationPointsCancelFundingRelease.objects.filter(allocation__in=allocations).exists()
                    or OrderPointsTransferFundingRelease.objects.filter(allocation__in=allocations).exists()):
                return False
            released = addon_release_totals(allocations)
            snapshot = [[row.pk, row.amount, released[row.pk]] for row in allocations]
            used = sum(amount - returned for _, amount, returned in snapshot)
            if used > combined.additional_store_funding_units:
                return False
            plan_release(allocations=snapshot, amount=0)
            return True
    except (ValidationError, AddonSelectionError, PointsFundingPlanError, PointsFundingAllocationError,
            SettlementError, DatabaseError, Order.DoesNotExist, OrderAddonIntent.DoesNotExist):
        return False

def payment_available(intent, *, actor):
    """Read-only, conservative snapshot, not a promise that payment will succeed."""
    from .ordinary_addon_production import eligible as ordinary_addon_eligible
    from .models import OrderPointsFundingAllocation
    from django.db.models import Q
    from wallet.models import Wallet
    order = Order.objects.select_related('customer_account', 'service').filter(pk=intent.order_id).first()
    if not order:
        return False
    if intent.confirmation_coin_units_per_coin == COIN_HUNDREDTHS:
        from .points_service_payment import uses_native_payment
        from .precise_addon import verify_purchase
        from wallet.services import WalletAddressingError
        try:
            if not OrderFinancialLock.objects.filter(pk=1).exists():
                return False
            _authorization(actor, intent)
            _verify_intent(intent, order)
            verify_order_debit_links(order, table_exists=True)
            if uses_native_payment(order):
                from .points_business_access import service_order
                from .points_native_addon import verify_purchase as verify_points_purchase

                with transaction.atomic(), service_order(order.pk, phase='payment', addon=True) as locked:
                    wallet = get_wallet(account_id=intent.buyer_id, user_id=locked.customer_id,
                                        create=False, bind_missing=False)
                    verify_points_purchase(locked, intent, wallet)
                    _validate_unpaid(locked, intent, wallet, lock=False, allow_precise=True)
                return True
            wallet = get_wallet(account_id=intent.buyer_id, user_id=order.customer_id, create=False, bind_missing=False)
            verify_purchase(order, intent, wallet, lock=False)
            _validate_unpaid(order, intent, wallet, lock=False, allow_precise=True)
            return True
        except (ValidationError, WalletAddressingError):
            return False
    from .points_service_payment import needs_integrated_processing
    from .ordinary_transfer_capability import enabled as transferred_enabled
    from .models import OrderTransferNegotiationEvidence, OrderOriginalShareTransfer
    from .settlement import SettlementError
    if transferred_enabled() and (OrderTransferNegotiationEvidence.objects.filter(order=order).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        try:
            with transaction.atomic():
                locked_order = Order.objects.select_for_update().get(pk=order.pk)
                from .financial_lock import lock_existing_order_money
                lock_existing_order_money()
                from .ordinary_transfer_capability import permits as transferred_permits
                if not transferred_permits(locked_order):
                    return False
                locked_intent = OrderAddonIntent.objects.select_for_update().select_related(
                    'segment__attribution', 'operator').get(pk=intent.pk, order=locked_order)
                if OrderAddonPayment.objects.filter(intent=locked_intent).exists():
                    return False
                _authorization(actor, locked_intent)
                _verify_intent(locked_intent, locked_order)
                verify_order_debit_links(locked_order, table_exists=True, lock=True)
                wallets = list(Wallet.objects.select_for_update().filter(
                    Q(account_id=locked_intent.buyer_id) | Q(user_id=locked_order.customer_id))[:2])
                if (len(wallets) != 1 or wallets[0].account_id != locked_intent.buyer_id
                        or wallets[0].user_id != locked_order.customer_id):
                    return False
                _check_benefit_config(locked_order, lock=True)
                _validate_unpaid(locked_order, locked_intent, wallets[0], lock=True)
                return True
        except (ValidationError, AddonSelectionError, PointsFundingPlanError, SettlementError,
                DatabaseError, Order.DoesNotExist, OrderAddonIntent.DoesNotExist):
            return False
    if (getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True
            and needs_integrated_processing(order)):
        # Preview cannot create a missing mutex or lock the payroll barrier
        # after an outer caller has already taken order locks.
        if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
            return False
        from .financial_lock import lock_existing_order_money
        from .points_business_access import service_order
        from .settlement import SettlementError
        try:
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order.pk)
                lock_existing_order_money()
                from .models import OrderOriginalShareTransfer
                transferred_followup = (order.refund_records.count() >= 1
                    and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists())
                if transferred_followup:
                    if order.refund_records.count() >= 3:
                        from .points_transfer_refund_access import post_third_addon_payment
                        scope = post_third_addon_payment(order.pk, intent.pk)
                    else:
                        from .points_transfer_refund_access import post_followup_addon_payment
                        scope = post_followup_addon_payment(order.pk, intent.pk)
                else:
                    scope = service_order(order.pk, phase='payment', addon=True)
                with scope:
                    if OrderPointsFundingAllocation.objects.filter(
                            Q(redemption__order=order) | Q(service_order=order)).exists():
                        if not transferred_followup:
                            from .points_funding_evidence import verify_order_funding
                            verify_order_funding(order.pk)
                    locked_intent = OrderAddonIntent.objects.select_for_update().select_related(
                        'segment__attribution', 'operator').get(pk=intent.pk, order=order)
                    if OrderAddonPayment.objects.filter(intent=locked_intent).exists():
                        return False
                    _authorization(actor, locked_intent)
                    _verify_intent(locked_intent, order)
                    verify_order_debit_links(order, table_exists=True, lock=True)
                    wallets = list(Wallet.objects.select_for_update().filter(
                        Q(account_id=locked_intent.buyer_id) | Q(user_id=order.customer_id))[:2])
                    if (len(wallets) != 1 or wallets[0].account_id != locked_intent.buyer_id
                            or wallets[0].user_id != order.customer_id):
                        return False
                    _check_benefit_config(order, lock=True)
                    _validate_unpaid(order, locked_intent, wallets[0], lock=True)
                    return True
        except (ValidationError, AddonSelectionError, PointsFundingPlanError, SettlementError,
                DatabaseError, Order.DoesNotExist, OrderAddonIntent.DoesNotExist):
            return False
    try:
        if not (getattr(settings, 'ADDON_PAYMENT_INTERNAL_TESTING', False)
                or ordinary_addon_eligible(order, allow_unpaid=True, payment_intent_id=intent.pk)):
            return False
        # This ordinary preview intentionally performs no order/money locking.
        # A missing mutex is still unknown accounting state: fail closed with
        # a read-only check instead of letting the payment writer recreate it.
        if not OrderFinancialLock.objects.filter(pk=1).exists():
            return False
        _authorization(actor, intent)
        _verify_intent(intent, order)
        verify_order_debit_links(order, table_exists=True)
        has_funding = OrderPointsFundingAllocation.objects.filter(
            Q(redemption__order=order) | Q(service_order=order)).exists()
        if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
            from console.payroll_models import PayrollEventBarrier
            from stores.context import current_database, current_store
            connection = transaction.get_connection()
            store = current_store()
            if (store is None or store.database_alias != current_database() or connection.alias != current_database()
                    or (getattr(settings, 'ISOLATED_CONTROL_PLANE', False) and connection.alias == 'default')
                    or connection.vendor != 'mysql'
                    or PayrollEventBarrier._meta.db_table not in db_schema.table_names(connection)
                    or not PayrollEventBarrier.objects.filter(pk=1).exists()):
                return False
        # get_wallet() may backfill identity. Preview never writes, and fails
        # closed for incomplete or conflicting identity records.
        wallets = list(Wallet.objects.filter(Q(account_id=intent.buyer_id) | Q(user_id=order.customer_id))[:2])
        if (len(wallets) != 1 or wallets[0].account_id != intent.buyer_id
                or wallets[0].user_id != order.customer_id):
            return False
        _check_benefit_config(order, lock=False)
        _validate_unpaid(order, intent, wallets[0], lock=False)
        if has_funding:
            # The payment transaction rechecks and rebalances the real
            # post-refund funding version under its order and receipt locks.
            from .negotiation_zero import marked_execution_id
            if ((order.refund_records.count() == 1 or marked_execution_id(order))
                    and ordinary_addon_eligible(order, allow_unpaid=True, payment_intent_id=intent.pk)):
                return True
            return _preview_funded_order(intent.pk, actor=actor)
        return True
    except (ValidationError, AddonSelectionError, PointsFundingPlanError):
        return False

def _verify_legacy_points_payment(payment):
    from engagement.funding_wallet import validate_order_funding_sources
    from .models import OrderPointsRedemption
    from .points_service_payment import MARKER, uses_native_payment, verify_original_payment as verify_points_payment

    intent = payment.intent
    order, debit = intent.order, payment.buyer_transaction
    if (uses_native_payment(order) or payment.coin_units_per_coin != LEGACY_COIN_UNITS
            or debit.coin_units_per_coin != LEGACY_COIN_UNITS
            or payment.paid_at != debit.created_at):
        raise ValidationError('积分加购原付款单位或扣款时间待核对')
    original = OrderPointsRedemption.objects.select_related('payment__wallet', 'ledger').filter(order=order).first()
    if (not original or not isinstance(order.funding_terms, dict)
            or order.funding_terms.get(MARKER) != {'receipt_id': original.pk}
            or original.payment.wallet_id != debit.wallet_id or original.payment.created_at >= debit.created_at):
        raise ValidationError('积分加购所属主单付款凭证待核对')
    verify_points_payment(order, original)
    sources = list(order.funding_allocations.select_related('lot'))
    validate_order_funding_sources(order, sources)
    if not sources or sum(row.amount for row in sources) != original.paid_units:
        raise ValidationError('积分加购所属主单原资金来源待核对')
    if payment.operator.account_type == ClubAccount.AccountType.STAFF:
        from console.models import AdminAuditLog

        audits = list(AdminAuditLog.objects.filter(resource='order-addon-payment', object_id=str(payment.pk),
            method='POST', path='/api/admin/orders/addons/pay/', status_code=200)[:2])
        expected = {'order_id': order.pk, 'intent_id': intent.pk, 'buyer_id': intent.buyer_id, 'amount': -debit.amount}
        if len(audits) != 1 or audits[0].operator_account_id != payment.operator_id or audits[0].request_body != expected:
            raise ValidationError('原积分加购代扣审计凭证待核对')
    elif (payment.operator.account_type, payment.operator_id) != (ClubAccount.AccountType.BOSS, intent.buyer_id):
        raise ValidationError('原积分加购付款人待核对')


def _recover_payment(intent_id, actor):
    from .points_service_payment import needs_integrated_processing, uses_native_payment

    try:
        with read_wallet_book():
            payment = OrderAddonPayment.objects.select_related('intent__order', 'intent__operator', 'operator',
                'intent__segment__attribution', 'buyer_transaction__wallet').filter(intent_id=intent_id).first()
            if payment is None:
                return None
            if not actor or actor._state.db != transaction.get_connection().alias:
                raise ValidationError('账号不属于当前门店')
            current = ClubAccount.objects.filter(pk=actor.pk, account_type=actor.account_type,
                                                 business_cycle=actor.business_cycle).first()
            intent = payment.intent
            _authorization(current, intent)
            order = intent.order
            if current.account_type == ClubAccount.AccountType.BOSS and order.business_cycle != current.business_cycle:
                raise ValidationError('订单属于此前入店周期')
            if (needs_integrated_processing(order)
                    and (payment.coin_units_per_coin != COIN_HUNDREDTHS or not uses_native_payment(order))):
                if not settings.SERVICE_POINTS_MYSQL_ENABLED:
                    return None
                _verify_legacy_points_payment(payment)
            _verify_intent(intent, order)
            wallet = payment.buyer_transaction.wallet
            if (wallet.account_id, wallet.user_id) != resolve_identity(
                    account_id=order.customer_account_id, user_id=order.customer_id):
                raise ValidationError('加购原付款钱包归属待核对')
            verify_order_debit_links(order, table_exists=True)
            verified = verify_receipt(payment)
            verified._wallet_book_payment_replay = True
            return verified
    except (DatabaseError, ValueError) as exc:
        raise WalletBookGateUnavailable() from exc


def pay(intent_id, *, actor):
    if not settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        return _post_payment(intent_id, actor=actor)
    if payment := _recover_payment(intent_id, actor):
        return payment
    try:
        return _post_payment(intent_id, actor=actor)
    except WalletBookWritePaused:
        if payment := _recover_payment(intent_id, actor):
            return payment
        raise


def _post_payment(intent_id, *, actor):
    from .points_service_payment import needs_integrated_processing
    initial = OrderAddonIntent.objects.filter(pk=intent_id).select_related('order', 'provider').first()
    lifecycle = None
    if initial and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
        from club_accounts.provider_lifecycle import ensure_provider_lifecycle, ProviderLifecycleError
        lifecycle = initial.provider
        try:
            ensure_provider_lifecycle(lifecycle)
        except ProviderLifecycleError as exc:
            raise ValidationError('陪玩账号状态暂不可核验，请稍后重试') from exc
    with transaction.atomic():
        admit_wallet_write()
        if lifecycle:
            from club_accounts.provider_lifecycle import lock_provider_operation
            try:
                lock_provider_operation(lifecycle)
            except ProviderLifecycleError as exc:
                raise ValidationError('陪玩账号状态暂不可核验，请稍后重试') from exc
        if (initial and getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True
                and needs_integrated_processing(initial.order)):
            lock_payroll_if_enabled()
            from .points_business_access import service_order
            from .models import OrderOriginalShareTransfer
            transferred_followup = (initial.order.refund_records.count() >= 1
                and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=initial.order).exists())
            if transferred_followup:
                if initial.order.refund_records.count() >= 3:
                    from .points_transfer_refund_access import post_third_addon_payment
                    scope = post_third_addon_payment(initial.order_id, initial.pk)
                else:
                    from .points_transfer_refund_access import post_followup_addon_payment
                    scope = post_followup_addon_payment(initial.order_id, initial.pk)
            else:
                scope = service_order(initial.order_id, phase='payment', addon=True)
            with scope:
                return _pay(intent_id, actor=actor, lifecycle=lifecycle)
        return _pay(intent_id, actor=actor, lifecycle=lifecycle)


def _pay(intent_id, *, actor, lifecycle=None):
    """Debit a verified, eligible add-on intent once under the order locks."""
    initial = OrderAddonIntent.objects.filter(pk=intent_id).values('order_id').first()
    if not initial:
        raise ValidationError('加购申请不存在')
    with transaction.atomic():
        lock_payroll_if_enabled()
        order_id = Order.objects.select_for_update().values_list('pk', flat=True).get(pk=initial['order_id'])
        lock_order_money()
        order = Order.objects.select_for_update().select_related('service', 'customer_account').get(pk=order_id)
        from .points_addon_receipt_usage import prelock as prelock_addon_receipts
        prelock_addon_receipts(order)
        from .precise_discount_funding import prelock_receipts
        prelock_receipts(order)
        from .ordinary_addon_production import eligible as ordinary_addon_eligible
        from .ordinary_transfer_capability import permits as ordinary_transfer_permits
        from .points_business_access import permits
        formal = permits(order, phase='payment', kind='addon')
        if not actor or actor._state.db != transaction.get_connection().alias:
            raise ValidationError('账号不属于当前门店')
        actor = ClubAccount.objects.select_for_update().filter(pk=actor.pk).first()
        intent = OrderAddonIntent.objects.select_for_update().select_related(
            'segment__attribution', 'operator').get(pk=intent_id, order=order)
        _authorization(actor, intent)
        _verify_intent(intent, order)
        precise = intent.confirmation_coin_units_per_coin == COIN_HUNDREDTHS
        if not (precise or formal or getattr(settings, 'ADDON_PAYMENT_INTERNAL_TESTING', False)
                or ordinary_addon_eligible(order, allow_unpaid=True, payment_intent_id=intent_id) or ordinary_transfer_permits(order)):
            raise ValidationError('加购付款与结算尚未开放')
        verify_order_debit_links(order, table_exists=True, lock=True)
        existing = OrderAddonPayment.objects.select_for_update().select_related(
            'intent', 'buyer_transaction__wallet').filter(intent=intent).first()
        if existing:
            from .points_service_payment import uses_native_payment

            if settings.WALLET_BOOK_WRITE_GATE_ENABLED and formal and not precise and not uses_native_payment(order):
                _verify_legacy_points_payment(existing)
            verified = verify_receipt(existing)
            if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
                verified._wallet_book_payment_replay = True
            return verified
        from .points_transfer_refund_access import permits as transfer_permits
        paid_before = None
        if (formal and order.refund_records.exists() and order.refund_records.count() < 3
                and transfer_permits(order, phase='payment')):
            from .points_voluntary_paid_evidence import capture_before_payment_locked
            paid_before = capture_before_payment_locked(order)
        if lifecycle:
            if (intent.provider_id != lifecycle.pk or intent.segment.provider_account_id != lifecycle.pk
                    or intent.segment.provider_business_cycle != lifecycle.business_cycle
                    or not ClubAccount.objects.filter(pk=lifecycle.pk, account_type=ClubAccount.AccountType.PROVIDER,
                        license_membership_active=True, business_cycle=lifecycle.business_cycle).exists()):
                raise ValidationError('加购陪玩账号或履约段已变化，请重新确认')
        wallet = get_wallet(account_id=intent.buyer_id, user_id=order.customer_id, for_update=True, create=False)
        if (settings.WALLET_BOOK_WRITE_GATE_ENABLED and wallet
                and wallet.coin_units_per_coin != (intent.confirmation_coin_units_per_coin or LEGACY_COIN_UNITS)):
            raise AddonWalletUnitChanged()
        from .points_service_payment import uses_native_payment
        split = None
        precise_funding = None
        if precise:
            if uses_native_payment(order):
                if not formal:
                    raise ValidationError('积分本金加购尚未开放')
                from .points_native_addon import verify_purchase
                split = verify_purchase(order, intent, wallet)
            else:
                from .precise_addon import verify_purchase
                precise_funding = verify_purchase(order, intent, wallet, lock=True)
        fee, plan, covered, lots, allocations = _validate_unpaid(order, intent, wallet, lock=True, allow_precise=precise)
        inviter_rate = 0
        units = wallet.coin_units_per_coin
        _consume_lots(lots, allocations, units=units)
        before = wallet.balance
        amount = convert_coin_units(intent.amount, LEGACY_COIN_UNITS, units)
        wallet.balance -= amount
        wallet.save(update_fields=['balance', 'updated_at'])
        debit = Transaction.objects.create(wallet=wallet, amount=-amount, coin_units_per_coin=units, tx_type='PAY',
            balance_before=before, balance_after=wallet.balance, operator_account=actor,
            remark=f'订单 {order.order_no} 加购支付')
        paid_at = debit.created_at
        from engagement.funding_wallet import snapshot_payment_funding_terms
        benefit_terms = snapshot_payment_funding_terms(intent.buyer_id, paid_at)
        from .precise_addon import PRECISE_PRINCIPAL_SPLIT, _principal_intent, precise_principal_split
        from .precise_addon_store_funding import PRINCIPAL_SOURCES
        split = split or precise_principal_split(intent)
        if split:
            benefit_terms[PRECISE_PRINCIPAL_SPLIT] = split
        payment = OrderAddonPayment.objects.create(intent=intent, buyer_transaction=debit, operator=actor,
            inviter_id=order.inviter_account_id, inviter_rate=inviter_rate, commission_fee=fee,
            provider_income=plan.provider_income_units, inviter_income=plan.inviter_income_units,
            store_income=plan.store_income_units, principal=intent.principal, collected_units=covered,
            funding_required=plan.additional_store_funding_units, benefit_terms=benefit_terms, paid_at=paid_at)
        OrderAddonFundingAllocation.objects.bulk_create([OrderAddonFundingAllocation(payment=payment,
            lot_id=part.lot_id, kind=part.kind, amount=part.amount) for part in allocations])
        principal = _principal_intent(intent)
        if split or principal or (precise and (intent.gift or intent.compensation)):
            key = PRINCIPAL_SOURCES if split or principal else 'mixed_precise_sources'
            payment.benefit_terms[key] = _precise_source_receipt(payment, payment.allocations.order_by('pk'))
            if precise_funding:
                from .precise_addon_store_funding import TERMS, sign

                payment.benefit_terms[TERMS] = sign(payment, precise_funding)
            payment.save(update_fields=['benefit_terms'])
        verify_receipt(payment)
        from .addon_funding_release import record_payment_funding_release
        from .ordinary_post_refund_transfer import refresh_for_event
        if not precise and not refresh_for_event(order, source_kind='ADDON_PAYMENT', source_id=payment.pk):
            record_payment_funding_release(order, payment)
        if paid_before is not None:
            from .points_voluntary_paid_evidence import record_payment_locked
            paid_evidence = record_payment_locked(payment, paid_before)
            if (paid_evidence and order.status == order.Status.IN_SERVICE
                    and order.refund_records.count() == 2):
                from .points_followup_paid_handover import transition_payment_in_service_locked
                transition_payment_in_service_locked(order, paid_evidence)
        if actor.account_type == ClubAccount.AccountType.STAFF:
            from console.models import AdminAuditLog
            AdminAuditLog.objects.create(operator_account=actor, operator_name=(actor.nickname or actor.username)[:150],
                method='POST', path='/api/admin/orders/addons/pay/', resource='order-addon-payment',
                object_id=str(payment.pk), request_body={'order_id': order.pk, 'intent_id': intent.pk,
                    'buyer_id': intent.buyer_id, 'amount': amount,
                    **({'coin_units_per_coin': units} if precise else {})}, status_code=200)
        from site_messages.addon_payment_notice import record as record_addon_payment_notice
        record_addon_payment_notice(payment)
        from wallet.notifier import notify_wallet_update
        transaction.on_commit(lambda: notify_wallet_update(wallet))
        return payment
