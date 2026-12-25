"""Unperformed paid add-ons refunded atomically with an hourly early completion."""
from datetime import timedelta

from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from wallet.models import Transaction
from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from .addon_refund import _source_plan
from .aftersale_scope import applies_to
from .models import (OrderAddonCompletion, OrderAddonConsumption, OrderAddonPayment,
                     OrderAddonRefund, OrderAddonRefundDecision,
                     OrderAddonRefundEarningDeduction, OrderAddonRefundMainSegmentDeduction,
                     OrderAddonRefundParticipant, OrderAddonRefundProposal,
                     OrderAddonSettlement, OrderSegmentAddonSettlement,
                     OrderParticipationSegment)
from .settlement import SettlementError

ADDON_REFUND_SCOPE = 'hourly_early_completion_addon'


def _locked_payment(order, payment_id, *, lock):
    query = OrderAddonPayment.objects.select_related(
        'intent', 'intent__segment__attribution', 'buyer_transaction__wallet').filter(
        pk=payment_id, intent__order=order)
    if lock:
        query = query.select_for_update()
    payment = query.first()
    if not payment:
        raise SettlementError('所选加购付款不属于本订单，须核对')
    return payment


def _performed(payment):
    return bool(
        payment.completion_requests.filter(status__in=('PENDING', 'ACCEPTED')).exists()
        or OrderAddonCompletion.objects.filter(payment=payment, status='ACCEPTED').exists()
        or OrderAddonSettlement.objects.filter(payment=payment).exists()
        or OrderSegmentAddonSettlement.objects.filter(payment=payment).exists()
        or OrderAddonConsumption.objects.filter(payment=payment).exists()
        or payment.handovers.exists()
    )


def _prior_addon_income(payment):
    return sum(row.amount for row in payment.refund_earning_deductions.all())


def snapshot(order, payment_id, *, lock=False):
    if type(payment_id) is not int or isinstance(payment_id, bool) or payment_id <= 0:
        raise SettlementError('加购付款编号无效')
    if getattr(order, 'precise_settlement', None) is not None:
        raise SettlementError('百分位小时单不支持加购组合提前完成')
    payment = _locked_payment(order, payment_id, lock=lock)
    intent, tx = payment.intent, payment.buyer_transaction
    units = payment.coin_units_per_coin
    if (intent.order_id != order.pk or intent.buyer_id != order.customer_account_id
            or intent.provider_id != order.provider_account_id
            or intent.segment.attribution.order_id != order.pk
            or intent.segment.provider_account_id != intent.provider_id
            or tx.coin_units_per_coin != units):
        raise SettlementError('所选加购付款归属或单位待核对')
    if units != LEGACY_COIN_UNITS:
        raise SettlementError('百分位加购暂不支持随小时单提前完成退回')
    if type(intent.amount) is not int or intent.amount <= 0 or intent.amount % LEGACY_COIN_UNITS:
        raise SettlementError('所选加购退款金额待核对')
    if payment.refund_records.exists() or _performed(payment):
        raise SettlementError('所选加购已退款、已履约或正在变更他人，不能随主单退回')
    if payment.refund_proposals.filter(
            Q(status__in=('PENDING', 'ACCEPTED')) | Q(refund__isnull=False)).exists():
        raise SettlementError('所选加购已有退款方案或退款凭证，不能随主单退回')
    from .addon_payment import verify_original_payment
    try:
        verify_original_payment(payment)
    except ValidationError as exc:
        raise SettlementError('所选加购原付款凭证待核对') from exc
    if (tx.order_id is not None or tx.wallet.account_id != intent.buyer_id
            or tx.tx_type != Transaction.TxType.PAY or tx.status != Transaction.Status.SUCCESS
            or tx.reversal_of_id or tx.reversals.exists()
            or tx.balance_before + tx.amount != tx.balance_after
            or not payment.matches_buyer_debit_amount()):
        raise SettlementError('所选加购原扣款流水待核对')
    allocations = list(payment.allocations.select_related('lot').order_by('pk'))
    if not allocations or any(row.refunded_amount for row in allocations):
        raise SettlementError('所选加购原资金来源或历史退款待核对')
    source_plan = _source_plan(payment, intent.amount, original_allocations=allocations)
    expected = payment.funding_amount(intent.amount)
    if (sum(part['amount_raw'] for part in source_plan) != expected
            or {part['allocation_id'] for part in source_plan} != {row.pk for row in allocations}):
        raise SettlementError('所选加购原付款来源不完整，不能全额退回')
    buyer_units = tx.wallet.coin_units_per_coin
    buyer_amount = convert_coin_units(intent.amount, LEGACY_COIN_UNITS, buyer_units)
    if buyer_amount != -tx.amount or buyer_amount <= 0:
        raise SettlementError('所选加购实付金额待核对')
    available_addon = max(payment.provider_income - _prior_addon_income(payment), 0)
    addon_pending = min(intent.amount, available_addon)
    return {
        'version': 2, 'payment_id': payment.pk, 'intent_id': intent.pk,
        'addon_name': intent.addon_name, 'amount': intent.amount,
        'payment_units': units, 'buyer_units': buyer_units, 'buyer_amount': buyer_amount,
        'buyer_wallet_id': tx.wallet_id, 'buyer_transaction_id': tx.pk,
        'source_plan': source_plan, 'provider_id': intent.provider_id,
        'provider_income': payment.provider_income, 'store_income': payment.store_income,
        'commission_fee': payment.commission_fee,
        'addon_pending_deduction': addon_pending,
        'main_pending_deduction': intent.amount - addon_pending,
        'segment_id': intent.segment_id,
    }


