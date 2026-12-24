"""Post a previously signed service refund in the owner's current wallet unit."""
from django.conf import settings
from rest_framework.exceptions import ValidationError

from engagement.funding_plan import FundingPlanError, RefundablePart, plan_refund
from engagement.funding_wallet import validate_order_funding_sources
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .settlement import SettlementError, compute_provider_income


EVIDENCE_KEY = 'legacy_negotiation_wallet_return'


def requires_proof(refund, *, execution=None):
    effects = refund.benefit_effects
    if isinstance(effects, dict) and EVIDENCE_KEY in effects:
        return True
    if execution is None:
        execution = getattr(refund, 'negotiation_execution', None)
    return bool(execution and execution.proposal.precise_basis is None and execution.customer_transaction_id
                and (refund.customer_transaction_id
                     or execution.customer_transaction.coin_units_per_coin == COIN_HUNDREDTHS))


def cutover_refund_filter():
    """Q selecting refunds that prove a legacy negotiation wallet cutover."""
    from django.db.models import Q

    actual_credit = Q(customer_transaction_id__isnull=False) | Q(
        negotiation_execution__customer_transaction__coin_units_per_coin=COIN_HUNDREDTHS)
    return Q(benefit_effects__has_key=EVIDENCE_KEY) | (
        Q(negotiation_execution__proposal__precise_basis__isnull=True, negotiation_execution__isnull=False)
        & actual_credit)


def has_cutover_refund(order):
    return order.refund_records.filter(cutover_refund_filter()).exists()


def supports_original_order(order):
    from .models import (OrderOriginalShareTransfer, OrderPlatformSubsidy, OrderPointsFundingAllocation,
                         OrderPrestartHandoff, OrderStatusLog)
    from .points_service_payment import needs_integrated_processing

    if (order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED) or not order.in_service_at
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL or not isinstance(order.funding_terms, dict)
            or order.funding_terms.get('coin_units_per_coin', LEGACY_COIN_UNITS) != LEGACY_COIN_UNITS
            or order.is_gift_snapshot or order.source_order_id or order.required_provider_count != 1
            or order.original_amount != order.amount or order.commission_type != 'PERCENT'
            or order.service_clock_version is None or needs_integrated_processing(order)
            or order.inviter_account_id or order.inviter_id or order.inviter_commission or hasattr(order, 'reservation')
            or order.point_allocations.exists() or hasattr(order, 'default_points_snapshot') or hasattr(order, 'precise_settlement')
            or order.addon_intents.filter(payment__isnull=False).exists()
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or OrderPointsFundingAllocation.objects.filter(service_order=order).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()):
        return False
    return order.status_logs.filter(action=OrderStatusLog.Action.ASSIGN, operator_account_id=order.customer_account_id,
        from_status=order.Status.PENDING, to_status=order.Status.GRABBED, reason='老板指定陪玩').exists()


def has_supported_wallet(order):
    """Identify orders eligible for a new first partial refund, independent of editor settings."""
    if not supports_original_order(order) or order.settled_at or order.consumption_confirmed_at or order.refund_records.exists():
        return False
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet')[:2])
    if len(payments) != 1:
        return False
    payment = payments[0]
    sources = list(order.funding_allocations.select_related('lot'))
    return bool(payment.status == Transaction.Status.SUCCESS and not payment.reversal_of_id and not payment.reversals.exists()
        and (payment.wallet.account_id, payment.wallet.user_id) == (order.customer_account_id, order.customer_id)
        and payment.wallet.coin_units_per_coin == COIN_HUNDREDTHS and payment.coin_units_per_coin == LEGACY_COIN_UNITS
        and payment.amount == -order.amount and payment.balance_after == payment.balance_before + payment.amount
        and sum(row.amount for row in sources) == order.amount and all(row.kind == 'PREPAID' and not row.refunded_amount
            and row.lot.account_id == order.customer_account_id and row.lot.coin_units_per_coin == COIN_HUNDREDTHS for row in sources))


