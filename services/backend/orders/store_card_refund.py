"""First agreed partial refund against the original single-provider card debit."""
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.store_card_bank import require_no_bank_reversal_on_card
from wallet.store_card_models import BossCard
from wallet.store_card_payment import (
    lock_existing_order_card, return_locked_order_principal, verified_original_card_payment, verify_card_balance,
)
from wallet.settlement_clocks import sample

from .models import NegotiationExecution, NegotiationExecutionShare, NegotiationProposal, OrderRefund
from .settlement import SettlementError, compute_split


def _basis(order, scope, amount, *, posting=False, historical=False, lock=True):
    from .direct_payment_models import DirectPaymentIntent
    from .models import OrderOriginalShareTransfer, OrderPlatformSubsidy
    from .service_settlement import verify_legacy_service_reports
    from .services import missing_report_evidence

    if (order.status != order.Status.COMPLETED
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL
            or not order.in_service_at or not order.completed_at or order.in_service_at > order.completed_at
            or order.required_provider_count != 1 or scope != [order.provider_account_id]
            or not order.provider_account_id or not order.provider_id or not 0 < order.amount <= order.original_amount
            or not 0 < amount < order.amount or amount % LEGACY_COIN_UNITS
            or order.commission_type != 'PERCENT' or order.commission_fixed or order.commission_rate is None
            or not 0 <= order.commission_rate <= 100
            or order.source_order_id or order.is_gift_snapshot
            or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or order.funding_terms is not None or order.funding_allocations.exists()
            or order.addon_intents.filter(payment__isnull=False).exists()
            or order.prestart_handoffs.exists() or order.status_logs.filter(action='TRANSFER').exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or DirectPaymentIntent.objects.filter(order=order).exists()):
        raise ValidationError('仅支持已完成的同店单陪原卡首笔部分退款')
    if not historical and (order.payment_status != order.PaymentStatus.PAID or order.settled_at
            or order.consumption_confirmed_at or order.funding_benefits_resolved_at
            or order.refund_records.exists() or order.transactions.exists()):
        raise ValidationError('店存卡订单已有退款、收益或权益记录，请核对')
    try:
        if posting:
            payment, card = lock_existing_order_card(order)
        else:
            payment = verified_original_card_payment(order)
            card = payment.card
            if not historical:
                require_no_bank_reversal_on_card(card.pk)
                verify_card_balance(card, order.business_cycle)
        if not historical and card.status != BossCard.Status.ACTIVE:
            raise ValueError('原卡状态待核对')
        split = compute_split(order.original_amount, order.commission_rate)
        result = payment.request.response['data']
        original_provider = result.get('provider')
        if (not isinstance(original_provider, dict)
                or (original_provider.get('id'), original_provider.get('account_id')) != (
                    order.provider_id, order.provider_account_id)
                or (result.get('commission_type'), result.get('commission_rate'), result.get('expected_income')) != (
                    'PERCENT', order.commission_rate, order.provider_income)
                or order.provider_income != split.provider_income
                or order.shop_income < 0 or order.shop_income != order.amount - split.provider_income):
            raise ValueError('店存卡原分账待核对')
        assignments = order.providers.order_by('pk')
        provider_reports = order.provider_reports.order_by('pk')
        if lock:
            assignments = assignments.select_for_update()
            provider_reports = provider_reports.select_for_update()
        rows = list(assignments[:2])
        reports = list(provider_reports[:2])
        if len(rows) != 1 or len(reports) != 1:
            raise ValueError('店存卡订单缺少唯一履约份额和报单')
        row, report = rows[0], reports[0]
        if (row.released_at or (not historical and row.settled_at)
                or (row.provider_id, row.provider_account_id, row.settlement_base, row.provider_income,
                    row.commission_type, row.commission_rate, row.commission_fixed) != (
                    order.provider_id, order.provider_account_id, order.amount, order.provider_income,
                    'PERCENT', order.commission_rate, 0)
                or (report.provider_id, report.provider_account_id, report.amount, report.payout_amount,
                    report.commission_rate) != (row.provider_id, row.provider_account_id, row.settlement_base,
                                                row.provider_income, row.commission_rate)
                or report.status != 'APPROVED' or not report.submitted_at or not report.audited_at
                or not report.auditor_id or not report.auditor_account_id
                or not order.completed_at <= report.submitted_at <= report.audited_at
                or missing_report_evidence(report)):
            raise ValueError('店存卡订单的原陪玩、待结收益或报单待核对')
        if not historical:
            verify_legacy_service_reports(order, sample(), require_approved=True)
        if amount > row.provider_income:
            raise ValueError('退款须由本人本单待结收益足额承担')
    except (ValueError, SettlementError) as exc:
        raise ValidationError(str(exc)) from exc

    term = {'account_id': row.provider_account_id, 'original_income_units': row.provider_income,
            'burden_units': amount, 'retained_units': row.provider_income - amount, 'additional_units': 0}
    allocation = {'key': f'provider:{row.pk}', 'role': 'PROVIDER', 'account_id': row.provider_account_id,
                  'user_id': row.provider_id, 'share_id': row.pk, 'entitlement': row.provider_income,
                  'amount': amount, 'retained': term['retained_units'], 'settled': False}
    return payment, card, row, term, allocation