def selected_snapshots(order, payment_ids, *, lock=False):
    if payment_ids is None:
        payment_ids = []
    if not isinstance(payment_ids, list):
        raise ValidationError('选中加购须为付款编号列表')
    if any(type(value) is not int or isinstance(value, bool) or value <= 0 for value in payment_ids):
        raise ValidationError('选中加购付款编号必须为正整数')
    if len(set(payment_ids)) != len(payment_ids):
        raise ValidationError('选中加购付款编号不能重复')
    return [snapshot(order, payment_id, lock=lock) for payment_id in sorted(payment_ids)]


def _locked_case(order, provider_id, *, agreement, operator_account):
    from .models import AfterSale

    case = AfterSale.objects.select_for_update().filter(order=order).first()
    if case is not None:
        if case.status == 'OPEN':
            raise SettlementError('本单售后正在处理，不能随主单同步退回加购')
        if case.addon_payment_id is not None:
            raise SettlementError('本单已有指定加购的售后记录，不能随主单退回')
        if not applies_to(case, provider_id):
            raise SettlementError('本单已有售后的范围未覆盖该加购履约人，不能随主单退回')
        return case
    return AfterSale.objects.create(
        order=order, account_id=order.customer_account_id,
        reason='小时单提前完成同步退回未履约加购',
        status='RESOLVED', resolution='小时单提前完成同步退回未履约加购',
        operator=operator_account, resolved_at=timezone.now(), history=[],
        client_request_id=f'early-hours-{agreement.pk}'[:64],
        affected_provider_account_ids=[provider_id], affected_segment_ids=None)


def _addon_evidence(refund):
    proposal = refund.proposal
    return {
        'payment_id': refund.payment_id, 'intent_id': refund.payment.intent_id,
        'addon_name': refund.payment.intent.addon_name, 'amount': refund.amount,
        'refund_id': refund.pk, 'proposal_id': refund.proposal_id, 'case_id': proposal.case_id,
        'buyer_transaction_id': refund.buyer_transaction_id,
        'buyer_amount': refund.buyer_transaction.amount,
        'buyer_units': refund.buyer_coin_units_per_coin,
        'addon_pending_deduction': refund.addon_pending_deduction,
        'main_pending_deduction': refund.main_pending_deduction,
        'wallet_deduction': refund.wallet_deduction,
        'deposit_deduction': refund.deposit_deduction,
        'rounding_surplus': refund.rounding_surplus,
        'provider_transaction_id': refund.provider_transaction_id,
        'provider_id': refund.payment.intent.provider_id,
        'segment_id': refund.payment.intent.segment_id,
        'source_plan': proposal.source_plan,
    }


