"""Tenant-local, independently retryable settlement of transferred service shares."""
from contextlib import contextmanager
from dataclasses import asdict

from django.conf import settings
from django.db.models import F, Q, Sum
from rest_framework.exceptions import ValidationError
from stores.db import transaction

from common.canonical_json import digest
from identifiers.services import batch_entity_numbers
from .ordinary_transfer_end_scope import has_transfer_refund
from .models import OrderSegmentPersonSettlement, OrderSegmentSettlementManifest, RefundRecoveryLine
from .segment_settlement_plan import SettlementEvents, build_segment_settlement_plan
from .settlement import SettlementError
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.settlement_clocks import (clock_scope, receipt, record, require_clock,
                                      validate_receipt, verify as verify_clock)
from .verification_cache import with_verification_scope


def enabled(order=None):
    from .segment_reports import enabled as reports_enabled
    from .principal_segments import enabled_for_order
    return bool(getattr(settings, 'SEGMENT_SETTLEMENT_ENABLED', False)
                and (reports_enabled() or (order is not None and enabled_for_order(order))))


def completion_transfer_testing_enabled(order=None):
    """Limit COMPLETION transfer settlement to the disposable integration path."""
    if not (getattr(settings, 'ORDINARY_COMPLETION_TRANSFER_INTERNAL_TESTING', False)
            and getattr(settings, 'SERVICE_ORDINARY_TRANSFER_FUNDING_TESTING', False)
            and enabled(order)):
        return False
    from .points_checkout import require_isolated_checkout
    from rest_framework.exceptions import ValidationError
    try:
        require_isolated_checkout(allow_default_principal=True, existing_order=order)
    except ValidationError:
        return False
    return True


def completion_transfer_order_eligible(order):
    """The first isolated slice accepts only an unrefunded principal-only service."""
    if (not completion_transfer_testing_enabled(order) or order.is_gift_snapshot or order.source_order_id
            or order.addon_intents.exists() or order.refund_records.exists()):
        return False
    from .points_service_payment import needs_integrated_processing
    if needs_integrated_processing(order):
        return False
    sources = list(order.funding_allocations.values_list('kind', 'amount', 'refunded_amount'))
    return bool(sources and sum(amount for _, amount, _ in sources) == order.amount
                and all(kind == 'PREPAID' and not refunded for kind, _, refunded in sources))


def protection_enabled():
    # Fail closed even if an operator disables a prerequisite but forgets to
    # turn off this flag: previously posted receipts must remain protected.
    return bool(getattr(settings, 'SEGMENT_SETTLEMENT_ENABLED', False)
                or getattr(settings, 'SEGMENT_SETTLEMENT_ENFORCE_ENABLED', False))


def reject_legacy_refund(order):
    """New credited shares cannot be interpreted using the old split ledger."""
    from .models import OrderOriginalShareTransfer, OrderPlatformSubsidy
    if (OrderPlatformSubsidy.objects.filter(order=order).exists()
            and (OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
                 or OrderSegmentSettlementManifest.objects.filter(order=order).exists())):
        from .refunds import RefundError
        raise RefundError('安全箱逐段退款与补贴核算待核对', code='SEGMENT_SETTLEMENT_REFUND_REVIEW')
    if not protection_enabled():
        return
    captured_service = OrderOriginalShareTransfer.objects.filter(
        previous_segment__attribution__order=order,
        previous_segment__attribution__financial_coverage__isnull=False,
        previous_segment__started_at__isnull=False).exists()
    if captured_service or OrderSegmentSettlementManifest.objects.filter(order=order).exists():
        from .refunds import RefundError
        raise RefundError('本单逐段退款分摊及资金处理待核对', code='SEGMENT_SETTLEMENT_REFUND_REVIEW')


def _terms(order, plan, *, points_funding=None, ordinary_transfer_funding=None, sa08_refund=None):
    terms = {'deal_amount': plan.deal_amount, 'segments': [asdict(row) for row in plan.segments],
        'people': [{'account_id':p.account_id, 'segment_ids':list(p.segment_ids), 'income':p.income} for p in plan.persons],
        'inviter_income':plan.inviter_income, 'store_income':plan.store_income,
        'fixed_fee_shortfall':plan.fixed_fee_shortfall, 'buyer_account_id':order.customer_account_id,
        'inviter_account_id':order.inviter_account_id, 'inviter_id':order.inviter_id,
        'inviter_rate':order.inviter_commission_rate_snapshot, 'deposit_percent':order.service_deposit_percent,
        'aftersale_hours':order.service_aftersale_hours, 'freeze_hours':order.service_freeze_hours,
        'completed_at':order.completed_at.isoformat() if order.completed_at else None}
    if sa08_refund is not None:
        from .dual_hourly_transfer_refund import PROOF

        terms[PROOF] = {'refund_id': sa08_refund.pk, 'credit_id': sa08_refund.customer_transaction_id,
                        'net_principal': plan.deal_amount - sa08_refund.amount,
                        **sa08_refund.benefit_effects[PROOF]}
    if plan.native_wallet_transfer:
        terms['native_wallet_transfer'] = plan.native_wallet_transfer
    if points_funding is not None:
        terms['points_funding'] = points_funding
        if 'third_addon_rounding' in points_funding:
            terms['points_addon_rounding'] = [
                {'refund_id': refund_id, 'amount': amount}
                for refund_id, amount in points_funding['third_addon_rounding']]
        from .models import PointsNegotiationPosting
        postings = list(PointsNegotiationPosting.objects.filter(
            points_refund__redemption__order=order).order_by('created_at', 'pk'))
        if postings:
            terms['points_refund_rounding'] = [
                {'posting_id': posting.pk, 'amount': posting.rounding_to_store_units}
                for posting in postings]
    if ordinary_transfer_funding is not None:
        terms['ordinary_transfer_funding'] = ordinary_transfer_funding
        from django.db.models import Q
        from .models import NegotiationExecution
        execution = NegotiationExecution.objects.filter(Q(refund__order=order) | Q(zero_order=order),
            termination_processed_at__isnull=False).order_by('pk').first()
        if not execution:
            raise SettlementError('转单退款执行凭证缺失')
        terms['ordinary_transfer_rounding'] = execution.rounding_to_store_units
        if 'addon_rounding' in ordinary_transfer_funding:
            terms['ordinary_addon_rounding'] = [
                {'refund_id': refund_id, 'amount': amount}
                for refund_id, amount in ordinary_transfer_funding.get('addon_rounding', [])]
        if (ordinary_transfer_funding.get('followup_round_id')
                or ordinary_transfer_funding.get('post_refund_revision_id')):
            from .models import OrdinaryTransferFollowupRound
            terms['ordinary_followup_rounding'] = [
                {'round_id': row.pk, 'amount': row.execution.rounding_to_store_units}
                for row in OrdinaryTransferFollowupRound.objects.filter(order=order, execution__isnull=False)
                    .select_related('execution').order_by('sequence', 'pk')]
    return terms


def _deduct_addon_refunds(plan, combined):
    """Keep earned segment evidence, but pay each person their unpaid net."""
    if not combined or not combined.main_deductions:
        return plan
    from dataclasses import replace
    deductions = dict(combined.main_deductions)
    if not set(deductions).issubset({person.account_id for person in plan.persons}):
        raise SettlementError('加购退款承担人不属于主单履约人员')
    people = []
    for person in plan.persons:
        amount = deductions.get(person.account_id, 0)
        if amount > person.income:
            raise SettlementError('加购退款扣减超过本人主单收益')
        people.append(replace(person, income=person.income - amount))
    return replace(plan, persons=tuple(people))


