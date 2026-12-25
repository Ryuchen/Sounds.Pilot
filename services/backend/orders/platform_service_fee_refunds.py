"""D207 fee adjustments, sourced from already authorized refund receipts."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from stores.context import current_database
from stores.db import transaction
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import OrderAddonRefund, PlatformServiceFeeAccrual, PlatformServiceFeeReversal
from .order_funds import OrderFunds, RefundLedgerError, has_reversal
from .settlement import SettlementError


def _hundredths(amount, units):
    return convert_coin_units(amount, units, COIN_HUNDREDTHS)


def _ordinary_execution(refund):
    execution = getattr(refund, 'negotiation_execution', None)
    evidence = getattr(execution, 'addon_settlement_evidence', None)
    if (evidence and evidence.settlement.order_id == refund.order_id and not evidence.settlement.redemption_id
            and execution.proposal.precise_basis is None):
        return execution
    return None


def main_refund_credit_link(refund):
    # The legacy mixed-payment lane records the buyer credit on its execution.
    if refund.customer_transaction_id:
        return refund.customer_transaction
    execution = _ordinary_execution(refund)
    if execution is None:
        from .ordinary_addon_followup_settlement import is_followup
        candidate = getattr(refund, 'negotiation_execution', None)
        link = getattr(candidate, 'previous_followup', None)
        if link and link.order_id == refund.order_id and is_followup(link):
            execution = candidate
    return execution.customer_transaction if execution else None


def _ordinary_team_basis(order, payment, settled_at, gross, refund, execution, *, recorded_at):
    from engagement.funding_plan import FundingPlanError, RefundablePart, plan_refund
    from engagement.funding_wallet import validate_order_funding_sources
    from .ordinary_refund_receipt_evidence import verified_shares
    from .ordinary_refunded_addon_settlement import _digest
    from .ordinary_untransferred_scope import supports

    evidence = execution.addon_settlement_evidence
    settlement, credit = evidence.settlement, execution.customer_transaction
    if (not settled_at or order.settled_at != settled_at or settlement.finalized_at != settled_at
            or execution.finalized_at != settled_at or order.funding_terms is None or evidence.wallet_cutover_id
            or order.addon_intents.filter(payment__isnull=False).exists() or order.addon_refunds.exists()
            or payment.coin_units_per_coin != LEGACY_COIN_UNITS or not credit
            or credit.coin_units_per_coin != LEGACY_COIN_UNITS or credit.wallet_id != payment.wallet_id
            or refund.customer_transaction_id not in (None, credit.pk)
            or not payment.created_at <= refund.created_at <= credit.created_at <= execution.created_at <= settled_at
            or not 0 < refund.amount == credit.amount < order.amount
            or settlement.paid_units != order.amount - credit.amount
            or gross < _hundredths(order.amount, LEGACY_COIN_UNITS)
            or order.payment_status != order.PaymentStatus.PARTIALLY_REFUNDED
            or not isinstance(refund.benefit_effects, dict)
            or not isinstance(evidence.facts, dict) or evidence.facts_hash != _digest(evidence.facts)
            or evidence.facts.get('order_id') != order.pk or evidence.facts.get('execution_id') != execution.pk
            or not supports(order, boundary=execution.proposal.created_at)):
        raise ValueError('普通双陪主单付款、返款或结清凭证待核对')
    actual_returns = order.transactions.filter(tx_type=Transaction.TxType.REFUND,
        status=Transaction.Status.SUCCESS, amount__gt=0, created_at__lte=settled_at)
    if set(actual_returns.values_list('pk', flat=True)) != {credit.pk}:
        raise ValueError('普通双陪主单实际返款流水不唯一')
    from django.core.exceptions import ValidationError as DjangoValidationError
    try:
        shares = verified_shares(execution)
    except DjangoValidationError as exc:
        raise ValueError('普通双陪主单退款凭证待核对') from exc
    if len(shares) != 1 or shares[0].coin_units_per_coin != LEGACY_COIN_UNITS:
        raise ValueError('普通双陪主单退款承担凭证待核对')

    sources = list(order.funding_allocations.select_related('lot').order_by('pk'))
    validate_order_funding_sources(order, sources)
    try:
        returned = plan_refund([RefundablePart(row.pk, row.kind, row.amount) for row in sources], credit.amount)
    except FundingPlanError as exc:
        raise ValueError('普通双陪主单退款来源待核对') from exc
    if (sum(row.amount for row in sources) != order.amount or len({row.kind for row in sources}) < 2
            or any(row.refunded_amount != returned[row.pk] for row in sources)):
        raise ValueError('普通双陪主单退款来源待核对')
    first_posted_at = _verify_ordinary_team_postings(order, settlement, execution, evidence, shares[0],
                                                   recorded_at=recorded_at)
    _verify_ordinary_team_funding(order, settlement, evidence.facts, cutoff=first_posted_at)
    return gross - _hundredths(credit.amount, credit.coin_units_per_coin)


def _verify_ordinary_team_funding(order, settlement, facts, *, cutoff):
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.db import DatabaseError, InterfaceError
    from users.receipt_usage_sources import verify_allocations_for_read
    from .models import OrderAddonFundingRelease
    from .precise_discount_funding_release import verify_original_allocations_for_read

    allocations = list(order.service_funding_allocations.select_related('receipt').order_by('pk'))
    uses = list(settlement.funding_uses.order_by('allocation_id').values_list('allocation_id', 'amount'))
    expected_uses = [(allocation.pk, allocation.amount) for allocation in allocations]
    combined = facts.get('combined')
    expected = {
        'net_coin_units': settlement.paid_units, 'net_principal_units': settlement.principal_units,
        'planned_provider_external_units': settlement.recovery_units, 'net_gift_units': settlement.gift_units,
        'net_compensation_units': settlement.compensation_units, 'required_units': settlement.funding_units,
        'provider_income_units': settlement.provider_units, 'inviter_income_units': settlement.inviter_units,
        'store_income_units': settlement.store_units, 'allocated_units': settlement.funding_units,
        'release_units': 0, 'remaining_units': 0,
    }
    from .compensation import collected
    if (not isinstance(combined, dict) or combined.get('collected_units', 0) != settlement.collected_units
            or settlement.collected_units != collected(order, settlement.compensation_units)
            or uses != expected_uses or facts.get('funding_uses') != [list(row) for row in uses]
            or sum(amount for _, amount in uses) != settlement.funding_units
            or settlement.funding_units != order.settlement_store_funding
            or any(combined.get(key) != amount for key, amount in expected.items())
            or OrderAddonFundingRelease.objects.filter(allocation_id__in=[pk for pk, _ in uses]).exists()):
        raise ValueError('普通双陪主单冻结补资与实际使用待核对')
    try:
        verify_original_allocations_for_read(order, allocations, cutoff=cutoff, verify_usage=False,
                                             units=LEGACY_COIN_UNITS)
        receipts = {allocation.receipt_id: allocation.receipt for allocation in allocations}
        for receipt in receipts.values():
            if receipt.usage_version is not None:
                verify_allocations_for_read(receipt)
            elif getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False):
                raise ValueError('原补资到账用途台账缺失')
    except (DatabaseError, InterfaceError, DjangoValidationError, ValidationError) as exc:
        raise ValueError('普通双陪主单原补资实账待核对') from exc


def _verify_ordinary_team_postings(order, settlement, execution, evidence, affected, *, recorded_at):
    from .negotiation_settlement import negotiated_aftersale_start
    from .report_eligibility import assignment_report_error, report_wait_reason

    people = list(settlement.persons.select_related('segment__attribution', 'report', 'income_transaction__wallet'))
    assignments = {row.provider_account_id: row for row in order.providers.all()}
    accounts = {row.segment.provider_account_id for row in people}
    zone = timezone.get_default_timezone()
    clock = {'completed_at': order.completed_at.isoformat() if order.completed_at else None,
             'clock_version': order.service_clock_version, 'aftersale_hours': order.service_aftersale_hours,
             'freeze_hours': order.service_freeze_hours}
    if (not order.completed_at or any(value is None or evidence.facts.get(key) != value
                                      for key, value in clock.items())
            or len(people) != 2 or accounts != set(assignments) or len(accounts) != 2
            or max(row.settled_at for row in people) != settlement.finalized_at
            or sum(row.amount for row in people) != settlement.provider_units
            or settlement.store_transaction_id != execution.shop_transaction_id
            or settlement.inviter_transaction_id != execution.inviter_transaction_id
            or evidence.rounding_transaction_id != execution.rounding_transaction_id
            or execution.rounding_to_store_units > settlement.store_units):
        raise ValueError('普通双陪主单最终到账凭证待核对')
    credits = [(settlement.store_transaction, settlement.store_units - execution.rounding_to_store_units,
                Transaction.TxType.SHOP_INCOME, None, None, settlement.finalized_at),
               (evidence.rounding_transaction, execution.rounding_to_store_units,
                Transaction.TxType.SHOP_INCOME, None, None, settlement.finalized_at),
               (settlement.inviter_transaction, settlement.inviter_units, Transaction.TxType.INCOME,
                order.inviter_account_id, order.inviter_id, settlement.finalized_at)]
    for person in people:
        assignment = assignments[person.segment.provider_account_id]
        share = affected if assignment.pk == affected.assignment_id else None
        income = share.retained_income if share else assignment.provider_income
        report = person.report
        start = negotiated_aftersale_start(order, execution, assignment, share)
        if (person.segment.attribution.order_id != order.pk or person.amount != income or not start
                or person.settled_at != assignment.settled_at
                or person.settled_at < max(order.completed_at, start + timedelta(hours=order.service_aftersale_hours))
                or report_wait_reason(order, report, person.settled_at)
                or assignment_report_error(order, report, assignment, person.settled_at)
                or (share and (share.settled_at != person.settled_at or share.settled_report_id != report.pk
                               or share.report_submitted_at != report.submitted_at
                               or share.income_transaction_id != person.income_transaction_id))):
            raise ValueError('普通双陪本人到账凭证待核对')
        credits.append((person.income_transaction, income, Transaction.TxType.INCOME,
                        assignment.provider_account_id, assignment.provider_id, person.settled_at))
    for tx, amount, kind, account_id, user_id, settled_at in credits:
        if (bool(tx) != bool(amount) or (tx and (
                tx.order_id != order.pk or tx.tx_type != kind or tx.status != Transaction.Status.SUCCESS
                or tx.amount != amount or tx.coin_units_per_coin != LEGACY_COIN_UNITS
                or not settled_at <= tx.created_at <= recorded_at
                or timezone.localdate(tx.created_at, zone).replace(day=1) != timezone.localdate(settled_at, zone).replace(day=1)
                or tx.wallet.account_id != account_id or tx.balance_after != tx.balance_before + tx.amount
                or tx.reversal_of_id or tx.reversals.exists()
                or (kind == Transaction.TxType.SHOP_INCOME
                    and (not tx.wallet.user or tx.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME))
                or (kind == Transaction.TxType.INCOME and tx.wallet.user_id != user_id)))):
            raise ValueError('普通双陪主单实际到账流水待核对')
    actual = order.transactions.filter(tx_type__in=(Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME),
        status=Transaction.Status.SUCCESS)
    if set(actual.values_list('pk', flat=True)) != {tx.pk for tx, *_ in credits if tx}:
        raise ValueError('普通双陪主单到账流水不唯一')
    return min(row.settled_at for row in people)


def _primary_credit(refund, payment, *, basis_key=None, settled_at=None, funds=None):
    from .refund_wallet_evidence import verified_refund_credit
    from .early_completion_returns import is_completion_refund

    if not refund.customer_transaction_id:
        raise ValueError('退款缺少原返款关联')
    execution = getattr(refund, 'negotiation_execution', None)
    if execution and execution.proposal.precise_basis is not None:
        from .main_order_waiver import mixed_waiver_history
        from .precise_negotiation import settled_refund_evidence

        mixed = mixed_waiver_history(refund.order, read_only=True) if not basis_key else None
        if mixed:
            if mixed.prior_execution_id != execution.pk or mixed.payment.pk != payment.pk:
                raise ValueError('普通退款续免的原返款凭证待核对')
            credit = execution.customer_transaction
        else:
            share = settled_refund_evidence(refund.order)
            if not share or share.execution.refund_id != refund.pk:
                raise ValueError('原协商返款凭证待核对')
            if basis_key and (not share.execution.proposal.precise_basis.get(basis_key)
                              or share.execution.finalized_at != settled_at):
                raise ValueError('优惠订单的原协商结算待核对')
            credit = share.execution.customer_transaction
    else:
        if basis_key:
            raise ValueError('优惠订单缺少原协商结算')
        credit = verified_refund_credit(refund, funds=funds)
        if is_completion_refund(refund):
            from .precise_settlement import verify_plan
            from .precise_settlement_models import OrderPreciseSettlement

            plan = OrderPreciseSettlement.objects.filter(order_id=refund.order_id, payment=payment).first()
            if not plan:
                from .precise_round_completion import verify_legacy_round_credits
                from .settlement import SettlementError
                from .reservation_pricing import HOURLY_UNITS
                try:
                    if refund.order.price_unit_snapshot in HOURLY_UNITS:
                        from .early_completion_hours import verify_legacy_hourly_credits
                        verify_legacy_hourly_credits(refund.order, payment=payment)
                    else:
                        verify_legacy_round_credits(refund.order, payment=payment)
                except SettlementError as exc:
                    raise ValueError('提前完成的订单缺少原百分位分账') from exc
            else:
                verify_plan(refund.order, plan, list(refund.order.providers.order_by('pk')))
    if (credit.pk != refund.customer_transaction_id or credit.wallet_id != payment.wallet_id
            or refund.order_id != payment.order_id or credit.created_at < payment.created_at):
        raise ValueError('退款返款与原付款关联不唯一')
    return credit


def _verified_team_refund_credits(order, payment, settled_at, refunds):
    from .precise_negotiation import settled_refund_evidence
    from .staff_grab_funding import marked

    staff = marked(order)
    if (order.required_provider_count != 2 or (order.funding_terms is not None and not staff) or not settled_at
            or payment.coin_units_per_coin != COIN_HUNDREDTHS or settled_at != order.settled_at):
        raise ValueError('双陪原付款或结算待核对')
    current = settled_refund_evidence(order)
    if not current or current.execution.finalized_at != settled_at:
        raise ValueError('双陪协商结算凭证待核对')
    if (order.addon_intents.filter(payment__isnull=False).exists()
            and not (current.execution.proposal.precise_basis.get('team') or {}).get('retained_addon')):
        raise ValueError('双陪保留加购的结算凭证待核对')
    previous = getattr(current, '_verified_previous_share', None)
    executions = (previous.execution, current.execution) if previous else (current.execution,)
    if len(refunds) != len(executions) or {refund.pk for refund in refunds} != {item.refund_id for item in executions}:
        raise ValueError('双陪协商实退凭证不完整')
    credits = {}
    for item in executions:
        basis = item.proposal.precise_basis
        credit = item.customer_transaction
        if (not basis.get('team') or (staff and not basis['team'].get('staff_grab')) or basis.get('payment_id') != payment.pk
                or credit.wallet_id != payment.wallet_id or credit.created_at < payment.created_at):
            raise ValueError('双陪返款与原付款待核对')
        credits[item.refund_id] = credit
    return credits


def funded_followup(order):
    if order.required_provider_count != 2 or not getattr(order, 'points_settlement', None):
        return None
    links = list(order.negotiation_followups.filter(projected_ledger__ordinary_addon_followup_version=1)[:2])
    if len(links) > 1:
        raise ValueError('追加协商凭证不唯一')
    return links[0] if links else None


def negotiated_basis(order, link, payment, gross, refunds):
    from .ordinary_addon_followup_settlement import verify_finalized_locked

    with transaction.atomic():
        if link:
            verify_finalized_locked(order, link)
            executions = (link.previous, link.execution)
        else:
            from .ordinary_refunded_addon_settlement import verify_recorded_locked
            plan, _ = verify_recorded_locked(order)
            executions = (plan.ordinary_refund_addon_evidence.execution,)
    expected = {row.refund_id for row in executions if row.refund_id}
    if {r.pk for r in refunds} != expected or len(refunds) != len(expected):
        raise ValueError('追加协商退款轮次待核对')
    net = gross
    for refund in refunds:
        credit = main_refund_credit_link(refund)
        if (not credit or credit.pk != refund.negotiation_execution.customer_transaction_id
                or credit.order_id != order.pk or credit.wallet_id != payment.wallet_id
                or credit.tx_type != 'REFUND' or credit.status != 'SUCCESS' or credit.reversal_of_id or credit.reversals.exists()
                or credit.balance_before + credit.amount != credit.balance_after
                or not payment.created_at <= credit.created_at <= order.settled_at
                or _hundredths(credit.amount, credit.coin_units_per_coin) != _hundredths(refund.amount, LEGACY_COIN_UNITS)):
            raise ValueError('追加协商退款流水待核对')
        net -= _hundredths(refund.amount, LEGACY_COIN_UNITS)
    paid = _hundredths(-payment.amount, payment.coin_units_per_coin)
    if not 0 <= gross - net <= paid <= gross:
        raise ValueError('协商返款与原付款待核对')
    return 0 if gross - net == paid else net


def primary_cash_basis(payment, settled_at, gross, refunds, *, team_period_end=None, recorded_at=None, funds=None):
    """Original basis after the cash actually returned by settlement."""
    paid = _hundredths(-payment.amount, payment.coin_units_per_coin)
    order = funds.order if funds else payment.order
    if (not order or order.pk != payment.order_id or order._state.db != payment._state.db or paid != _hundredths(order.amount, LEGACY_COIN_UNITS)
            or payment.tx_type != Transaction.TxType.PAY or payment.status != Transaction.Status.SUCCESS
            or payment.wallet.account_id != order.customer_account_id or payment.wallet.user_id != order.customer_id
            or payment.reversal_of_id or has_reversal(payment, funds)
            or payment.created_at > settled_at
            or payment.balance_after != payment.balance_before + payment.amount):
        raise ValueError('主单原付款待核对')
    from .main_order_waiver import DUAL_PROOF
    from .platform_service_fee import team_fee_proof_required, verify_team_fee_settlement
    from .precise_discount import requires_proof as discount_proof_required
    from .precise_vip_discount import fee_proof_required as vip_fee_proof_required, verify_fee_settlement

    refunds = list(refunds)
    link = funded_followup(order)
    evidence = getattr(getattr(order, 'points_settlement', None), 'ordinary_refund_addon_evidence', None)
    if link or evidence:
        if (not link and order.required_provider_count == 2 and len(refunds) == 1
                and 0 < refunds[0].amount < order.amount and not order.addon_intents.filter(payment__isnull=False).exists()
                and order.funding_allocations.order_by().values('kind').distinct().count() > 1
                and (execution := _ordinary_execution(refunds[0]))):
            return _ordinary_team_basis(order, payment, settled_at, gross, refunds[0], execution,
                                        recorded_at=recorded_at or timezone.now())
        return negotiated_basis(order, link, payment, gross, refunds)
    from .dual_hourly_transfer_refund import PROOF, is_transferred_refund

    if len(refunds) == 1 and is_transferred_refund(refunds[0]):
        from .segment_settlement import verify_finalized

        refund = refunds[0]
        manifest = getattr(order, 'segment_settlement_manifest', None)
        discount = _hundredths(order.coupon_discount, LEGACY_COIN_UNITS)
        if (not manifest or not settled_at or order.settled_at != settled_at
                or paid + discount != gross or refund.created_at > settled_at):
            raise ValueError('同席提前完成平台服务费基数待核对')
        # 逐段清单会重新核对付款时的共券分摊、原本金来源和实际返款。
        with transaction.atomic():
            verify_finalized(order, manifest)
        proof = manifest.plan.get(PROOF, {})
        credit = refund.customer_transaction
        if (proof.get('payment_id'), proof.get('refund_id'), proof.get('credit_id')) != (payment.pk, refund.pk, credit.pk):
            raise ValueError('同席提前完成平台服务费基数待核对')
        return gross - _hundredths(credit.amount, credit.coin_units_per_coin)
    team_credits = {}
    if team_fee_proof_required(order, payment):
        if refunds:
            if (len(refunds) == 1 and payment.coin_units_per_coin == LEGACY_COIN_UNITS
                    and hasattr(refunds[0], 'dual_hourly_completion')):
                from .early_completion_hours import dual_hourly_fee_basis

                return dual_hourly_fee_basis(payment, settled_at, gross, refunds[0])
            if not (len(refunds) == 1 and isinstance(refunds[0].benefit_effects, dict)
                    and DUAL_PROOF in refunds[0].benefit_effects):
                team_credits = _verified_team_refund_credits(order, payment, settled_at, refunds)
        elif not verify_team_fee_settlement(order, payment, settled_at, team_period_end=team_period_end):
            raise ValueError('双陪原分账待核对')
    plan = getattr(order, 'precise_settlement', None)
    discount = discount_proof_required(order, plan, funds=funds)
    vip = not discount and vip_fee_proof_required(order, payment)
    if discount:
        from .precise_settlement import verify_plan

        if not plan or plan.discount_terms is None or plan.payment_id != payment.pk:
            raise ValueError('百分位优惠订单的原分账或返款待核对')
        if not refunds:
            if plan.finalized_at != settled_at:
                raise ValueError('百分位优惠订单的原分账时点待核对')
            verify_plan(order, plan, funds.providers if funds else list(order.providers.order_by('pk')))
    if vip and not refunds:
        verify_fee_settlement(order, payment, settled_at)
    returned = 0
    basis_key = 'ordinary_discount' if discount else 'vip_renewal' if vip else None
    for refund in refunds:
        credit = team_credits.get(refund.pk) or _primary_credit(
            refund, payment, basis_key=basis_key, settled_at=settled_at, funds=funds)
        if refund.created_at > settled_at or credit.created_at > settled_at:
            raise ValueError('原返款晚于结算')
        returned += _hundredths(credit.amount, credit.coin_units_per_coin)
    if not 0 <= returned <= paid <= gross:
        raise ValueError('原返款与原价待核对')
    return 0 if returned == paid else gross - returned


def _adjustment_facts(fee, refunds, *, funds=None):
    from .platform_service_fee_evidence import accrued_license_matches
    from .platform_service_fee import RATE_BPS, _addon_basis, _original_order_basis, fee_hundredths

    gross = fee.original_coin_hundredths
    basis = fee.net_original_coin_hundredths if fee.net_original_coin_hundredths is not None else gross
    retained = fee.fee_coin_hundredths
    payment = fee.payment
    if (fee.status != PlatformServiceFeeAccrual.Status.ACCRUED or gross is None or basis is None
            or retained is None or fee.rate_bps != RATE_BPS or fee.settled_at != fee.order.settled_at
            or not accrued_license_matches(fee)
            or fee_hundredths(basis, fee.rate_bps) != retained or payment.amount >= 0
            or payment.tx_type != Transaction.TxType.PAY or payment.status != Transaction.Status.SUCCESS
            or payment.created_at > fee.settled_at or payment.reversal_of_id
            or has_reversal(payment, funds)
            or payment.balance_after != payment.balance_before + payment.amount
            or payment.wallet.account_id != fee.order.customer_account_id):
        raise ValueError('原计提或付款凭证待核对')
    paid = _hundredths(-payment.amount, payment.coin_units_per_coin)
    if fee.addon_settlement_id:
        addon_settlement = fee.addon_settlement
        if (addon_settlement.settled_at != fee.settled_at
                or _addon_basis(addon_settlement.payment, fee.settled_at) != (gross, basis) or gross != paid):
            raise ValueError('加购原计提基数待核对')
    elif (payment.order_id != fee.order_id or paid != _hundredths(fee.order.amount, LEGACY_COIN_UNITS)
            or gross != _original_order_basis(fee.order) or hasattr(fee.order, 'points_redemption')):
        raise ValueError('主单原付款或原计提基数待核对')

    events = []
    for refund in refunds:
        addon = isinstance(refund, OrderAddonRefund)
        if addon:
            from console.payroll_refund_performance import verify_addon_refund_wallet_event
            credit = verify_addon_refund_wallet_event(refund)
        else:
            credit = _primary_credit(refund, payment, funds=funds)
        if (credit.wallet_id != payment.wallet_id or credit.created_at <= fee.settled_at
                or refund.created_at <= fee.settled_at):
            raise ValueError('原退款金额或结算次序待核对')
        events.append((credit.created_at, credit.pk, refund.pk, credit))

    returned = gross - basis
    facts = {}
    for at, _, refund_id, credit in sorted(events):
        returned += _hundredths(credit.amount, credit.coin_units_per_coin)
        if returned > paid or returned > gross:
            raise ValueError('累计原返款超过实付或原价待核对')
        net = 0 if returned == paid else gross - returned
        next_fee = fee_hundredths(net, fee.rate_bps)
        facts[refund_id] = {'refund_transaction_id': credit.pk, 'refunded_at': at,
            'refund_month': timezone.localdate(at, timezone.get_default_timezone()).replace(day=1),
            'net_original_coin_hundredths': net, 'retained_fee_coin_hundredths': next_fee,
            'reversed_fee_coin_hundredths': retained - next_fee}
        retained = next_fee
    return facts


def _verified_history(fee, *, pending_refund_id=None, cutoff=None, funds=None):
    rows_query = fee.reversals.all()
    if fee.addon_settlement_id:
        source = 'addon_refund'
        funds = None
        addon = fee.addon_settlement.payment
        if addon.buyer_transaction_id != fee.payment_id or addon.intent.order_id != fee.order_id:
            raise ValueError('加购退款与原计提付款不符')
        refunds = addon.refund_records.exclude(
            buyer_transaction__created_at__lte=fee.settled_at, created_at__lte=fee.settled_at
        ).select_related('buyer_transaction', 'proposal', 'payment')
        if cutoff is not None:
            refunds = refunds.filter(Q(buyer_transaction__created_at__lt=cutoff)
                | Q(buyer_transaction__isnull=True, created_at__lt=cutoff))
        refunds = list(refunds)
    else:
        source = 'order_refund'
        funds = funds or OrderFunds(fee.order)
        if funds.order is not fee.order:
            raise ValueError('退款凭证与本单不符')
        refunds = funds.refunds
        if cutoff is not None:
            refunds = [r for r in refunds if (r.customer_transaction.created_at if r.customer_transaction_id
                                             else r.created_at) < cutoff]
        actual = {tx.pk for tx in funds.refund_credits if cutoff is None or tx.created_at < cutoff}
        linked_credits = {refund.pk: main_refund_credit_link(refund) for refund in refunds}
        if any(credit is None for credit in linked_credits.values()) or actual != {
                credit.pk for credit in linked_credits.values()}:
            raise ValueError('主单实退流水与原退款凭证不完整')
        # 明细和月报已核实原计提。写入在本次退款落账后独立重验，不能复用试算结果。
        if pending_refund_id is not None:
            from .platform_service_fee_evidence import accrued_amount
            if accrued_amount(fee, funds=funds) is None:
                raise ValueError('结算前实退与计提基数不符')
        refunds = [r for r in refunds if r.created_at > fee.settled_at
                   or linked_credits[r.pk].created_at > fee.settled_at]
    if cutoff is not None:
        credit = 'order_refund__customer_transaction' if source == 'order_refund' else 'addon_refund__buyer_transaction'
        rows_query = rows_query.filter(Q(**{credit + '__created_at__lt': cutoff})
            | Q(**{credit + '__isnull': True, source + '__created_at__lt': cutoff}) | Q(refunded_at__lt=cutoff))
    rows = list(rows_query)
    if not refunds and not rows:
        return {}, True
    facts = _adjustment_facts(fee, refunds, funds=funds)
    recorded = {
        getattr(row, f'{source}_id'): {key: getattr(row, key) for key in event}
        for row in rows
        if (event := facts.get(getattr(row, f'{source}_id'))) and not row.review_reason
    }
    expected = {refund_id: event for refund_id, event in facts.items() if refund_id != pending_refund_id}
    return facts, len(recorded) == len(rows) and recorded == expected


def record_after_refund(refund):
    """Called after real asset posting under the order and money locks."""
    if refund._state.db != current_database():
        return
    scope = PlatformServiceFeeAccrual.objects.select_for_update().filter(order_id=refund.order_id)
    if isinstance(refund, OrderAddonRefund):
        scope = scope.filter(addon_settlement__payment_id=refund.payment_id)
        source, credit = 'addon_refund', refund.buyer_transaction
    else:
        scope = scope.filter(addon_settlement__isnull=True, payment__order_id=refund.order_id)
        source, credit = 'order_refund', refund.customer_transaction
    fee = scope.first()
    if fee is None or (fee.addon_settlement_id and credit and credit.created_at <= fee.settled_at
                       and refund.created_at <= fee.settled_at):
        return
    identity = {f'{source}_id': refund.pk}
    if PlatformServiceFeeReversal.objects.filter(**identity).exists():
        return
    try:
        facts, complete = _verified_history(fee, pending_refund_id=refund.pk)
        details = facts.get(refund.pk) if complete else None
    except (SettlementError, ValidationError, ValueError):
        details = None
    PlatformServiceFeeReversal.objects.create(accrual=fee, **identity,
        **(details or {'review_reason': 'REFUND_EVIDENCE_UNVERIFIED'}))


def fee_after_refunds(fee, *, funds=None):
    from .platform_service_fee_evidence import accrued_amount

    if fee.card_payment_id:
        amount = accrued_amount(fee)
        return amount, None if amount is not None else fee.review_reason or 'CARD_EVIDENCE_UNVERIFIED'
    if (not fee.addon_settlement_id and fee.status == PlatformServiceFeeAccrual.Status.NOT_DUE
            and fee.payment.order_id is None):
        # A fully refunded addon has no payout row. The order detail verifies
        # the original addon payment and zero net basis together.
        return 0, None
    if not fee.addon_settlement_id and hasattr(fee.order, 'points_redemption'):
        from .platform_service_fee_points import fee_for_settled_points
        return fee_for_settled_points(fee)
    if fee.status == PlatformServiceFeeAccrual.Status.REVIEW:
        return None, fee.review_reason or None

    if funds is None and not fee.addon_settlement_id and not fee.cancellation_refund_id:
        funds = OrderFunds(fee.order)
    try:
        original_fee = accrued_amount(fee, funds=funds)
    except RefundLedgerError:
        return None, 'REFUND_EVIDENCE_UNVERIFIED'
    except (SettlementError, ValidationError, ValueError):
        # The original net basis can itself depend on refunds posted before settlement.
        if fee.cancellation_refund_id or (
            not fee.addon_settlement_id and fee.order.refund_records.filter(
                Q(created_at__lte=fee.settled_at) | Q(customer_transaction__created_at__lte=fee.settled_at)
            ).exists()
        ):
            return None, 'REFUND_EVIDENCE_UNVERIFIED'
        return None, 'ACCRUAL_EVIDENCE_UNVERIFIED'
    if original_fee is None:
        return None, 'ACCRUAL_EVIDENCE_UNVERIFIED'
    if fee.cancellation_refund_id:
        return original_fee, None
    try:
        facts, complete = _verified_history(fee, funds=funds)
    except (SettlementError, ValidationError, ValueError):
        return None, 'REFUND_EVIDENCE_UNVERIFIED'
    if not complete:
        return None, 'REFUND_EVIDENCE_UNVERIFIED'
    if facts:
        return next(reversed(facts.values()))['retained_fee_coin_hundredths'], None
    return fee.fee_coin_hundredths, fee.review_reason or None