def _unique_refund_time(order, refund, *, floor):
    latest = OrderAddonRefund.objects.filter(order=order).exclude(pk=refund.pk).order_by(
        '-created_at').values_list('created_at', flat=True).first()
    if latest is not None and latest > floor:
        floor = latest
    if refund.created_at <= floor:
        refund.created_at = floor + timedelta(microseconds=1)
        OrderAddonRefund.objects.filter(pk=refund.pk).update(created_at=refund.created_at)


def execute_locked(order, snapshots, *, agreement, operator, operator_account, retained_main_provider):
    from engagement.funding_wallet import lock_refund_lots, restore_source_locked
    from users.models import EscortProfile
    from wallet.services import get_wallet
    from .addon_payment import verify_original_payment
    from .addon_refund import _participants
    from .refunds import post_refund_locked

    if not snapshots:
        return []
    if getattr(order, 'precise_settlement', None) is not None:
        raise SettlementError('百分位小时单不支持加购组合提前完成')
    wallet = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id,
                        for_update=True, create=False, bind_missing=False)
    if (not wallet or not wallet.is_active
            or wallet.pk != snapshots[0]['buyer_wallet_id']
            or wallet.coin_units_per_coin != snapshots[0]['buyer_units']):
        raise SettlementError('老板钱包不可用于加购退款或单位已变化')
    total = sum(item['buyer_amount'] for item in snapshots)
    if wallet.balance + total > coin_amount_limit(wallet.coin_units_per_coin):
        raise SettlementError('加购退款后钱包余额超过系统范围')
    provider_id = snapshots[0]['provider_id']
    if any(item['provider_id'] != provider_id for item in snapshots):
        raise SettlementError('所选加购的履约人待核对')
    case = _locked_case(order, provider_id, agreement=agreement, operator_account=operator_account)
    results = []
    for item in snapshots:
        current = snapshot(order, item['payment_id'], lock=True)
        if current != item:
            raise SettlementError('所选加购的方案已变化，须重新确认')
        if (item['buyer_wallet_id'] != wallet.pk
                or item['buyer_units'] != wallet.coin_units_per_coin):
            raise SettlementError('所选加购的退款钱包或单位待核对')
        payment = OrderAddonPayment.objects.select_for_update().select_related(
            'intent', 'intent__segment__attribution', 'buyer_transaction').get(pk=item['payment_id'])
        try:
            verify_original_payment(payment)
        except ValidationError as exc:
            raise SettlementError('所选加购原付款凭证待核对') from exc
        try:
            people = _participants(payment, case, item['amount'], None)
        except ValidationError as exc:
            raise SettlementError('所选加购的退款责任分摊待核对') from exc
        if (len(people) != 1 or people[0]['account_id'] != item['provider_id']
                or people[0]['basis'] < item['amount']
                or sum(entry['refund_basis'] for entry in people[0]['share_plan']) != item['amount']
                or len(people[0]['share_plan']) != 1
                or people[0]['share_plan'][0]['segment_id'] != payment.intent.segment_id):
            raise SettlementError('所选加购的退款责任人或履约段待核对')
        person = people[0]
        segment_id = payment.intent.segment_id
        if not OrderParticipationSegment.objects.filter(
                pk=segment_id, attribution__order=order,
                provider_account_id=person['account_id']).exists():
            raise SettlementError('所选加购的履约段归属待核对')
        amount = item['amount']
        burden = person['burden']
        if burden < amount:
            raise SettlementError('所选加购的退款承担金额待核对')
        rounding_surplus = burden - amount
        outstanding = burden
        available_addon = sum(entry['income'] for entry in person['share_plan'])
        addon_pending = min(outstanding, max(available_addon, 0))
        outstanding -= addon_pending
        prior_main = OrderAddonRefundParticipant.objects.filter(
            proposal__payment__intent__order=order,
            proposal__refund__isnull=False, account_id=person['account_id']).aggregate(
            total=Sum('main_pending_deduction'))['total'] or 0
        available_main = max(retained_main_provider - prior_main, 0)
        main_pending = min(outstanding, available_main)
        outstanding -= main_pending
        wallet_deduction = 0
        provider_tx = None
        if outstanding:
            profile = EscortProfile.objects.select_for_update().filter(
                account_id=person['account_id']).first()
            if not profile:
                raise SettlementError('陪玩资料不存在')
            provider_wallet = get_wallet(account_id=person['account_id'], user_id=profile.user_id,
                                         for_update=True, create=False)
            if provider_wallet and (not provider_wallet.is_active
                    or provider_wallet.coin_units_per_coin != LEGACY_COIN_UNITS):
                raise SettlementError('陪玩钱包不可用于加购退款承担')
            available_wallet = provider_wallet.balance if provider_wallet and provider_wallet.is_active else 0
            wallet_deduction = min(outstanding, available_wallet)
            outstanding -= wallet_deduction
            if outstanding:
                raise SettlementError('陪玩待结算收益、钱包及押金不足，请先补足后退款')
        allocations = {row.pk: row for row in payment.allocations.select_for_update().order_by('pk')}
        if set(allocations) != {part['allocation_id'] for part in item['source_plan']}:
            raise SettlementError('所选加购原付款批次待核对')
        planned_source = _source_plan(payment, amount, original_allocations=list(allocations.values()))
        if planned_source != item['source_plan']:
            raise SettlementError('所选加购原付款来源待核对')
        lots = lock_refund_lots(order.customer_account_id,
            {row.lot_id for row in allocations.values()}, '所选加购原资金来源待核对')
        for part in item['source_plan']:
            allocation = allocations[part['allocation_id']]
            if allocation.refunded_amount:
                raise SettlementError('所选加购已存在退款，请先核对')
            restore_source_locked(allocation, lots[allocation.lot_id], part['amount_raw'],
                                  item['payment_units'], wallet.coin_units_per_coin)
        buyer_tx = post_refund_locked(wallet, item['buyer_amount'], wallet.coin_units_per_coin,
            order=None, operator=operator, operator_account=operator_account,
            remark=f'订单 {order.order_no} 加购退款')
        if wallet_deduction:
            provider_wallet = get_wallet(account_id=person['account_id'],
                                         user_id=profile.user_id, for_update=True, create=False)
            provider_tx = post_refund_locked(provider_wallet, -wallet_deduction, LEGACY_COIN_UNITS,
                order=None, operator=operator, operator_account=operator_account,
                remark=f'订单 {order.order_no} 加购退款承担')
        request_id = f'early-hc-{agreement.pk}-{payment.pk}'[:64]
        if OrderAddonRefundProposal.objects.filter(payment=payment, request_id=request_id).exists():
            raise SettlementError('提前完成加购退款方案已存在，请先核对')
        proposal = OrderAddonRefundProposal.objects.create(
            payment=payment, case=case, case_opened_at=case.created_at,
            case_request_id=case.client_request_id, created_by=operator_account,
            request_id=request_id, amount=amount, source_plan=item['source_plan'],
            cross_pending_plan=None, precise_pending_plan=None,
            explanation='小时单提前完成同步退回未履约加购', status='PENDING')
        proposal.refresh_from_db(fields=['created_at'])
        decided_at = timezone.now()
        if decided_at < proposal.created_at:
            decided_at = proposal.created_at
        OrderAddonRefundDecision.objects.bulk_create([
            OrderAddonRefundDecision(proposal=proposal, account_id=payment.intent.buyer_id,
                                     role='BOSS', accepted=True, decided_at=decided_at),
            OrderAddonRefundDecision(proposal=proposal, account_id=person['account_id'],
                                     role='PROVIDER', accepted=True, decided_at=decided_at),
        ])
        proposal.status = 'ACCEPTED'
        proposal.accepted_at = decided_at
        proposal.save(update_fields=['status', 'accepted_at'])
        participant = OrderAddonRefundParticipant.objects.create(
            proposal=proposal, account_id=person['account_id'], basis=person['basis'],
            burden=burden, excess_burden=person['excess_burden'],
            share_plan=person['share_plan'], addon_pending_deduction=addon_pending,
            main_pending_deduction=main_pending, wallet_deduction=wallet_deduction,
            deposit_deduction=0, provider_transaction=provider_tx)
        refund = OrderAddonRefund.objects.create(
            order=order, payment=payment, proposal=proposal, operator=operator_account,
            legacy_operator=operator, amount=amount,
            addon_pending_deduction=addon_pending, main_pending_deduction=main_pending,
            wallet_deduction=wallet_deduction, deposit_deduction=0,
            rounding_surplus=rounding_surplus, buyer_transaction=buyer_tx,
            buyer_coin_units_per_coin=buyer_tx.coin_units_per_coin,
            provider_transaction=provider_tx)
        floor = max(buyer_tx.created_at, proposal.accepted_at)
        main_refund = order.refund_records.order_by('pk').first()
        if main_refund is not None and main_refund.created_at > floor:
            floor = main_refund.created_at
        _unique_refund_time(order, refund, floor=floor)
        if addon_pending:
            OrderAddonRefundEarningDeduction.objects.create(
                refund=refund, payment=payment, amount=addon_pending,
                coin_units_per_coin=LEGACY_COIN_UNITS, participant=participant,
                segment_id=segment_id)
        if main_pending:
            OrderAddonRefundMainSegmentDeduction.objects.create(
                participant=participant, segment_id=segment_id, amount=main_pending)
        results.append(_addon_evidence(refund))
    return results