def uses_current_proposal_api(order):
    from .amount_contract import order_amount_units

    if not has_supported_wallet(order):
        return False
    try:
        return order_amount_units() == COIN_HUNDREDTHS
    except ValueError as exc:
        raise ValidationError('当前门店记账单位待核对') from exc


def require_pending_coverage(calculation):
    terms = calculation['provider_terms']
    amount = calculation['refund_units']
    if (len(terms) != 1 or calculation['rounding_to_store_units'] or not 0 < amount < terms[0]['original_income_units']
            or terms[0]['burden_units'] != amount or terms[0]['additional_units']):
        raise ValidationError('旧付款的新协商须由本人原待结收益覆盖部分退款')


def basis_for(order, proposal, wallet, *, refund=None):
    amount = proposal.refund_units
    payments = list(order.transactions.select_for_update().filter(tx_type=Transaction.TxType.PAY).order_by('pk')[:2])
    assignments = list(order.providers.order_by('pk')[:2])
    if (proposal.precise_basis is not None or not supports_original_order(order)
            or len(assignments) != 1 or len(payments) != 1 or not 0 < amount < order.amount
            or (not refund and (order.settled_at or order.consumption_confirmed_at or order.refund_records.exists()))):
        raise ValidationError('旧协商按百分位返款的原付款范围待核对')
    payment, assignment = payments[0], assignments[0]
    if (wallet.coin_units_per_coin != COIN_HUNDREDTHS or payment.wallet_id != wallet.pk
            or (wallet.account_id, wallet.user_id) != (order.customer_account_id, order.customer_id)
            or not order.business_cycle or not assignment.provider_business_cycle
            or assignment.released_at not in (None, proposal.accepted_at if refund else None)
            or (assignment.provider_account_id, assignment.provider_id) != (order.provider_account_id, order.provider_id)
            or assignment.commission_type != 'PERCENT' or assignment.settlement_base != order.amount
            or assignment.provider_income != compute_provider_income(order.amount, commission_rate=assignment.commission_rate)
            or order.provider_income != assignment.provider_income or order.shop_income != order.amount - order.provider_income
            or proposal.affected_accounts != [assignment.provider_account_id] or len(proposal.provider_terms) != 1
            or amount >= assignment.provider_income or not proposal.accepted_at
            or not payment.created_at <= order.in_service_at <= proposal.created_at <= proposal.accepted_at
            or payment.coin_units_per_coin != LEGACY_COIN_UNITS or payment.status != Transaction.Status.SUCCESS
            or payment.amount != -order.amount or payment.balance_after != payment.balance_before + payment.amount
            or payment.reversal_of_id or payment.reversals.exists()):
        raise ValidationError('旧协商原付款、原陪玩或金额待核对')
    term = proposal.provider_terms[0]
    if (term.get('account_id') != assignment.provider_account_id or term.get('burden_units') != amount
            or term.get('additional_units') != 0 or term.get('original_income_units') != assignment.provider_income
            or term.get('retained_units') != assignment.provider_income - amount):
        raise ValidationError('旧协商须由本人原待结收益覆盖')
    rows = list(order.funding_allocations.select_for_update().select_related('lot').order_by('pk'))
    validate_order_funding_sources(order, rows)
    if (not rows or sum(row.amount for row in rows) != order.amount or any(row.kind != 'PREPAID'
            or row.lot.coin_units_per_coin != COIN_HUNDREDTHS for row in rows)):
        raise ValidationError('旧协商原本金批次或其当前钱包单位待核对')
    try:
        returned = plan_refund([RefundablePart(row.pk, row.kind, row.amount) for row in rows],
                               amount if refund else 0, units=LEGACY_COIN_UNITS)
    except FundingPlanError as exc:
        raise ValidationError('旧协商原本金返款待核对') from exc
    if any(row.refunded_amount != returned[row.pk] for row in rows):
        raise ValidationError('旧协商原本金批次返款待核对')
    return {'payment_id': payment.pk, 'wallet_id': wallet.pk, 'payment_coin_units_per_coin': LEGACY_COIN_UNITS,
            'buyer_cycle': order.business_cycle, 'provider_cycle': assignment.provider_business_cycle,
            'sources': [[row.pk, row.lot_id, row.amount] for row in rows]}