def preview(order, scope, amount):
    _, _, _, term, _ = _basis(order, scope, amount)
    return {'refund_units': amount, 'provider_terms': [term], 'rounding_to_store_units': 0}


def post_locked(order, case, proposal_id, *, operator, legacy_operator, request_id):
    from .negotiation_execution import _allocation_hash
    from .negotiation_proposals import _decisions, _scope, _verified
    from .refunds import current_refund_staff, request_fingerprint

    proposal = NegotiationProposal.objects.select_for_update().filter(case=case).order_by('-version').first()
    if not proposal or proposal.pk != proposal_id or proposal.status != 'ACCEPTED':
        raise ValidationError('仅可执行双方已确认的最新协商方案')
    operator = current_refund_staff(operator)
    _verified(case, proposal)
    _decisions(case, proposal, lock=True)
    scope = _scope(order, case)
    payment, card, row, term, allocation = _basis(order, scope, proposal.refund_units, posting=True)
    _verify_proposal(order, proposal, term)

    refund = OrderRefund.objects.create(order=order, amount=proposal.refund_units, reason=proposal.explanation,
        operator=legacy_operator, operator_account=operator, client_request_id=request_id,
        request_fingerprint=request_fingerprint(proposal.refund_units, proposal.explanation,
                                               {'proposal_id': proposal.pk, 'terms_hash': proposal.terms_hash}),
        negotiated_allocation=[allocation], benefit_effects={'negotiation_execution_version': 1})
    returned = return_locked_order_principal(refund, payment, card, partial=True)
    execution = NegotiationExecution.objects.create(proposal=proposal, refund=refund, store_card_return=returned,
        operator=operator, terms_hash=proposal.terms_hash, allocation_hash=_allocation_hash([allocation]),
        accepted_at=proposal.accepted_at)
    NegotiationExecutionShare.objects.create(execution=execution, assignment=row, account_id=row.provider_account_id,
        original_income=row.provider_income, burden=refund.amount, pending_deduction=refund.amount,
        wallet_deduction=0, deposit_deduction=0, retained_income=term['retained_units'],
        coin_units_per_coin=LEGACY_COIN_UNITS)
    order.payment_status = order.PaymentStatus.PARTIALLY_REFUNDED
    order.refunded_at = timezone.now()
    order.save(update_fields=['payment_status', 'refunded_at', 'updated_at'])
    return execution


def _verify_proposal(order, proposal, term):
    case = proposal.case
    if (proposal.affected_accounts != [term['account_id']] or proposal.provider_terms != [term]
            or case.account_id != order.customer_account_id or case.addon_payment_id
            or case.affected_provider_account_ids != proposal.affected_accounts
            or proposal.affected_segment_ids is not None or case.affected_segment_ids is not None
            or proposal.precise_basis is not None or proposal.api_coin_units_per_coin is not None
            or proposal.ordinary_segment_pending_plan is not None or proposal.ordinary_paid_settlement_snapshot is not None
            or not order.in_service_at <= proposal.case_opened_at <= order.completed_at <= proposal.accepted_at):
        raise ValidationError('原卡退款方案与原履约记录不一致')


def verify_execution(execution, *, lock=True):
    from .negotiation_execution import _allocation_hash, verify_execution_request
    from .negotiation_proposals import _decisions, _verified

    verify_execution_request(execution)
    proposal, refund, returned = execution.proposal, execution.refund, execution.store_card_return
    case = proposal.case
    order = case.order
    _verified(case, proposal, allow_points=lock)
    _decisions(case, proposal, lock=lock)
    payment, _, row, term, allocation = _basis(order, proposal.affected_accounts, refund.amount,
                                             historical=True, lock=lock)
    _verify_proposal(order, proposal, term)
    if (execution.customer_transaction_id or execution.zero_order_id or execution.zero_request_id
            or refund.customer_transaction_id or refund.recovered_amount or execution.rounding_to_store_units
            or order.payment_status != order.PaymentStatus.PARTIALLY_REFUNDED or not order.refunded_at
            or order.refunded_at < execution.accepted_at or order.refund_records.exclude(pk=refund.pk).exists()
            or order.transactions.filter(tx_type='REFUND').exists()
            or (returned.payment_id, returned.refund_id) != (payment.pk, refund.pk)
            or returned.returned_hundredths != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or returned.principal_before_hundredths + returned.returned_hundredths != returned.principal_after_hundredths
            or refund.negotiated_allocation != [allocation]
            or execution.allocation_hash != _allocation_hash([allocation])):
        raise ValidationError('协商执行与原卡返款凭证不一致')
    shares = list(execution.shares.select_for_update() if lock else execution.shares.all())
    if len(shares) != 1:
        raise ValidationError('原卡退款缺少陪玩承担凭证')
    share = shares[0]
    if ((share.assignment_id, share.account_id, share.original_income, share.burden, share.pending_deduction,
         share.retained_income, share.coin_units_per_coin) != (
         row.pk, row.provider_account_id, row.provider_income, refund.amount, refund.amount,
         term['retained_units'], LEGACY_COIN_UNITS)
            or share.wallet_deduction or share.deposit_deduction or share.wallet_transaction_id or share.deposit_deficit_id):
        raise ValidationError('原卡退款的本人待结承担凭证待核对')
    return shares