def verify_addon_refund(order, entry):
    from .addon_payment import verify_receipt
    from .addon_refund_share_allocation import verify as verify_share_allocations

    if (not isinstance(entry, dict) or type(entry.get('payment_id')) is not int
            or type(entry.get('refund_id')) is not int):
        raise SettlementError('提前完成加购退款凭证异常')
    refund = OrderAddonRefund.objects.filter(
        pk=entry['refund_id'], order=order, payment_id=entry['payment_id']).select_related(
        'proposal__case', 'payment__intent', 'buyer_transaction', 'provider_transaction').first()
    if not refund:
        raise SettlementError('提前完成加购退款凭证缺失')
    if (refund.order_id != order.pk or refund.payment.intent.order_id != order.pk
            or refund.proposal.status != 'ACCEPTED' or refund.amount <= 0
            or refund.buyer_coin_units_per_coin != LEGACY_COIN_UNITS
            or refund.payment.coin_units_per_coin != LEGACY_COIN_UNITS):
        raise SettlementError('提前完成加购退款凭证待核对')
    if set(refund.payment.refund_records.values_list('pk', flat=True)) != {refund.pk}:
        raise SettlementError('提前完成加购退款笔数待核对')
    rows = list(refund.payment.allocations.select_related('lot').order_by('pk'))
    plan = _source_plan(refund.payment, refund.amount, original_allocations=rows,
                        returned={row.pk: 0 for row in rows})
    if refund.proposal.source_plan != plan or entry != _addon_evidence(refund):
        raise SettlementError('提前完成加购退款凭证待核对')
    try:
        verify_receipt(refund.payment)
        verify_share_allocations(refund)
    except ValidationError as exc:
        raise SettlementError('提前完成加购退款流水待核对') from exc
    return refund