def _points_transfer_terms(order, *, manifest=False):
    """Prove the full shared funding before any individual is credited."""
    from .points_transfer_refund_access import permits, verification_scope
    from contextlib import nullcontext

    from .points_receipt_usage import refund_ids
    count = len(refund_ids(order))
    if count >= 3:
        if not any(permits(order, phase=phase) for phase in ('refund', 'settlement')):
            raise SettlementError('多轮退款逐段结算尚未开放')
        from .points_round_settlement_plan import prepare_locked
        plan, terms = prepare_locked(order.pk, allow_finalized=bool(order.settled_at))
    else:
        with verification_scope(order) if count and permits(order, phase='settlement') else nullcontext():
            if count < 2:
                plan, funding = _points_initial_terms(order, refunded=bool(count))
                if not manifest or funding is None:
                    return plan, funding
                return plan, _terms(order, plan, points_funding=funding)
            if not (any(permits(order, phase=phase) for phase in ('refund', 'settlement'))
                    or getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_SETTLEMENT_TESTING', False)):
                raise SettlementError('转单追加退款后的逐人结算尚未开放')
            from .points_transfer_followup_settlement import prepare_locked
            plan, terms, _ = prepare_locked(order.pk, allow_recorded=True, allow_finalized=bool(order.settled_at),
                                             allow_pending=True)
    return plan, terms if manifest or terms is None else terms['points_funding']


def refunded_points_terms(plan, funding, allocations, addons, *, error):
    """逐笔到账净额须覆盖补资，资金来源须等于所有履约段、推荐和门店收益。"""
    allocated = sum(row['amount'] for row in allocations)
    if allocated != funding.required_units:
        raise SettlementError(error)
    SettlementEvents(funding.net_principal_units, funding.collected_units, funding.planned_provider_external_units,
                     allocated).verify(plan, addons.get('addons', ()), error=error)
    calculation = asdict(funding)
    for key in ('allocated_units', 'release_units', 'remaining_units'):
        calculation.pop(key)
    calculation['additional_store_funding_units'] = funding.required_units
    return {'calculation': calculation, 'allocations': allocations, **addons}


def _points_initial_terms(order, *, refunded):
    from .points_funding_plan import PointsFundingPlanError
    from .points_funding_evidence import VerifiedTransferFunding, VerifiedTransferredRefundFunding, verify_order_funding
    if refunded:
        from .models import PointsNegotiationPosting
        from .points_transfer_refunded_plan import build_refunded_plan
        try:
            verified = verify_order_funding(order.pk, allow_finalized=True, include_net_allocations=True)
            if not isinstance(verified, VerifiedTransferredRefundFunding):
                raise SettlementError('转单退款后的逐笔补资凭证缺失')
            basis = verified.basis
            plan, funding = build_refunded_plan(order, basis=basis)
        except (PointsFundingPlanError, ValidationError, PointsNegotiationPosting.DoesNotExist) as exc:
            raise SettlementError('转单退款后的补资或收益凭证待核对') from exc
        if not verified.fully_funded:
            return plan, None
        posting = basis.posting
        from .points_transfer_wallet_refund import MARKER as TRANSFER_WALLET_REFUND
        if TRANSFER_WALLET_REFUND in (posting.points_refund.refund.benefit_effects or {}):
            from .points_transfer_refunded_plan import with_net_segment_income
            plan = with_net_segment_income(plan, posting)
        addons = {}
        if basis.addon_history:
            from .points_transfer_paid_addons import settlement_addons_locked
            addons = settlement_addons_locked(order, plan, basis.addon_history, [posting], boundary=basis.addon_boundary)
        items = [{'id': allocation_id, 'receipt_id': receipt_id, 'amount': amount}
                 for allocation_id, receipt_id, amount in verified.net_allocations]
        error = '转单退款后的补资与收益不守恒'
        if verified.required != funding.required_units or verified.allocated != funding.required_units:
            raise SettlementError(error)
        terms = refunded_points_terms(plan, funding, items, addons, error=error)
        terms['refund_posting_id'] = posting.pk
        return plan, terms
    try:
        verified = verify_order_funding(order.pk, allow_finalized=True, include_net_allocations=True)
        if not isinstance(verified, VerifiedTransferFunding):
            raise SettlementError('积分转单逐笔补资凭证缺失')
        calculated = verified.transfer
        from .addon_settlement import combined_terms
        combined = combined_terms(order, verified.combined or calculated.funding)
        if combined:
            from .points_transfer_refund_access import permits as transfer_permits
            if not (transfer_permits(order, phase='settlement')
                    or getattr(settings, 'SERVICE_POINTS_TRANSFER_ADDON_SETTLEMENT_TESTING', False)):
                raise SettlementError('积分转单加购结算尚未开放')
            from .models import OrderAddonSettlement
            if OrderAddonSettlement.objects.filter(payment_id__in=combined.addon_payment_ids).exists():
                raise SettlementError('加购已有其他结算记录，请核对')
    except (PointsFundingPlanError, ValidationError) as exc:
        raise SettlementError(str(exc)) from exc
    if not verified.fully_funded:
        return calculated.segments, None
    funding = calculated.funding
    uses = [{'id': allocation_id, 'receipt_id': receipt_id, 'amount': amount}
            for allocation_id, receipt_id, amount in verified.net_allocations]
    from .compensation import collected
    covered = collected(order, funding.compensation_units)
    if combined:
        parts = [asdict(part) for part in combined.addon_parts]
        from .models import OrderAddonRefund, OrderAddonRefundEarningDeduction
        handover_refunds = OrderAddonRefund.objects.filter(order=order,
            payment__handovers__status='ACCEPTED').distinct().select_related('payment', 'proposal')
        refund_payments = {refund.payment_id: (refund, refund.payment) for refund in handover_refunds}
        cross_deductions = OrderAddonRefundEarningDeduction.objects.filter(refund__in=handover_refunds,
            payment__intent__order=order, payment__handovers__status='ACCEPTED').exclude(payment_id=F('refund__payment_id'))
        for deduction in cross_deductions.select_related('refund__order', 'payment__intent').order_by('pk').distinct():
            refund_payments.setdefault(deduction.payment_id, (deduction.refund, deduction.payment))
        for addon_refund, payment in refund_payments.values():
            from .points_addon_handover_refund_facts import settlement_parts
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                verified_parts = settlement_parts(addon_refund, payment=payment)
            except (DjangoValidationError, ValidationError) as exc:
                raise SettlementError('接替后加购退款逐段收益待核对') from exc
            expected = {(row['segment_id'], row['provider_account_id']): row['provider_income_units']
                        for row in verified_parts if row['provider_income_units']}
            actual = {(row['segment_id'], row['provider_account_id']): row['provider_income_units']
                      for row in parts if row['payment_id'] == payment.pk
                      and row['provider_income_units']}
            if expected != actual:
                raise SettlementError('接替后加购退款与结算分段不一致')
        return _funded_shares(calculated.segments, funding, combined, parts, covered, verified, uses, points=True)
    terms = {'calculation': asdict(funding), 'allocations': uses}
    if (verified.required != funding.additional_store_funding_units
            or verified.allocated != sum(item['amount'] for item in uses)
            or funding.principal_units + covered + verified.allocated != funding.provider_income_units
                + funding.inviter_income_units + funding.store_income_units):
        raise SettlementError('积分订单补资与收益不守恒')
    return calculated.segments, terms


def _ordinary_transfer_terms(order, *, addon_refund_proposal_id=None):
    """Reserve the whole ordinary transfer before releasing any participant."""
    from .points_funding_evidence import VerifiedOrderFundingWithAllocations, verify_order_funding, verified_order_allocations_locked
    from .points_funding_plan import PointsFundingPlanError
    from .service_funding_plan import plan_verified_ordinary_order
    from rest_framework.exceptions import ValidationError

    try:
        funding = plan_verified_ordinary_order(order.pk, allow_finalized=bool(order.settled_at))
        from .addon_settlement import combined_terms
        combined = combined_terms(order, funding)
        if combined:
            from .models import OrderAddonSettlement
            if OrderAddonSettlement.objects.filter(payment_id__in=combined.addon_payment_ids).exists():
                raise SettlementError('加购已有其他结算记录，请核对')
        verified = verify_order_funding(order.pk, allow_finalized=bool(order.settled_at), include_net_allocations=True,
                                        ordinary_addon_refund_proposal_id=addon_refund_proposal_id)
        if isinstance(verified, VerifiedOrderFundingWithAllocations):
            if verified.transfer_released:
                raise SettlementError('普通转单补资与收益不守恒')
            net = verified.net_allocations
        else:
            from .addon_funding_release import addon_release_totals
            allocations = verified_order_allocations_locked(order, ordinary_addon_refund_proposal_id=addon_refund_proposal_id)
            released = addon_release_totals(allocations)
            net = [(row.pk, row.receipt_id, row.amount - released.get(row.pk, 0)) for row in allocations]
    except (PointsFundingPlanError, ValidationError) as exc:
        raise SettlementError('普通转单资金凭证待核对') from exc
    plan = build_segment_settlement_plan(order, allow_recorded=True)
    addon_parts = [asdict(part) for part in combined.addon_parts] if combined else []
    from .compensation import collected
    uses = [{'id': pk, 'receipt_id': receipt_id, 'amount': amount} for pk, receipt_id, amount in net if amount > 0]
    return _funded_shares(plan, funding, combined, addon_parts, collected(order, funding.compensation_units),
                          verified, uses, points=False)


def _funded_shares(plan, funding, combined, addon_parts, covered, verified, uses, *, points):
    from dataclasses import replace

    eligible_segments = {(segment_id, person.account_id) for person in plan.persons for segment_id in person.segment_ids}
    if any((part['segment_id'], part['provider_account_id']) not in eligible_segments for part in addon_parts):
        raise SettlementError('加购收益不属于可结算的履约段')
    inviter = funding.inviter_income_units + (combined.addon_inviter_income_units if combined else 0)
    store = combined.store_income_units if combined else funding.store_income_units
    principal = funding.principal_units + (combined.addon_principal_units if combined else 0)
    covered += combined.addon_collected_units if combined else 0
    recovery = combined.addon_provider_recovery_units if combined else 0
    required = combined.additional_store_funding_units if combined else funding.additional_store_funding_units
    plan = replace(_deduct_addon_refunds(plan, combined), inviter_income=inviter, store_income=store)
    if not verified.fully_funded:
        return plan, None
    error = '积分转单及加购补资与收益不守恒' if points else '普通转单补资与收益不守恒'
    if (any(row['amount'] < 0 for row in uses) or verified.required != required
            or verified.allocated != sum(row['amount'] for row in uses)):
        raise SettlementError(error)
    SettlementEvents(principal, covered, recovery, verified.allocated).verify(plan, addon_parts, error=error)
    calculation = asdict(funding)
    calculation.update(additional_store_funding_units=required, addon_provider_recovery_units=recovery)
    if points:
        calculation['addon_principal_units'] = combined.addon_principal_units
    else:
        calculation['principal_units'] = principal
        if covered:
            calculation['collected_units'] = covered
    addon_totals = ({'paid_units': combined.addon_paid_units, 'principal_units': combined.addon_principal_units,
                     'gift_units': combined.addon_gift_units, 'compensation_units': combined.addon_compensation_units,
                     'provider_units': combined.addon_provider_income_units, 'inviter_units': combined.addon_inviter_income_units,
                     'recovery_units': combined.addon_provider_recovery_units,
                **({'collected_units': combined.addon_collected_units} if combined.addon_collected_units else {})}
                    if combined else {})
    from .models import OrderAddonRefund
    refund_ids = list(OrderAddonRefund.objects.filter(payment_id__in=combined.addon_payment_ids)
                      .order_by('pk').values_list('pk', flat=True)) if combined else []
    return plan, {'calculation': calculation, 'allocations': uses, 'addons': addon_parts,
                  'addon_totals': addon_totals, 'addon_refund_ids': refund_ids,
                  'main_deductions': [list(item) for item in combined.main_deductions] if combined else []}


def _hash(terms):
    return digest(terms)


def _addon_contribution(terms):
    addon = terms.get('points_funding', {}).get('addon_totals', {})
    if not addon:
        history = terms.get('ordinary_transfer_funding', {}).get('addon_history', [])
        addon = {key: sum(row.get(key, 0) for row in history)
                 for key in ('principal_units', 'collected_units', 'recovery_units', 'provider_units', 'inviter_units')}
    return max(0, addon.get('principal_units', 0) + addon.get('collected_units', 0) + addon.get('recovery_units', 0)
               - addon.get('provider_units', 0) - addon.get('inviter_units', 0))


def report_version_evidence(row, submission, *, clock=None):
    if not submission:
        raise SettlementError('本人已审核的报单版本缺失')
    clock = require_clock(clock)
    order = row.segment.attribution.order
    verify_clock(order, 'SUBMISSION', submission.pk, 'SUBMIT', submission.submitted_at, clock)
    verify_clock(order, 'SUBMISSION', submission.pk, 'REVIEW', submission.reviewed_at, clock)
    return _report_evidence(row, submission)


def _report_evidence(row, submission):
    if (row.status != 'APPROVED' or not submission.submitted_at or not submission.reviewed_at
            or not submission.reviewer_id or submission.entry_image.name != row.segment.entry_image.name
            or submission.completion_image.name != row.segment.completion_image.name):
        raise SettlementError('本人已审核的报单版本缺失')
    evidence = [submission.entry_image.name, submission.completion_image.name,
                *(item.image.name for item in sorted(submission.result_images.all(), key=lambda item: item.pk))]
    return {
        'segment_id': row.segment_id, 'version': row.version,
        'submitted_at': submission.submitted_at.isoformat(), 'reviewed_at': submission.reviewed_at.isoformat(),
        'reviewer_id': submission.reviewer_id, 'evidence_hash': _hash(evidence),
    }


def _reports_by_segment(ids, clock, *, order_id=None):
    from wallet.models import SettlementClockEvidence
    from wallet.settlement_clocks import verify_observation
    from .segment_settlement_plan import approved_report_submissions

    if not ids:
        return {}
    submissions = approved_report_submissions(ids, evidence=True)
    if order_id is None and submissions:
        order_id = next(iter(submissions.values())).report.segment.attribution.order_id
    if len(submissions) != len(ids) or any(
            row.report.segment.attribution.order_id != order_id for row in submissions.values()):
        raise SettlementError('本人报单版本缺失')
    clocks = {(row.subject_id, row.operation): row for row in SettlementClockEvidence.objects.filter(
        order_id=order_id, subject_type='SUBMISSION', subject_id__in=[s.pk for s in submissions.values()])}
    evidence = {}
    for pk, submission in submissions.items():
        verify_observation(clocks.get((submission.pk, 'SUBMIT')), submission.submitted_at, clock)
        verify_observation(clocks.get((submission.pk, 'REVIEW')), submission.reviewed_at, clock)
        evidence[pk] = _report_evidence(submission.report, submission)
    return evidence


def _reports_by_account(order, people, clock):
    ids = [pk for person in people for pk in person.segment_ids]
    evidence = _reports_by_segment(ids, clock, order_id=order.pk)
    return {person.account_id: [evidence[pk] for pk in sorted(person.segment_ids)] for person in people}


def _report_versions(person, *, clock=None):
    evidence = _reports_by_segment(person.segment_ids, require_clock(clock))
    return [evidence[pk] for pk in sorted(person.segment_ids)]


def _unreversed(tx, postings):
    # 独立核对单人或历史子集时没有整单分类账，仍须按原流水查冲正。
    if postings is None:
        return not tx.reversals.exists()
    return tx.pk in postings and postings[tx.pk].first_reversal is None


def _valid_tx(tx, *, order, account_id, amount, kind, units=LEGACY_COIN_UNITS, postings=None):
    return bool(tx and tx.order_id == order.pk and tx.wallet.account_id == account_id
        and tx.tx_type == kind and tx.status == 'SUCCESS' and tx.coin_units_per_coin == units and tx.amount == amount
        and tx.reversal_of_id is None and _unreversed(tx, postings)
        and tx.balance_after == tx.balance_before + tx.amount)


def _store_wallet_matches(tx, *, cutover, platform_id=None):
    if cutover:
        return (not tx.wallet.account_id and tx.wallet.user_id
                and tx.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME)
    from wallet.models import get_platform_wallet
    return tx.wallet_id == (platform_id or get_platform_wallet(for_update=True).pk)


def _verify_person_credit(order, row, prior, postings=None):
    from wallet.models import IncomeHold, Transaction
    from .segment_wallet_cutover import legacy_addon_deposit_pair, precise_deposit_pair

    native = row.manifest.plan.get('native_wallet_transfer', {})
    source_units = COIN_HUNDREDTHS if native else LEGACY_COIN_UNITS
    units = COIN_HUNDREDTHS if prior is not None and row.pk not in prior else source_units
    if row.amount:
        if not _valid_tx(row.income_transaction, order=order, account_id=row.account_id,
                amount=convert_coin_units(row.amount, source_units, units), kind=Transaction.TxType.INCOME, units=units, postings=postings):
            raise SettlementError('已结算人员的收益流水异常')
        if units == COIN_HUNDREDTHS and row.income_transaction.created_at < row.settled_at:
            raise SettlementError('逐段收益流水早于原结算时点')
    elif row.income_transaction_id:
        raise SettlementError('零收益人员存在异常收益流水')
    if units == COIN_HUNDREDTHS:
        from club_accounts.models import LegacyAccountMap
        if row.income_transaction_id and not LegacyAccountMap.objects.filter(account_id=row.account_id,
                legacy_user_id=row.income_transaction.wallet.user_id).exists():
            raise SettlementError('逐段结算的百分位收益钱包归属待核对')
        if row.income_transaction_id and IncomeHold.objects.filter(income_transaction_id=row.income_transaction_id).exists():
            raise SettlementError('逐段结算存在无法归属的百分位收益冻结')
        if 'fixed_commission' in native.get('transfer', {}):
            from wallet.models import RefundDepositIncomeApplication
            if (row.deposit_debit_id or row.deposit_credit_id or (row.income_transaction_id
                    and RefundDepositIncomeApplication.objects.filter(source_transaction_id=row.income_transaction_id).exists())):
                raise SettlementError('固定抽成转单存在未归属的押金变动')
        debit, credit = precise_deposit_pair(order, row.income_transaction, row.segment_ids)
        if (debit.pk if debit else None, credit.pk if credit else None) != (row.deposit_debit_id, row.deposit_credit_id):
            raise SettlementError('逐段收益抵扣押金缺少配对记录')
    elif prior is not None and row.pk in prior and row.manifest.legacy_wallet_cutover.get('legacy_posted_before'):
        debit, credit = legacy_addon_deposit_pair(order, row.manifest, row.income_transaction, row.segment_ids,
                                                 remark=f'订单收入：{order.order_no}')
        if (debit.pk if debit else None, credit.pk if credit else None) != (row.deposit_debit_id, row.deposit_credit_id):
            raise SettlementError('换算前主单收益的押金配对凭证待核对')
    return units


@contextmanager
def _wallet_cutover_read_scope(order, manifest):
    from .segment_wallet_cutover import POINTS_ADDON_CUTOVER

    proof = manifest.legacy_wallet_cutover
    native = manifest.plan.get('native_wallet_transfer') if isinstance(manifest.plan, dict) else None
    native_refund = isinstance(native, dict) and 'refund' in native
    version = proof.get('version') if isinstance(proof, dict) else None
    if not native_refund and version not in (2, POINTS_ADDON_CUTOVER):
        yield
        return
    from .points_transfer_refund_access import after_transfer, permits, verification_scope
    try:
        if version == POINTS_ADDON_CUTOVER:
            if permits(order, phase='settlement'):
                yield
            else:
                with transaction.atomic(), after_transfer(order.pk, phase='settlement', read_only=True):
                    yield
        elif any(permits(order, phase=phase) for phase in ('refund', 'settlement', 'report')):
            with verification_scope(order):
                yield
        else:
            with transaction.atomic(), after_transfer(order.pk, phase='report', read_only=True), verification_scope(order):
                yield
    except ValidationError as exc:
        raise SettlementError('积分转单的百分位结算凭证待核对') from exc


def verify_person_posting(order, row):
    with _wallet_cutover_read_scope(order, row.manifest):
        _verify_person_posting(order, row)


def _verify_person_posting(order, row):
    from .segment_wallet_cutover import verify_cutover
    from wallet.models import Transaction

    manifest = row.manifest
    if not isinstance(manifest.plan, dict):
        raise SettlementError('逐段收益清单待核对')
    from .dual_hourly_transfer_refund import PROOF, transferred_refund, verify_transferred_refund

    refund = transferred_refund(order)
    if refund or PROOF in manifest.plan:
        if not refund:
            raise SettlementError('原同席退款凭证待核对')
        rebuilt = verify_transferred_refund(order, refund).settlement
        if manifest.plan != _terms(order, rebuilt, sa08_refund=refund) or manifest.plan_hash != _hash(manifest.plan):
            raise SettlementError('同席退款逐段收益凭证待核对')
        verify_clock(order, 'PERSON', row.pk, 'PERSON', row.settled_at, require_clock())
    prior = verify_cutover(order, manifest)
    native = 'native_wallet_transfer' in manifest.plan
    if native:
        rebuilt = build_segment_settlement_plan(order, allow_recorded=True)
        if (manifest.plan != _terms(order, rebuilt) or manifest.plan_hash != _hash(manifest.plan)):
            raise SettlementError('百分位转单人员的原始凭证待核对')
    elif prior is not None and 'points_funding' in manifest.plan:
        _, terms = _points_transfer_terms(order, manifest=True)
        if not terms or manifest.plan != terms or manifest.plan_hash != _hash(manifest.plan):
            raise SettlementError('积分转单人员的原始凭证待核对')
    _verify_person_credit(order, row, prior)
    if prior is not None or native:
        verify_clock(order, 'PERSON', row.pk, 'PERSON', row.settled_at, require_clock())
        known = {row.income_transaction_id} if row.income_transaction_id else set()
        if manifest.plan.get('points_funding', {}).get('addons'):
            from .segment_addon_settlement import validate_records
            deposits = validate_records(order, manifest, {row.account_id: row}, known,
                                        prior=prior, account_id=row.account_id)
            deposits.update(pk for pk in (row.deposit_debit_id, row.deposit_credit_id) if pk)
            actual_deposits = order.transactions.filter(status=Transaction.Status.SUCCESS).filter(
                Q(wallet__account_id=row.account_id, tx_type=Transaction.TxType.DEPOSIT)
                | Q(deposit_owner_id=row.account_id, tx_type=Transaction.TxType.DEPOSIT_INCOME))
            if set(actual_deposits.values_list('pk', flat=True)) != deposits:
                raise SettlementError('陪玩存在无法归属的逐段押金流水')
        actual = set(order.transactions.filter(wallet__account_id=row.account_id,
            tx_type=Transaction.TxType.INCOME, status=Transaction.Status.SUCCESS,
            reversal_of__isnull=True).values_list('pk', flat=True))
        if actual != known:
            raise SettlementError('陪玩存在无法归属的逐段收益流水')


def _verify_manifest_plan_clock(order, manifest, clock):
    plan_clock = receipt(order, 'MANIFEST', manifest.pk, 'PLAN')
    if plan_clock is None:
        raise SettlementError('历史逐段结算清单缺少数据库时钟证据，需人工核对')
    validate_receipt(plan_clock.clock_evidence, plan_clock.observed_at, clock)


def verified_person_credit(order, account_id, *, native=False, original_segment_id=None):
    """Return (segmented order, amount) without exposing an old assignment amount."""
    if not account_id:
        return False, None
    manifest = OrderSegmentSettlementManifest.objects.filter(order=order).annotate(
        has_subsidy=Q(order__platform_subsidy__isnull=False)).first()
    if not manifest:
        return False, None
    if manifest.has_subsidy:
        if original_segment_id is not None:
            return True, None
        from .subsidy_segment_settlement import person_credit
        return True, person_credit(order, account_id)
    if not isinstance(manifest.plan, dict) or manifest.plan_hash != _hash(manifest.plan):
        return True, None
    if not protection_enabled() and manifest.legacy_wallet_cutover is None and 'native_wallet_transfer' not in manifest.plan:
        return False, None
    row = OrderSegmentPersonSettlement.objects.filter(manifest=manifest, account_id=account_id).select_related(
        'income_transaction__wallet').first()
    expected = next((item for item in manifest.plan.get('people', []) if item.get('account_id') == account_id), None)
    if not row or not expected or row.amount != expected.get('income') or row.segment_ids != expected.get('segment_ids'):
        return True, None
    from types import SimpleNamespace
    try:
        if original_segment_id is not None:
            if row.segment_ids != [original_segment_id]:
                return True, None
            clock = require_clock()
            _verify_manifest_plan_clock(order, manifest, clock)
            verify_clock(order, 'PERSON', row.pk, 'PERSON', row.settled_at, clock)
        if row.report_versions != _report_versions(SimpleNamespace(segment_ids=row.segment_ids)):
            return True, None
        verify_person_posting(order, row)
    except SettlementError:
        return True, None
    if 'native_wallet_transfer' in manifest.plan:
        return True, row.amount if native else row.amount * LEGACY_COIN_UNITS // COIN_HUNDREDTHS
    return True, row.amount


def _rounding_sources(order, manifest, store_income, *, lock):
    """写入与复核共用一份取整清单，按类型批量读取，按原清单顺序记账。"""
    from .models import OrderAddonRefund, OrdinaryTransferFollowupSettlementRevision, PointsNegotiationPosting

    data = manifest.plan
    rounding = data.get('ordinary_transfer_rounding', 0)
    if any(not isinstance(data.get(key, []), list) for key in ('ordinary_addon_rounding', 'points_addon_rounding')):
        raise SettlementError('加购退款取整清单异常')
    groups = (
        ('积分退款', 'posting_id', 'rounding_to_store_units', data.get('points_refund_rounding', []),
         PointsNegotiationPosting.objects.filter(points_refund__redemption__order=order)),
        ('加购退款', 'refund_id', 'rounding_surplus',
         data.get('ordinary_addon_rounding', []) + data.get('points_addon_rounding', []),
         OrderAddonRefund.objects.filter(order=order)),
        ('追加退款', 'round_id', None, data.get('ordinary_followup_rounding', []),
         OrdinaryTransferFollowupSettlementRevision.objects.filter(round__order=order)),
    )
    if type(rounding) is not int or rounding < 0:
        raise SettlementError('退款取整差额待核对')
    sources = []
    for label, field, amount_field, items, query in groups:
        if not isinstance(items, list) or any(not isinstance(item, dict) or type(item.get(field)) is not int
                or type(item.get('amount')) is not int or item['amount'] < 0 for item in items):
            raise SettlementError('退款取整差额待核对')
        if not items:
            continue
        key = 'round_id' if field == 'round_id' else 'pk'
        query = query.filter(**{key + '__in': [item[field] for item in items]}).order_by('pk')
        query = query.select_for_update() if lock else query.select_related('rounding_transaction')
        rows = {getattr(row, key): row for row in query}
        for item in items:
            row = rows.pop(item[field], None)
            if row is None or (amount_field and getattr(row, amount_field) != item['amount']):
                raise SettlementError(f'{label}取整金额异常')
            if lock and row.rounding_transaction_id:
                raise SettlementError(f'{label}取整流水已存在')
            sources.append((label, row, item['amount']))
    remaining = store_income - rounding - sum(amount for _, _, amount in sources)
    if remaining < 0:
        raise SettlementError('退款取整差额待核对')
    return remaining, rounding, sources


def _shop_income_ids(manifest, sources):
    ids = [pk for pk in (manifest.store_transaction_id, manifest.rounding_transaction_id) if pk]
    ids.extend(source.rounding_transaction_id for _, source, amount in sources if amount)
    if None in ids or len(set(ids)) != len(ids):
        raise SettlementError('门店收入流水缺失或重复归属')
    return set(ids)


def _validate_records(order, manifest, plan, *, finalized=False, snapshot_ids=None, subsidy_shares=None,
                      paid_addon_snapshot=None, paid_addon_cutoff=None, now=None):
    """Reject legacy, duplicate, altered or untraceable credits before more pay."""
    from wallet.models import Transaction, SettlementClockEvidence, get_platform_wallet
    from wallet.settlement_clocks import verify_observation
    from wallet.refund_deposit import protection_enabled
    from wallet.refund_recovery_order import tracking_enabled
    clock = require_clock(now)
    _verify_manifest_plan_clock(order, manifest, clock)
    rows = OrderSegmentPersonSettlement.objects.filter(manifest=manifest)
    if snapshot_ids is not None:
        # A subset is only evidence for historical credits. It must never be
        # mistaken for the complete settlement check used by the payout path.
        from .points_checkout import require_isolated_checkout
        from rest_framework.exceptions import ValidationError
        from .points_transfer_refund_access import permits
        formal_points = permits(order, phase='refund')
        if not formal_points:
            try:
                require_isolated_checkout()
            except ValidationError as exc:
                raise SettlementError('历史收益子集核对尚未开放') from exc
        if (not transaction.get_connection().in_atomic_block
                or (not formal_points and not getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_PAID_SUBSET_TESTING', False))
                or (formal_points and manifest.plan.get('points_funding', {}).get('addons')
                    and not paid_addon_snapshot)
                or (formal_points and ('points_funding' not in manifest.plan
                    or manifest.plan_hash != _hash(manifest.plan)))
                or manifest.order_id != order.pk
                or finalized or not isinstance(snapshot_ids, (list, tuple)) or not snapshot_ids
                or any(type(pk) is not int or pk <= 0 for pk in snapshot_ids)
                or len(set(snapshot_ids)) != len(snapshot_ids)):
            raise SettlementError('历史收益子集凭证无效')
        rows = rows.filter(pk__in=snapshot_ids)
    if tracking_enabled():
        rows = rows.select_related('refund_recovery_permit__profile')
    if protection_enabled():
        from django.db.models import Prefetch
        from wallet.refund_deposit import repayment_rows
        rows = rows.select_related('income_transaction__refund_deposit_application__profile').prefetch_related(
            Prefetch('income_transaction__refund_deposit_application__repayments',
                     queryset=repayment_rows(), to_attr='verified_repayment_rows'))
    from .fund_ledger import wallet_transactions
    postings = {tx.pk: tx for tx in wallet_transactions(order)} if snapshot_ids is None else None
    records = list(rows.select_related('manifest', 'income_transaction__wallet', 'deposit_debit__wallet',
                                      'deposit_credit__wallet'))
    if snapshot_ids is not None and {row.pk for row in records} != set(snapshot_ids):
        raise SettlementError('历史收益记录缺失')
    people = {person.account_id:person for person in plan.persons}
    from .segment_wallet_cutover import verify_cutover
    prior = verify_cutover(order, manifest)
    precise = prior is not None or plan.native_wallet_transfer is not None
    native_fixed = bool(plan.native_wallet_transfer and 'fixed_commission' in plan.native_wallet_transfer['transfer'])
    known = set()
    accounted_deposits = set()
    native_recovery = (plan.native_wallet_transfer or {}).get('refund', {}).get('recovery', {})
    if native_recovery.get('deposit_debit_id'):
        accounted_deposits.add(native_recovery['deposit_debit_id'])
    posting = None
    if records and 'points_funding' in manifest.plan and order.refund_records.exists():
        from .models import PointsNegotiationPosting
        posting = PointsNegotiationPosting.objects.filter(
            points_refund__redemption__order=order).select_related('proposal').first()
    endings = {}
    if records and 'ordinary_transfer_funding' in manifest.plan:
        from .models import NegotiationExecution
        ended = NegotiationExecution.objects.filter(Q(refund__order=order) | Q(zero_order=order),
            shares__account_id__in=[row.account_id for row in records], termination_processed_at__isnull=False)
        for account_id, accepted_at in ended.order_by('-accepted_at', '-pk').values_list('shares__account_id', 'accepted_at'):
            endings.setdefault(account_id, accepted_at)
    clocks = {item.subject_id: item for item in SettlementClockEvidence.objects.filter(
        order=order, subject_type='PERSON', operation='PERSON', subject_id__in=[row.pk for row in records])}
    platform_id = None
    reports = _reports_by_account(order, [people[row.account_id] for row in records if row.account_id in people], clock)
    for row in records:
        person = people.get(row.account_id)
        if (not person or row.amount != person.income or row.segment_ids != list(person.segment_ids)
                or row.report_versions != reports[row.account_id]):
            raise SettlementError('已结算人员的份额或报单版本发生变化')
        from django.utils.dateparse import parse_datetime
        from engagement.confirmation import aftersale_deadline
        deadline = aftersale_deadline(order)
        completed_at = order.completed_at
        if posting and isinstance(posting.participants, dict) and posting.termination_in_service and row.account_id in posting.proposal.affected_accounts:
            from datetime import timedelta
            selected = set(posting.proposal.affected_segment_ids or [])
            if not selected or set(row.segment_ids).issubset(selected):
                completed_at = posting.accepted_at
                deadline = posting.accepted_at + timedelta(hours=order.service_aftersale_hours)
        if row.account_id in endings and order.completed_at:
            from datetime import timedelta
            deadline = min(endings[row.account_id], order.completed_at) + timedelta(hours=order.service_aftersale_hours)
        verify_observation(clocks.get(row.pk), row.settled_at, clock)
        reviewed = [parse_datetime(version['reviewed_at']) for version in row.report_versions]
        if (not row.settled_at or row.settled_at > clock.at or not completed_at
                or row.settled_at < completed_at or not deadline or row.settled_at < deadline
                or not person.freeze_until or row.settled_at < person.freeze_until
                or any(not value or value > row.settled_at for value in reviewed)):
            raise SettlementError('已结算人员的售后、报单或冻结时间异常')
        units = _verify_person_credit(order, row, prior, postings)
        if row.amount:
            if protection_enabled() and not native_fixed:
                from wallet.models import RefundDepositDeficit, RefundDepositIncomeApplication
                from wallet.refund_deposit import _verify_application
                application = getattr(row.income_transaction, 'refund_deposit_application', None)
                application_source = row.income_transaction
                if not application:
                    from wallet.models import IncomeHold
                    hold = IncomeHold.objects.select_related('release_transaction').filter(
                        income_transaction_id=row.income_transaction_id, released_at__isnull=False,
                        cancelled_at__isnull=True).first()
                    if hold and hold.release_transaction_id:
                        release = hold.release_transaction
                        from wallet.income import valid_release_transaction
                        if (hold.wallet_id != row.income_transaction.wallet_id or release.order_id != order.pk
                                or not valid_release_transaction(hold)):
                            raise SettlementError('收益冻结释放流水异常')
                        application_source = release
                        application = RefundDepositIncomeApplication.objects.filter(
                            source_transaction=release).select_related('profile').first()
                if application:
                    if (application.profile.account_id != row.account_id
                            or application.profile.user_id != row.income_transaction.wallet.user_id):
                        raise SettlementError('收益补押金账户不一致')
                    try:
                        _verify_application(application, source=application_source, profile=application.profile,
                                            repayments=getattr(application, 'verified_repayment_rows', None))
                    except ValueError as exc:
                        raise SettlementError('收益补押金流水异常') from exc
                elif RefundDepositDeficit.objects.filter(account_id=row.account_id,
                        created_at__lte=row.income_transaction.created_at).exists():
                    from wallet.income_priority_evidence import pending_repayment_hold
                    if not pending_repayment_hold(row.income_transaction):
                        raise SettlementError('收益缺少退款押金补差记录')
            known.add(row.income_transaction_id)
        if tracking_enabled():
            permit = getattr(row, 'refund_recovery_permit', None)
            if permit and (row.amount != 0 or permit.account_id != row.account_id or permit.order_id != order.pk
                    or permit.profile.account_id != row.account_id or permit.close_reason != 'ZERO_INCOME_SETTLED'
                    or not permit.closed_at or permit.income_application_id):
                raise SettlementError('零收益补差机会凭证异常')
        if bool(row.deposit_debit_id) != bool(row.deposit_credit_id):
            raise SettlementError('押金流水缺少配对记录')
        if row.deposit_debit_id:
            accounted_deposits.update((row.deposit_debit_id, row.deposit_credit_id))
        if row.deposit_debit_id and units == LEGACY_COIN_UNITS:
            debit, credit = row.deposit_debit, row.deposit_credit
            if (debit.amount >= 0 or -debit.amount > row.amount or not _valid_tx(debit, order=order, account_id=row.account_id,
                    amount=debit.amount, kind=Transaction.TxType.DEPOSIT, postings=postings)):
                raise SettlementError('已结算人员的押金配对流水异常')
            if prior is None and platform_id is None:
                platform_id = get_platform_wallet(for_update=True).pk
            if (not _store_wallet_matches(credit, cutover=prior is not None, platform_id=platform_id)
                    or credit.order_id != order.pk or credit.tx_type != Transaction.TxType.DEPOSIT_INCOME
                    or credit.deposit_pair_id != debit.pk or credit.amount != -debit.amount
                    or credit.coin_units_per_coin != LEGACY_COIN_UNITS
                    or credit.status != 'SUCCESS' or credit.reversal_of_id
                    or not _unreversed(credit, postings) or credit.balance_after != credit.balance_before + credit.amount):
                raise SettlementError('已结算人员的押金配对流水异常')
    if snapshot_ids is None and (manifest.plan.get('points_funding', {}).get('addons')
                                 or manifest.plan.get('ordinary_transfer_funding', {}).get('addons')):
        from .segment_addon_settlement import validate_records
        accounted_deposits.update(validate_records(order, manifest, {row.account_id: row for row in records},
                                                    known, clock=clock, prior=prior, postings=postings))
    elif (snapshot_ids is None and manifest.plan.get('points_funding', {}).get('addon_refund_ids')
          and manifest.addon_settlements.exists()):
        raise SettlementError('全额退款加购存在多余逐段结算记录')
    if snapshot_ids is not None:
        if paid_addon_snapshot:
            from .points_transfer_paid_addons import verify
            from rest_framework.exceptions import ValidationError
            try:
                verify(order, paid_addon_snapshot, cutoff=paid_addon_cutoff)
            except ValidationError as exc:
                raise SettlementError('已付加购收益凭证异常') from exc
        return {row.account_id: row for row in records}

    def posting_for(pk):
        if pk is not None and pk not in postings:
            raise SettlementError('结算流水不属于本单')
        return postings.get(pk)

    if precise:
        observed = {tx.pk for tx in postings.values() if tx.status == Transaction.Status.SUCCESS
                    and tx.tx_type in (Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME)}
        if observed != accounted_deposits:
            raise SettlementError('逐段结算存在无法归属的押金流水')
    if finalized:
        inviter = posting_for(manifest.inviter_transaction_id)
        if plan.inviter_income:
            inviter_units = COIN_HUNDREDTHS if precise else LEGACY_COIN_UNITS
            if (not inviter or inviter.order_id != order.pk or inviter.tx_type != Transaction.TxType.INCOME
                    or inviter.status != 'SUCCESS' or inviter.coin_units_per_coin != inviter_units
                    or inviter.amount != convert_coin_units(plan.inviter_income, plan.coin_units_per_coin, inviter_units)
                    or (precise and inviter.created_at < manifest.finalized_at) or inviter.reversal_of_id
                    or inviter.first_reversal is not None or inviter.balance_after != inviter.balance_before + inviter.amount
                    or (order.inviter_account_id and inviter.wallet.account_id != order.inviter_account_id)
                    or (order.inviter_id and inviter.wallet.user_id != order.inviter_id)):
                raise SettlementError('已结算推荐佣金流水异常')
            known.add(inviter.pk)
            if inviter.wallet.account_id:
                from club_accounts.models import ClubAccount
                from engagement.models import PointFundingLot
                if ClubAccount.objects.filter(pk=inviter.wallet.account_id, account_type='BOSS').exists():
                    source_key = (f'points-segment-referral:{manifest.pk}'
                        if 'points_funding' in manifest.plan or 'ordinary_transfer_funding' in manifest.plan
                        else f'referral-income:{inviter.pk}')
                    lot = PointFundingLot.objects.filter(source_key=source_key).first()
                    if (not lot or lot.account_id != inviter.wallet.account_id or lot.kind != PointFundingLot.Kind.PREPAID
                            or (precise and lot.coin_units_per_coin != inviter_units)
                            or lot.remaining > convert_coin_units(inviter.amount, inviter_units, lot.coin_units_per_coin)):
                        raise SettlementError('老板推荐佣金本金来源待核对')
        elif inviter:
            raise SettlementError('零推荐佣金存在异常流水')
        store_tx = posting_for(manifest.store_transaction_id)
        store_amount, rounding, sources = _rounding_sources(order, manifest, plan.store_income, lock=False)
        store_units = COIN_HUNDREDTHS if precise else LEGACY_COIN_UNITS
        if store_amount:
            if (not store_tx or store_tx.order_id != order.pk or not _store_wallet_matches(store_tx, cutover=precise, platform_id=platform_id)
                    or store_tx.tx_type != Transaction.TxType.SHOP_INCOME or store_tx.status != 'SUCCESS'
                    or store_tx.coin_units_per_coin != store_units or store_tx.amount != convert_coin_units(
                        store_amount, plan.coin_units_per_coin, store_units) or store_tx.reversal_of_id or store_tx.first_reversal is not None
                    or (precise and store_tx.created_at < manifest.finalized_at)
                    or store_tx.balance_after != store_tx.balance_before + store_tx.amount):
                raise SettlementError('已结算门店收入流水异常')
        elif store_tx:
            raise SettlementError('零门店收入存在异常流水')
        rounding_rows = [('退款', manifest, rounding), *sources]
        for label, source, amount in rounding_rows:
            tx = posting_for(source.rounding_transaction_id)
            if not amount:
                if tx:
                    raise SettlementError(f'零{label}取整差额存在异常流水')
                continue
            if platform_id is None:
                platform_id = get_platform_wallet(for_update=True).pk
            if (not tx or tx.order_id != order.pk or tx.wallet_id != platform_id
                    or tx.tx_type != Transaction.TxType.SHOP_INCOME or tx.status != Transaction.Status.SUCCESS
                    or tx.amount != amount or tx.reversal_of_id or tx.first_reversal is not None
                    or tx.balance_after != tx.balance_before + tx.amount):
                raise SettlementError(f'{label}取整流水异常')
    credits = [tx for tx in postings.values() if tx.status == 'SUCCESS' and tx.reversal_of_id is None]
    existing = {tx.pk for tx in credits if tx.tx_type == Transaction.TxType.INCOME}
    settled_assignments = set(order.providers.filter(settled_at__isnull=False).values_list('pk', flat=True))
    permitted_assignments = ({share.assignment_id for share in subsidy_shares if share.paid_at}
                             if subsidy_shares is not None else set())
    if existing != known or settled_assignments != permitted_assignments:
        raise SettlementError('订单存在未归属的历史收益或结算记录')
    shop_ids = {tx.pk for tx in credits if tx.tx_type == Transaction.TxType.SHOP_INCOME}
    expected_shop = _shop_income_ids(manifest, sources) if finalized else set()
    if shop_ids != expected_shop:
        raise SettlementError('订单已有无法归属的门店收入流水')
    return {row.account_id:row for row in records}


def _verify_points_manifest(order, manifest, terms, *, finalized=False, created=False):
    funding = terms.get('points_funding', {})
    if 'round_posting_ids' in funding or 'third_posting_id' in funding:
        from .points_round_settlement_plan import verify_prepared_manifest_locked
        verify_prepared_manifest_locked(order, manifest, terms, finalized=finalized)
    elif 'followup_posting_id' in funding:
        from .models import OrderPointsTransferFollowupFundingRevision
        from .points_transfer_followup_settlement import verify_manifest_locked
        prior = None
        if not created:
            prior = OrderPointsTransferFollowupFundingRevision.objects.get(
                posting_id=funding['followup_posting_id']).prior_manifest
        verify_manifest_locked(order, manifest, terms, prior)


@with_verification_scope
def verify_finalized(order, manifest):
    """Reconcile finalized credits with one current store-DB observation."""
    with _wallet_cutover_read_scope(order, manifest), clock_scope(require_clock()):
        return _verify_finalized(order, manifest)


def _settlement_terms(order, *, points_order, native_transfer, refund, ordinary_refund, supported_addon):
    """入账和复核使用同一份履约计划与资金凭证。未补足时不生成清单。"""
    if refund:
        from .dual_hourly_transfer_refund import verify_transferred_refund
        plan = verify_transferred_refund(order, refund).settlement
        SettlementEvents(plan.deal_amount - refund.amount).verify(plan)
        return plan, _terms(order, plan, sa08_refund=refund)
    if native_transfer:
        plan = build_segment_settlement_plan(order, allow_recorded=True)
    elif points_order:
        return _points_transfer_terms(order, manifest=True)
    elif ordinary_refund:
        from .ordinary_transfer_capability import permits
        from .negotiation_transfer_settlement import refund_plan_locked
        formal = permits(order)
        if not formal and not getattr(settings, 'ORDINARY_TRANSFER_REFUND_SETTLEMENT_INTERNAL_TESTING', False):
            raise SettlementError('普通转单退款收益尚未开放')
        plan, funding = refund_plan_locked(order)
        SettlementEvents(funding['net_principal_units'], funding.get('collected_units', 0),
                         funding['planned_provider_external_units'], funding['allocated_units'] - funding['release_units']
                         ).verify(plan, funding.get('addons', ()))
        return plan, _terms(order, plan, ordinary_transfer_funding=funding if formal else None)
    elif supported_addon or getattr(settings, 'SERVICE_ORDINARY_TRANSFER_FUNDING_TESTING', False):
        plan, funding = _ordinary_transfer_terms(order)
        return plan, _terms(order, plan, points_funding=funding) if funding is not None else None
    else:
        if order.funding_allocations.filter(kind__in=['GIFT', 'COMPENSATION'], amount__gt=0).exists():
            raise SettlementError('赠送或赔付支付的转单须先核对门店补资')
        plan = build_segment_settlement_plan(order, allow_recorded=True)
    # 百分位积分单已在逐段计划里用实扣减退款加实收追缴核平，成交额含积分。
    if not plan.native_wallet_transfer or 'points_payment' not in plan.native_wallet_transfer['funding']:
        SettlementEvents(plan.deal_amount).verify(plan)
    return plan, _terms(order, plan)


def _verify_finalized(order, manifest):
    if not isinstance(manifest.plan, dict):
        raise SettlementError('逐段结算清单待核对')
    if manifest.plan.get('kind') == 'PLATFORM_SUBSIDY':
        from .subsidy_segment_settlement import verify_locked
        return verify_locked(order, manifest, finalized=True)[0]
    if not order.settled_at or not manifest.finalized_at or order.settled_at != manifest.finalized_at:
        raise SettlementError('逐段结算完成时间不一致')
    verify_clock(order, 'MANIFEST', manifest.pk, 'FINALIZE', order.settled_at, require_clock())
    precise_manifest = manifest.legacy_wallet_cutover is not None or 'native_wallet_transfer' in manifest.plan
    if not precise_manifest:
        from .segment_addon_settlement_revision import verify_revisions
        verify_revisions(manifest)
    from .points_service_payment import needs_integrated_processing
    if precise_manifest:
        if (manifest.revisions.exists() or manifest.addon_revisions.exists()
                or manifest.voluntary_payment_revisions.exists() or manifest.paid_handover_revisions.exists()
                or manifest.paid_completion_revisions.exists() or manifest.ordinary_followup_revisions.exists()):
            raise SettlementError('逐段钱包切换的原清单存在未核对版本')
    from .dual_hourly_transfer_refund import PROOF, transferred_refund
    refund = transferred_refund(order)
    if not refund and PROOF in manifest.plan:
        raise SettlementError('原同席退款凭证待核对')
    points_order = not refund and 'native_wallet_transfer' not in manifest.plan and needs_integrated_processing(order)
    native = precise_manifest and not points_order
    ordinary_refund = supported_addon = False
    if points_order:
        from .points_checkout import settlement_enabled
        from .points_transfer_refund_access import permits
        formal = permits(order, phase='settlement') or permits(order, phase='refund')
        if not formal and (not getattr(settings, 'SERVICE_POINTS_TRANSFER_SETTLEMENT_TESTING', False) or not settlement_enabled()):
            raise SettlementError('积分逐段结算尚未开放')
    elif not native and not refund:
        from .addon_settlement import has_paid_addons
        from .ordinary_transfer_capability import permits
        ordinary_refund = has_transfer_refund(order)
        supported_addon = not ordinary_refund and has_paid_addons(order) and not order.refund_records.exists() and permits(order)
    plan, terms = _settlement_terms(order, points_order=points_order, native_transfer=native, refund=refund,
                                    ordinary_refund=ordinary_refund, supported_addon=supported_addon)
    if terms is None:
        raise SettlementError('积分逐段结算补资不足' if points_order else '普通转单补资不足')
    if (manifest.plan != terms or manifest.plan_hash != _hash(terms)
            or order.provider_income != sum(p.income for p in plan.persons) * LEGACY_COIN_UNITS // plan.coin_units_per_coin
            or order.inviter_commission != plan.inviter_income
            or order.shop_income != plan.store_income * LEGACY_COIN_UNITS // plan.coin_units_per_coin):
        raise SettlementError('逐段结算汇总与原快照不一致')
    _verify_points_manifest(order, manifest, terms, finalized=True)
    expected_funding = terms.get('ordinary_transfer_funding', {}).get('required_units',
        terms.get('points_funding', {}).get('calculation', {}).get('additional_store_funding_units', 0))
    if order.settlement_store_funding != expected_funding:
        raise SettlementError('逐段结算的门店补资汇总不一致')
    if order.settlement_addon_contribution != _addon_contribution(terms):
        raise SettlementError('逐段结算的加购资金贡献不一致')
    records = _validate_records(order, manifest, plan, finalized=True)
    if len(records) != len(plan.persons):
        raise SettlementError('逐段结算人员记录不完整')
    if not plan.persons or any(p.freeze_until is None for p in plan.persons):
        raise SettlementError('逐段报单冻结时间待核对')
    if order.consumption_ready_at != max(p.freeze_until for p in plan.persons):
        raise SettlementError('逐段实销确认时间不一致')
    return plan


def _finalize(order, manifest, plan, *, trace_id):
    from wallet.models import Transaction
    from wallet.notifier import notify_wallet_update
    from .models import OrderSegmentReportSubmission
    from .services import _credit_wallet
    from .dual_hourly_transfer_refund import PROOF, transferred_refund

    sa08 = PROOF in manifest.plan
    clock = require_clock()
    records = _validate_records(order, manifest, plan, now=clock)
    if (len(records) != len(plan.persons) or any(person.blockers for person in plan.persons)
            or order.aftersales.filter(status='OPEN').exists()):
        return False
    from .segment_wallet_cutover import capture_cutover
    has_cutover = manifest.legacy_wallet_cutover is not None
    units = COIN_HUNDREDTHS if plan.native_wallet_transfer or capture_cutover(order, manifest, clock) else LEGACY_COIN_UNITS
    if not has_cutover and not plan.native_wallet_transfer and units == COIN_HUNDREDTHS:
        _validate_records(order, manifest, plan, now=clock)
    submissions = list(OrderSegmentReportSubmission.objects.select_related('report').filter(
        report__segment_id__in=[segment for person in plan.persons for segment in person.segment_ids],
        status='APPROVED', version__in=[version['version'] for row in records.values() for version in row.report_versions]))
    # One exact approved version per segment, with each person's immutable
    # receipt checked above; do not infer the clock from legacy reports.
    expected = {(v['segment_id'], v['version']) for row in records.values() for v in row.report_versions}
    actual = {(s.report.segment_id, s.version) for s in submissions}
    if actual != expected or not submissions or any(p.freeze_until is None for p in plan.persons):
        raise SettlementError('逐段报单时间或版本待核对')
    inviter_tx = None
    if plan.inviter_income:
        inviter_tx = _credit_wallet(order=order, amount=convert_coin_units(plan.inviter_income, plan.coin_units_per_coin, units),
            tx_type=Transaction.TxType.INCOME, coin_units_per_coin=units,
            remark=f'推荐分佣：{order.order_no}', event='order.settle.inviter', trace_id=trace_id, verify_fee_at_close=sa08,
            user_id=order.inviter_id, account_id=order.inviter_account_id)
        transaction.on_commit(lambda: notify_wallet_update(inviter_tx.wallet))
        if ('points_funding' in manifest.plan or 'ordinary_transfer_funding' in manifest.plan) and inviter_tx.wallet.account_id:
            from club_accounts.models import ClubAccount
            if ClubAccount.objects.filter(pk=inviter_tx.wallet.account_id, account_type='BOSS').exists():
                from engagement.models import PointFundingLot
                PointFundingLot.objects.create(account_id=inviter_tx.wallet.account_id,
                    source_key=f'points-segment-referral:{manifest.pk}',
                    kind=PointFundingLot.Kind.PREPAID, remaining=inviter_tx.amount, coin_units_per_coin=units)
        else:
            from .referral_evidence import record_referral_principal
            record_referral_principal(inviter_tx)
    store_amount, rounding, sources = _rounding_sources(order, manifest, plan.store_income, lock=True)
    store_tx = _credit_wallet(order=order, amount=convert_coin_units(store_amount, plan.coin_units_per_coin, units),
        tx_type=Transaction.TxType.SHOP_INCOME, coin_units_per_coin=units,
        remark=f'平台收入：{order.order_no}', event='order.settle.platform', trace_id=trace_id, platform=True,
        posting_clock=clock if sa08 else None)
    rounding_tx = _credit_wallet(order=order, amount=rounding, tx_type=Transaction.TxType.SHOP_INCOME,
        remark=f'退款取整差额：{order.order_no}', event='order.settle.rounding', trace_id=trace_id, platform=True)
    for label, source, amount in sources:
        if not amount:
            continue
        prefix = '退款' if label == '追加退款' else label
        source.rounding_transaction = _credit_wallet(order=order, amount=amount,
            tx_type=Transaction.TxType.SHOP_INCOME, remark=f'{prefix}取整差额：{order.order_no}',
            event='order.settle.rounding', trace_id=trace_id, platform=True)
        source.save(update_fields=['rounding_transaction'])
    now = clock.at
    manifest.inviter_transaction = inviter_tx; manifest.store_transaction = store_tx
    manifest.rounding_transaction = rounding_tx; manifest.finalized_at = now
    manifest.save(update_fields=['inviter_transaction', 'store_transaction', 'rounding_transaction', 'finalized_at'])
    order.provider_income = sum(p.income for p in plan.persons) * LEGACY_COIN_UNITS // plan.coin_units_per_coin
    order.inviter_commission = plan.inviter_income
    order.shop_income = plan.store_income * LEGACY_COIN_UNITS // plan.coin_units_per_coin
    order.settlement_store_funding = manifest.plan.get('ordinary_transfer_funding', {}).get('required_units',
        manifest.plan.get('points_funding', {}).get('calculation', {}).get('additional_store_funding_units', 0))
    order.settlement_addon_contribution = _addon_contribution(manifest.plan)
    order.report_ready_at = max(s.submitted_at for s in submissions)
    order.consumption_ready_at = max(p.freeze_until for p in plan.persons)
    order.settled_at = now
    order.save(update_fields=['provider_income', 'inviter_commission', 'shop_income', 'settlement_store_funding', 'settlement_addon_contribution', 'report_ready_at',
                              'consumption_ready_at', 'settled_at'])
    record(order, 'MANIFEST', manifest.pk, 'FINALIZE', clock)

    if sa08:
        from .platform_service_fee import record_at_settlement

        refund = transferred_refund(order)
        if refund is None:
            raise SettlementError('原同席退款凭证待核对')
        payment = Transaction.objects.get(pk=manifest.plan[PROOF]['payment_id'], order=order)
        record_at_settlement(order, payment, now, prior_refunds=(refund,))
        if inviter_tx:
            from .referral import verify_fee
            verify_fee(order, order.amount - refund.amount)
    return True


def settle_due_segment_people(order, *, operator=None, operator_account=None, trace_id=None):
    """Enter the independently gated MySQL phase before account locks."""
    from .points_service_payment import needs_integrated_processing
    from .models import OrderOriginalShareTransfer
    if (getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True
            and needs_integrated_processing(order) and OrderOriginalShareTransfer.objects.filter(
                previous_segment__attribution__order=order).exists()):
        from .points_transfer_refund_access import after_transfer
        with after_transfer(order.pk, phase='settlement') as locked:
            # Completion can be staged in memory by the caller while the
            # already locked database row still says IN_SERVICE.
            if (locked.status != order.status and not (locked.status == locked.Status.IN_SERVICE
                    and order.status == order.Status.COMPLETED)):
                raise SettlementError('订单履约状态已变化，请重新核对')
            return _settle_due_segment_people(order, operator=operator, operator_account=operator_account, trace_id=trace_id)
    return _settle_due_segment_people(order, operator=operator, operator_account=operator_account, trace_id=trace_id)


def _settle_due_segment_people(order, *, operator=None, operator_account=None, trace_id=None):
    """Caller locks order first. Each invocation posts only currently due people."""
    from .addon_payment import guard_main_settlement
    from .segment_addon_settlement import enabled as addon_segment_enabled
    from .addon_settlement import has_paid_addons
    from .points_service_payment import needs_integrated_processing
    points_order = needs_integrated_processing(order)
    ordinary_refund = not points_order and has_transfer_refund(order)
    paid_addons = has_paid_addons(order)
    supported_addon = (paid_addons and addon_segment_enabled() and not order.refund_records.exists()
        and (getattr(settings, 'SERVICE_POINTS_TRANSFER_ADDON_SETTLEMENT_TESTING', False) if points_order
             else getattr(settings, 'SERVICE_ORDINARY_TRANSFER_FUNDING_TESTING', False)))
    if points_order:
        from .points_transfer_refund_access import permits
        formal = permits(order, phase='settlement')
        supported_addon = supported_addon or (paid_addons and formal)
    elif paid_addons and not supported_addon:
        from .ordinary_transfer_capability import permits
        supported_addon = (ordinary_refund or not order.refund_records.exists()) and permits(order)
    if not supported_addon:
        guard_main_settlement(order)
    if points_order:
        from .points_checkout import settlement_enabled
        from .points_transfer_capture import enabled as points_transfer_enabled
        if not formal and (not getattr(settings, 'SERVICE_POINTS_TRANSFER_SETTLEMENT_TESTING', False)
                or not settlement_enabled() or not points_transfer_enabled()):
            raise SettlementError('积分订单收益结算尚未开放，请联系客服核对')
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('逐段结算必须在订单事务内执行')
    if not enabled(order) or order.settled_at:
        return []
    if points_order and order.refund_records.exists() and order.status != order.Status.COMPLETED:
        return []
    if (order.settlement_mode != order.SettlementMode.REPORT_APPROVAL
            and not (order.settlement_mode == order.SettlementMode.COMPLETION
                     and completion_transfer_order_eligible(order))):
        raise SettlementError('逐段结算要求报单审核模式')
    if not order.customer_account_id or type(order.service_deposit_percent) is not int or not 0 <= order.service_deposit_percent <= 100:
        raise SettlementError('老板账户或押金比例快照待核对')
    from .financial_lock import lock_order_money
    from wallet.models import Transaction
    from wallet.services import get_wallet
    lock_order_money()
    customer = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id, for_update=True)
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY, status='SUCCESS',
        reversal_of__isnull=True).order_by('pk'))
    from .segment_native_wallet import has_transfer as native_transfer
    units = COIN_HUNDREDTHS if native_transfer(order) else LEGACY_COIN_UNITS
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
    if (len(payments) != 1 or payments[0].wallet_id != customer.pk or payments[0].amount != -paid
            or payments[0].coin_units_per_coin != units
            or payments[0].reversals.exists() or payments[0].balance_after != payments[0].balance_before + payments[0].amount):
        raise SettlementError('订单付款流水不完整，请先核对')
    if customer.coin_units_per_coin == COIN_HUNDREDTHS:
        from club_accounts.models import ClubAccount
        if not ClubAccount.objects.select_for_update().filter(pk=order.customer_account_id,
                account_type=ClubAccount.AccountType.BOSS, business_cycle=order.business_cycle).exists():
            raise SettlementError('逐段结算的原老板账号或周期待核对')
    # The order, cross-wallet mutex and payer wallet are locked. Sample only
    # after those waits, then reuse this observation through every nested plan,
    # person, add-on and finalization write. Already settled retries returned
    # above and therefore do not need a new clock to recover the original fact.
    clock = require_clock()
    from .points_receipt_usage import funding_savepoint
    from .segment_posting import posting_income
    batch_fields = {}
    with clock_scope(clock), funding_savepoint(), posting_income(order, batch_fields), batch_entity_numbers(transaction.get_connection()):
        return _settle_due_segment_people_clocked(
            order, points_order=points_order, supported_addon=supported_addon, ordinary_refund=ordinary_refund,
            native_transfer=units == COIN_HUNDREDTHS, clock=clock, trace_id=trace_id, batch_fields=batch_fields)