def verify_credit(execution):
    refund, credit = execution.refund, execution.customer_transaction
    order, proposal = refund.order, execution.proposal
    if (not credit or refund.customer_transaction_id != credit.pk or credit.coin_units_per_coin != COIN_HUNDREDTHS
            or not isinstance(refund.benefit_effects, dict) or refund.recovered_amount or execution.rounding_to_store_units
            or credit.amount != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or list(order.refund_records.values_list('pk', flat=True)) != [refund.pk]
            or list(order.transactions.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS)
                    .values_list('pk', flat=True)) != [credit.pk]
            or not execution.accepted_at <= refund.created_at <= credit.created_at <= execution.created_at):
        raise ValidationError('旧协商的实际百分位返款待核对')
    original = basis_for(order, proposal, credit.wallet, refund=refund)
    if refund.benefit_effects.get(EVIDENCE_KEY) != original:
        raise ValidationError('旧协商原付款凭证待核对')
    return credit


def verify_finalized_credits(order, execution, share):
    from .negotiation_settlement import _verify_settled_assignment

    if (not order.settled_at or execution.finalized_at != order.settled_at
            or not share.assignment.settled_at or share.assignment.settled_at > execution.finalized_at
            or execution.inviter_transaction_id or execution.rounding_transaction_id):
        raise SettlementError('旧协商成熟结算凭证待核对')
    _verify_settled_assignment(order, execution, share.assignment, share, share.settled_report)
    expected = {share.income_transaction_id, execution.shop_transaction_id} - {None}
    credits = set(order.transactions.filter(status=Transaction.Status.SUCCESS,
        tx_type__in=[Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME]).values_list('pk', flat=True))
    if credits != expected:
        raise SettlementError('旧协商存在未关联的收益流水')
    shop = execution.shop_transaction
    expected_store_income = convert_coin_units(order.shop_income, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    if (bool(shop) != bool(expected_store_income) or (shop and (
            shop.tx_type != Transaction.TxType.SHOP_INCOME or shop.coin_units_per_coin != COIN_HUNDREDTHS
            or shop.amount != expected_store_income or shop.wallet.account_id or not shop.wallet.user_id
            or shop.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or shop.pk <= share.income_transaction_id or shop.reversal_of_id or shop.reversals.exists()
            or shop.balance_after != shop.balance_before + shop.amount))):
        raise SettlementError('旧协商门店收益流水待核对')


def verified_execution(refund, *, check_finalized=False):
    from stores.db import transaction
    from .financial_lock import lock_existing_order_money
    from .models import NegotiationExecution, Order
    from .negotiation_execution import verify_execution
    from .negotiation_termination import verify_termination_evidence

    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=refund.order_id)
        try:
            lock_existing_order_money()
            execution = NegotiationExecution.objects.select_for_update().filter(refund_id=refund.pk).first()
            if not execution or not requires_proof(execution.refund, execution=execution):
                raise ValidationError('旧协商缺少原执行凭证')
            shares = verify_execution(execution)
            verify_termination_evidence(execution)
            if check_finalized:
                if order.settled_at:
                    verify_finalized_credits(order, execution, shares[0])
                elif execution.finalized_at or execution.shares.filter(settled_at__isnull=False).exists():
                    raise ValidationError('旧协商最终付款状态待核对')
            return execution, shares[0]
        except (SettlementError, ValueError) as exc:
            raise ValidationError('旧协商退款凭证待核对') from exc


def verified_wallet_credit(refund):
    execution, _ = verified_execution(refund)
    return execution.customer_transaction