def _settle_due_segment_people_clocked(order, *, points_order, supported_addon, ordinary_refund, native_transfer, clock, trace_id, batch_fields):
    from .services import _credit_wallet, finish_provider_settlement
    from wallet.models import Transaction, get_platform_wallet
    from wallet.income import hold_provider_income
    from club_accounts.models import LegacyAccountMap
    from users.models import EscortProfile
    from common.logging_utils import new_trace_id
    from .segment_wallet_cutover import capture_cutover, precise_deposit_pair, require_recipient

    from .dual_hourly_transfer_refund import transferred_refund, waits_for_refund
    sa08_refund = None
    if not points_order and not native_transfer:
        sa08_refund = transferred_refund(order)
        if sa08_refund:
            if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
                return []
        elif waits_for_refund(order):
            return []
    plan, terms = _settlement_terms(order, points_order=points_order, native_transfer=native_transfer, refund=sa08_refund,
                                    ordinary_refund=ordinary_refund, supported_addon=supported_addon)
    if terms is None:
        return []
    manifest = OrderSegmentSettlementManifest.objects.select_for_update().filter(order=order).first()
    if manifest:
        from .segment_addon_settlement_revision import verify_revisions
        verify_revisions(manifest)
        if manifest.finalized_at:
            raise SettlementError('已有逐段结算快照与当前订单不一致')
        if manifest.plan != terms or manifest.plan_hash != _hash(terms):
            if 'round_posting_ids' in terms.get('points_funding', {}):
                from .points_round_paid_settlement import transition_locked
                records = transition_locked(order, manifest, plan, terms)
            elif 'third_posting_id' in terms.get('points_funding', {}):
                raise SettlementError('第三轮退款前已有结算清单，须先核对原收益')
            else:
                from .models import PointsZeroFollowupTermination
                zero = PointsZeroFollowupTermination.objects.filter(order=order, terminated_at__isnull=False).first()
                from .models import PointsVoluntaryPaidPaymentEvidence
                old_addons = manifest.plan.get('points_funding', {}).get('addons', [])
                new_addons = terms.get('points_funding', {}).get('addons', [])
                old_payments = {row.get('payment_id') for row in old_addons if isinstance(row, dict)} if isinstance(old_addons, list) else set()
                new_payments = {row.get('payment_id') for row in new_addons if isinstance(row, dict)} if isinstance(new_addons, list) else set()
                added_payments = new_payments - old_payments
                payment_revision = bool(points_order and added_payments and
                    PointsVoluntaryPaidPaymentEvidence.objects.filter(manifest=manifest,
                        payment_id__in=added_payments).count() == len(added_payments))
                if points_order and not payment_revision:
                    from .points_voluntary_paid_evidence import pending_payment_evidence
                    payment_revision = bool(pending_payment_evidence(manifest))
                if payment_revision:
                    from .points_voluntary_paid_evidence import transition_payment_locked
                    records = transition_payment_locked(order, manifest, plan, terms)
                elif (points_order and order.status == order.Status.COMPLETED and order.completed_at
                        and manifest.plan.get('completed_at') is None
                        and manifest.paid_handover_revisions.exists()):
                    from .points_followup_paid_handover import transition_completion_locked
                    records = transition_completion_locked(order, manifest, plan, terms)
                elif points_order and manifest.paid_handover_events.filter(settlement_revision__isnull=True).exists():
                    # A real accepted handover advances its manifest in the same
                    # transaction. Missing revisions are incomplete evidence.
                    raise SettlementError('已付接替缺少事务内清单版本')
                elif (points_order and zero and isinstance(zero.funding_snapshot, dict)
                        and zero.funding_snapshot.get('kind') == 'TRANSFER_ZERO_V1'
                        and zero.funding_snapshot.get('paid_snapshot')):
                    from .models import PointsTransferZeroSettlementRevision
                    if PointsTransferZeroSettlementRevision.objects.filter(termination=zero, manifest=manifest).exists():
                        from .points_transfer_zero_addon_settlement import transition_locked as transition_addon
                        records = transition_addon(order, manifest, plan, terms, zero)
                    else:
                        from .points_transfer_zero_settlement import transition_locked
                        records = transition_locked(order, manifest, plan, terms)
                elif terms.get('ordinary_transfer_funding', {}).get('post_refund_revision_id'):
                    from .ordinary_post_refund_transfer import transition_settlement_locked
                    try:
                        records = transition_settlement_locked(order, manifest, plan, terms)
                    except ValidationError as exc:
                        raise SettlementError('后续转单结算版本待核对') from exc
                elif (terms.get('ordinary_transfer_funding', {}).get('followup_round_id')
                        and ordinary_refund):
                    from .ordinary_transfer_followup_revision import transition_locked
                    records = transition_locked(order, manifest, plan, terms)
                elif ordinary_refund:
                    from .models import OrderTransferNegotiationEvidence
                    first = (OrderTransferNegotiationEvidence.objects.select_for_update()
                             .select_related('execution__proposal').filter(order=order).first())
                    if not first or not first.execution.proposal.ordinary_paid_settlement_snapshot:
                        raise SettlementError('首轮退款的已结算清单凭证缺失')
                    from .ordinary_first_paid_settlement import transition_locked
                    try:
                        records = transition_locked(order, manifest, plan, terms, first.execution)
                    except ValidationError as exc:
                        raise SettlementError('首轮退款的已结算清单待核对') from exc
                elif not order.refund_records.exists() and terms.get('points_funding', {}).get('addons') is not None:
                    from .segment_addon_settlement_revision import transition_locked
                    records = transition_locked(order, manifest, plan, terms)
                elif not points_order or not order.refund_records.exists():
                    raise SettlementError('已有逐段结算快照与当前订单不一致')
                else:
                    from .models import PointsVoluntaryPaidRefundEvidence
                    old_ids = manifest.plan.get('points_funding', {}).get('addon_refund_ids', [])
                    new_ids = terms.get('points_funding', {}).get('addon_refund_ids', [])
                    paid_refunds = (set(new_ids) - set(old_ids)
                                    if isinstance(old_ids, list) and isinstance(new_ids, list) else set())
                    if paid_refunds and PointsVoluntaryPaidRefundEvidence.objects.filter(
                            manifest=manifest, refund_id__in=paid_refunds).count() == len(paid_refunds):
                        from .points_voluntary_paid_evidence import transition_locked
                        records = transition_locked(order, manifest, plan, terms)
                    elif 'followup_posting_id' in terms.get('points_funding', {}):
                        from .points_transfer_followup_settlement import transition_locked
                        records, plan = transition_locked(order, manifest, plan, terms)
                    else:
                        from .points_transfer_settlement_revision import transition_locked
                        records = transition_locked(order, manifest, plan, terms)
        else:
            _verify_points_manifest(order, manifest, terms)
            records = _validate_records(order, manifest, plan)
    else:
        if (order.providers.filter(settled_at__isnull=False).exists() or order.transactions.filter(
                tx_type__in=(Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME),
                status='SUCCESS', reversal_of__isnull=True).exists()):
            raise SettlementError('订单存在未归属的历史收益或结算记录')
        records = {}
    due = [p for p in plan.persons if p.account_id not in records and not p.blockers]
    if not due:
        if manifest:
            _finalize(order, manifest, plan, trace_id=trace_id or new_trace_id())
        return []
    mappings = {row.account_id:row.legacy_user_id for row in LegacyAccountMap.objects.filter(
        account_id__in=[p.account_id for p in due])}
    if len(mappings) != len(due) or len(set(mappings.values())) != len(mappings):
        raise SettlementError('陪玩业务账号与历史身份映射待核对')
    profiles = {p.account_id:p for p in EscortProfile.objects.select_for_update().filter(
        account_id__in=mappings).order_by('account_id')}
    if len(profiles) != len(mappings) or any(profiles[k].user_id != v for k,v in mappings.items()):
        raise SettlementError('陪玩资料与业务账号映射待核对')
    from wallet.refund_deposit import enabled as deficit_enabled
    from wallet.models import RefundDepositDeficit
    from wallet.money import legacy_coin_units_to_hundredths
    from wallet.refund_deposit_models import remaining_hundredths_expression
    from wallet.club_rules import deposit_targets
    targets = deposit_targets()
    target = legacy_coin_units_to_hundredths(targets['cash_target'])
    gaps = {p.pk: target - p.deposit_paid_hundredths for p in profiles.values()
            if p.deposit_mode != 'EARNINGS' and p.deposit_paid_hundredths < target}
    if gaps:
        recorded = dict(RefundDepositDeficit.objects.filter(profile_id__in=gaps).values('profile_id')
            .annotate(total=Sum(remaining_hundredths_expression())).values_list('profile_id', 'total')) if deficit_enabled() else {}
        if any((recorded.get(pk) or 0) < gap for pk, gap in gaps.items()):
            raise SettlementError('现金押金不足，补足情况待核对')
    # The current legacy refund path can consume deposit without recording
    # the dedicated deficit required by the PRD. Do not accidentally release
    # any income for such people until that deficit flow is migrated.
    old_recoveries = RefundRecoveryLine.objects.filter(source='DEPOSIT').filter(
        Q(wallet__account_id__in=mappings) | Q(wallet__user_id__in=mappings.values()))
    if deficit_enabled():
        # Direct deposit charges have no provider-wallet transaction.  A NULL
        # in a NOT IN subquery would hide every unregistered legacy recovery.
        registered = RefundDepositDeficit.objects.filter(account_id__in=mappings,
            source_provider_transaction__isnull=False).values('source_provider_transaction_id')
        old_recoveries = old_recoveries.exclude(reversal_transaction_id__in=registered)
    if old_recoveries.exists():
        raise SettlementError('陪玩存在历史退款押金扣减，补足情况待核对')
    if not manifest:
        manifest = OrderSegmentSettlementManifest.objects.create(order=order, plan=terms, plan_hash=_hash(terms))
        record(order, 'MANIFEST', manifest.pk, 'PLAN', clock)
        _verify_points_manifest(order, manifest, terms, created=True)
    has_cutover = manifest.legacy_wallet_cutover is not None
    units = COIN_HUNDREDTHS if plan.native_wallet_transfer or capture_cutover(order, manifest, clock) else LEGACY_COIN_UNITS
    native = plan.native_wallet_transfer
    native_fixed = bool(native and 'fixed_commission' in native['transfer'])
    if units == COIN_HUNDREDTHS:
        if not has_cutover and not plan.native_wallet_transfer:
            _validate_records(order, manifest, plan, now=clock)
        from club_accounts.provider_lifecycle import lock_provider_accounts_for_read
        from wallet.deposit_amounts import precise_cash_deposit_ready
        from wallet.services import get_wallet
        accounts = lock_provider_accounts_for_read(mappings)
        selected = native is not None and 'selected_funding' in native['funding']
        recovery = (native or {}).get('refund', {}).get('recovery', {})
        for person in sorted(due, key=lambda row: row.account_id):
            account = accounts.get(person.account_id)
            profile = profiles[person.account_id]
            if not account or not account.is_active or not account.license_membership_active:
                raise SettlementError('逐段结算陪玩原账号待核对')
            require_recipient(order, person, profile, account.business_cycle,
                refund_deficit_id=recovery.get('deficit_id') if recovery.get('account_id') == person.account_id else None)
            if (selected or native_fixed) and not precise_cash_deposit_ready(profile):
                raise SettlementError('转单陪玩的现金押金待核对')
            wallet = get_wallet(account_id=account.pk, user_id=profile.user_id, for_update=True, create=False)
            if not wallet or not wallet.is_active or wallet.coin_units_per_coin != units:
                raise SettlementError('逐段结算陪玩钱包单位待核对')
    now = clock.at; trace_id = trace_id or new_trace_id()
    reports = _reports_by_account(order, due, clock)
    from .segment_posting import post_due
    batched = (units == plan.coin_units_per_coin == LEGACY_COIN_UNITS and not sa08_refund and post_due(
        order, manifest, due, profiles, reports, clock, trace_id, targets['earnings_target'], batch_fields))
    settled_accounts = [p.account_id for p in due]
    settled_users = [mappings[pk] for pk in settled_accounts]
    platform_id = None
    for person in (() if batched else due):
        user_id, profile = mappings[person.account_id], profiles[person.account_id]
        income = _credit_wallet(order=order, amount=convert_coin_units(person.income, plan.coin_units_per_coin, units),
            tx_type=Transaction.TxType.INCOME, coin_units_per_coin=units,
            remark=f'订单收入：{order.order_no}', event='order.settle.segment', trace_id=trace_id,
            user_id=user_id, account_id=person.account_id,
            posting_clock=clock if sa08_refund else None)
        deposit_before = profile.deposit_paid
        hold = None
        if native_fixed:
            if income:
                from wallet.notifier import notify_wallet_update
                transaction.on_commit(lambda wallet=income.wallet: notify_wallet_update(wallet), robust=True)
        else:
            hold = hold_provider_income(income, profile=profile, hold_hours=0, deposit_percent=order.service_deposit_percent,
                                        apply_without_hold=True, allow_precise_earnings_deposit=units == COIN_HUNDREDTHS)
        deficit_repayment = 0
        if deficit_enabled() and income and not native_fixed:
            from wallet.models import RefundDepositIncomeApplication
            application = RefundDepositIncomeApplication.objects.filter(source_transaction=income).first()
            if not application:
                from wallet.income_priority_evidence import pending_repayment_hold
                if not hold or not pending_repayment_hold(income):
                    raise SettlementError('收益补押金处理记录缺失')
            else:
                deficit_repayment = application.applied_amount
        debit = credit = None
        if units == COIN_HUNDREDTHS:
            debit, credit = precise_deposit_pair(order, income, person.segment_ids)
        elif deposit := profile.deposit_paid - deposit_before - deficit_repayment:
            # 只共用锁定的平台钱包主键。按配对外键核对本人的扣款，避免同额串账。
            if platform_id is None:
                platform_id = get_platform_wallet(for_update=True).pk
            credit = Transaction.objects.select_related('deposit_pair').filter(
                order=order, wallet_id=platform_id, pk__gt=income.pk,
                tx_type=Transaction.TxType.DEPOSIT_INCOME, amount=deposit, reversal_of__isnull=True,
                deposit_pair__order=order, deposit_pair__wallet_id=income.wallet_id, deposit_pair__pk__gt=income.pk,
                deposit_pair__tx_type=Transaction.TxType.DEPOSIT, deposit_pair__amount=-deposit,
                deposit_pair__reversal_of__isnull=True).order_by('-pk').first()
            if not credit:
                raise SettlementError('押金配对流水缺失')
            debit = credit.deposit_pair
        settlement_record = OrderSegmentPersonSettlement.objects.create(manifest=manifest, account_id=person.account_id,
            amount=person.income, segment_ids=list(person.segment_ids), report_versions=reports[person.account_id],
            income_transaction=income, deposit_debit=debit, deposit_credit=credit, settled_at=now)
        record(order, 'PERSON', settlement_record.pk, 'PERSON', clock)
        addon_funding = manifest.plan.get('points_funding') or manifest.plan.get('ordinary_transfer_funding') or {}
        if addon_funding.get('addons'):
            from .segment_addon_settlement import settle_person
            settle_person(order, manifest, settlement_record, profile, now=clock, trace_id=trace_id, units=units)
        if person.income == 0:
            from wallet.refund_recovery_order import close_for_zero_settlement
            close_for_zero_settlement(profile, settlement_record, now=clock)
    finish_provider_settlement(order, settled_users, settled_accounts, points=points_order)
    _finalize(order, manifest, plan, trace_id=trace_id)
    return settled_users
