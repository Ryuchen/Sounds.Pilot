"""Reserve the fully funded settlement for an ordinary refund with add-ons."""
from dataclasses import asdict

from django.conf import settings
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from common.canonical_json import digest as compute_digest
from .report_eligibility import assignment_report_error, report_wait_reason, settlement_wait_reason
from .ordinary_addon_production import eligible as _ordinary_addon_eligible
from .models import (NegotiationExecution, OrderAddonPayment, OrderOrdinaryRefundAddonSettlementEvidence,
                     OrderPointsSettlement, OrderPointsSettlementFunding)
from .points_checkout import require_order_funding_access, ordinary_refund_production_order
from .points_funding_plan import PointsFundingPlanError
from .settlement import SettlementError
from .addon_settlement import check_refund_recovery, settle_refunded_person
from .verification_cache import with_verification_scope


def retained_addon_contribution(economics):
    return max(0, sum(
        row['principal_units'] + row.get('collected_units', 0) + row['recovery_units'] - row['provider_units']
        for row in economics['addon_history']
    ))


def _production_order(order):
    from .negotiation_zero import ordinary_funding_enabled
    from .ordinary_funding_continuation import refunded_continuation_active
    return (refunded_continuation_active(order) or ordinary_refund_production_order(order) or _ordinary_addon_eligible(order)
            or ordinary_funding_enabled(order))


def _economics_locked(order, plan, uses):
    """Freeze each original participant's remaining main and add-on income."""
    from .addon_handover import assert_no_pending_handover, current_responsibilities
    from .addon_main_deduction import deductions_at
    from .negotiation_execution import verify_execution
    from .points_service_participation import service_snapshots
    from club_accounts.models import LegacyAccountMap

    if (order.status != order.Status.COMPLETED or not order.completed_at or order.service_clock_version is None
            or order.service_aftersale_hours is None or order.service_freeze_hours is None
            or order.service_deposit_percent is None or not 0 <= order.service_deposit_percent <= 100):
        raise SettlementError('普通退款及加购的结算时限快照待核对')
    from .negotiation_settlement import execution_for_order
    execution = execution_for_order(order, lock=True)
    if not execution:
        raise SettlementError('协商终止凭证缺失')
    if execution.zero_order_id:
        from .negotiation_zero import verify_zero_execution
        shares = {row.account_id: row for row in verify_zero_execution(execution)}
    else:
        shares = {row.account_id: row for row in verify_execution(execution)}
    prior = deductions_at(order, before=execution.created_at)
    current = deductions_at(order)
    snapshots = service_snapshots(order)
    assignments = {row.provider_account_id: row for row in order.providers.select_for_update().order_by('pk')}
    if (len(snapshots) != order.required_provider_count or len(assignments) != len(snapshots)
            or {row.segment.provider_account_id for row in snapshots} != set(assignments)):
        raise SettlementError('普通退款的陪玩履约席位待核对')
    people = []
    for snap in snapshots:
        segment = snap.segment
        assignment = assignments[segment.provider_account_id]
        affected = shares.get(assignment.provider_account_id)
        earlier, total = prior.get(assignment.provider_account_id, 0), current.get(assignment.provider_account_id, 0)
        income = (affected.retained_income if affected else assignment.provider_income - earlier) - (total - earlier)
        if (not assignment.provider_id or not LegacyAccountMap.objects.filter(
                    account_id=assignment.provider_account_id, legacy_user_id=assignment.provider_id).exists()
                or not segment.started_at or segment.attribution.order_id != order.pk
                or snap.incoming_basis != assignment.settlement_base or snap.income_at_entry != assignment.provider_income
                or snap.commission_type != assignment.commission_type or snap.commission_rate != assignment.commission_rate
                or snap.commission_fixed != assignment.commission_fixed
                or snap.game_commission_snapshot != assignment.game_commission_snapshot
                or total < earlier or income < 0):
            raise SettlementError('普通退款的陪玩收益快照待核对')
        people.append({'assignment_id': assignment.pk, 'account_id': assignment.provider_account_id,
                       'user_id': assignment.provider_id, 'segment_id': segment.pk, 'main_income': income,
                       'affected': affected is not None})
    addons = []
    for payment in OrderAddonPayment.objects.select_for_update().filter(intent__order=order).select_related('intent').order_by('pk'):
        assert_no_pending_handover(payment)
        _, responsibilities = current_responsibilities(payment, lock=True)
        for row in responsibilities:
            if (row['provider_id'] not in assignments or row['segment_id'] not in {item['segment_id'] for item in people}
                    or not any(item['account_id'] == row['provider_id'] and item['segment_id'] == row['segment_id']
                               for item in people)):
                raise SettlementError('加购收益的履约归属待核对')
            addons.append({'payment_id': payment.pk, 'segment_id': row['segment_id'],
                           'account_id': row['provider_id'], 'basis': row['basis'], 'income': row['income']})
    if sum(row['main_income'] for row in people) + sum(row['income'] for row in addons) != plan.combined.provider_income_units:
        raise SettlementError('主单与加购的陪玩收益不守恒')
    return execution, {'execution_id': execution.pk, 'order_id': order.pk, 'people': people, 'addons': addons,
        'addon_history': list(plan.addon_history),
        'funding_uses': [list(row) for row in uses], 'combined': asdict(plan.combined),
        'completed_at': order.completed_at.isoformat() if order.completed_at else None,
        'clock_version': order.service_clock_version,
        'aftersale_hours': order.service_aftersale_hours, 'freeze_hours': order.service_freeze_hours,
        'deposit_percent': order.service_deposit_percent}


def _digest(facts):
    return compute_digest(facts)


def _parts(economics):
    from .addon_funding import AddonFundingPart
    grouped = {}
    for row in economics['addons']:
        key = (row['payment_id'], row['segment_id'])
        prior = grouped.get(key)
        if prior and prior[0] != row['account_id']:
            raise SettlementError('加购同一履约段的陪玩归属不一致')
        grouped[key] = (row['account_id'], (prior[1] if prior else 0) + row['income'])
    return [AddonFundingPart(payment_id, account_id, segment_id, income)
            for (payment_id, segment_id), (account_id, income) in grouped.items()]


def _legacy_payments_for_cutover(order, execution, *, limit=1):
    from .models import OrderOriginalShareTransfer, OrderPrestartHandoff
    from .points_service_payment import needs_integrated_processing

    if (order.required_provider_count != 2 or not execution.refund_id or not execution.refund.amount
            or order.is_gift_snapshot or order.source_order_id or needs_integrated_processing(order)
            or order.refund_records.count() != 1 or order.addon_refunds.exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()):
        return []
    payments = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent')[:limit + 1])
    if len(payments) > limit or any(item.coin_units_per_coin != LEGACY_COIN_UNITS for item in payments):
        return []
    return payments


def _handovers_for_cutover(order, execution):
    from .addon_payment import _verify_intent
    from .models import OrderAddonHandover
    from .ordinary_refunded_team_handover import legacy_return_pair

    payments = _legacy_payments_for_cutover(order, execution, limit=2)
    for payment in payments:
        pair = legacy_return_pair(order, payment, execution.refund.created_at)
        if pair:
            return pair
    accepted = list(OrderAddonHandover.objects.filter(payment__in=payments, status='ACCEPTED')
                    .select_related('payment__intent').order_by('pk')[:len(payments) + 1])
    if (not accepted or len(accepted) != len({row.payment_id for row in accepted})
            or any(row.kind != OrderAddonHandover.Kind.STANDARD or row.version != 1 or row.previous_id
                   or not row.accepted_at or row.created_at <= execution.refund.created_at for row in accepted)):
        return []
    if len(payments) == 2:
        try:
            for payment in payments:
                _verify_intent(payment.intent, order)
        except ValidationError as exc:
            raise SettlementError('原加购付款意图待核对') from exc
    return accepted


def _verified_cutover_at(receipt, execution, *, allow_paused=False):
    from stores.context import current_store
    from wallet.models import WalletBookWriteGate

    store = current_store()
    result = receipt.conversion_result
    if (not store or not isinstance(result, dict) or result.get('store') != store.slug
            or result.get('coin_units_per_coin') != COIN_HUNDREDTHS or result.get('changed') is not True
            or not execution.termination_processed_at
            or execution.termination_processed_at >= receipt.created_at):
        raise SettlementError('普通退款及加购结算的钱包换算凭证待核对')
    if (allow_paused and receipt.resumed_at is None and receipt.resumed_coin_units is None
            and WalletBookWriteGate.objects.filter(pk=1, paused=True, pause_request_id=receipt.pk).exists()):
        return None
    if (receipt.resumed_coin_units != COIN_HUNDREDTHS or not receipt.resumed_at
            or receipt.created_at > receipt.resumed_at):
        raise SettlementError('普通退款及加购结算的钱包换算凭证待核对')
    return receipt.resumed_at


def _converted_at(order, evidence, *, posting_at=None):
    if not evidence or not evidence.wallet_cutover_id:
        return None
    resumed_at = _verified_cutover_at(evidence.wallet_cutover, evidence.execution)
    handovers = _handovers_for_cutover(order, evidence.execution)
    if not handovers:
        raise SettlementError('普通退款及加购结算的钱包换算凭证待核对')
    paused_at = evidence.wallet_cutover.created_at
    if len(handovers) == 2 or OrderAddonPayment.objects.filter(intent__order=order).count() == 2:
        first_paid_at = evidence.settlement.persons.order_by('settled_at').values_list('settled_at', flat=True).first()
        return_execution = evidence.execution if len(handovers) == 2 and handovers[-1].previous_id else None
        _verify_cutover_handover_times(handovers, paused_at, resumed_at, first_paid_at or posting_at,
                                      return_execution=return_execution)
    prior = evidence.pre_cutover_person
    if prior and (prior.settlement_id != evidence.settlement_id
            or not max(row.accepted_at for row in handovers) <= prior.settled_at < paused_at):
        raise SettlementError('普通退款及加购的换算前到账凭证待核对')
    return resumed_at


def _verify_cutover_handover_times(handovers, paused_at, resumed_at, payout_at, *, return_execution=None):
    from users.receipt_usage_models import PassReceiptUsageEvent
    from .models import OrderAddonFundingRelease, OrderAddonFundingReleaseRun, OrderAddonHandoverDecision

    error = '普通退款及加购的原接替或补资释放时点待核对'
    paused_votes = OrderAddonHandoverDecision.objects.filter(handover__in=handovers, decided_at__gte=paused_at)
    if resumed_at:
        paused_votes = paused_votes.filter(decided_at__lt=resumed_at)
    if (any(row.created_at >= paused_at or row.request_coin_units_per_coin not in (None, LEGACY_COIN_UNITS)
            or (row.accepted_at and ((paused_at <= row.accepted_at and (not resumed_at or row.accepted_at < resumed_at))
                                    or (payout_at and row.accepted_at > payout_at)))
            for row in handovers) or paused_votes.exists()):
        raise SettlementError(error)
    runs = {run.pk: run for run in OrderAddonFundingReleaseRun.objects.filter(
        handover__in=handovers).select_related('handover')}
    if any(not run.handover.accepted_at or run.created_at <= run.handover.accepted_at
           or run.handover.accepted_at < paused_at <= run.created_at
           or (payout_at and run.created_at > payout_at) for run in runs.values()):
        raise SettlementError(error)
    release_before = {}
    if return_execution:
        release_before.update((run.pk, return_execution.refund.created_at)
                              for run in runs.values() if run.handover_id == handovers[0].pk)
        main_run = OrderAddonFundingReleaseRun.objects.filter(negotiation=return_execution).first()
        if main_run:
            runs[main_run.pk] = main_run
            release_before[main_run.pk] = handovers[-1].created_at
        if any(runs[pk].created_at >= bound for pk, bound in release_before.items()):
            raise SettlementError(error)
    releases = {}
    for pk, run_id, receipt_id in OrderAddonFundingRelease.objects.filter(run_id__in=runs).values_list(
            'pk', 'run_id', 'allocation__receipt_id'):
        run = runs[run_id]
        key = ('ordinary-main-refund-release' if run.negotiation_id else 'ordinary-prestart-addon-release'
               if run.ordinary_prestart_snapshot else 'ordinary-refund-addon-handover-release')
        releases[f'{key}:{pk}'] = (run, receipt_id)
    events = {(key, receipt_id): at for key, receipt_id, at in PassReceiptUsageEvent.objects.filter(
        request_key__in=releases, kind='RELEASE').values_list('request_key', 'state_id', 'created_at')}
    for key, (run, receipt_id) in releases.items():
        at = events.get((key, receipt_id))
        bound = release_before.get(run.pk)
        if (at is None or at < run.created_at or run.created_at < paused_at <= at
                or (payout_at and at > payout_at) or (bound and at >= bound)):
            raise SettlementError(error)


def _completed_wallet_cutover():
    from wallet.models import WalletBookPause

    receipts = list(WalletBookPause.objects.filter(conversion_result__changed=True,
        resumed_coin_units=COIN_HUNDREDTHS, resumed_at__isnull=False)[:2])
    if len(receipts) != 1:
        raise SettlementError('普通退款及加购结算缺少原始换算凭证')
    return receipts[0]


def verify_returned_handover_cutover(order, execution, handovers):
    from wallet.models import WalletBookPause, new_wallet_coin_units

    receipts = list(WalletBookPause.objects.filter(conversion_result__changed=True)[:2])
    if not receipts and new_wallet_coin_units() == LEGACY_COIN_UNITS:
        return
    if len(receipts) != 1:
        raise SettlementError('普通退款及加购结算缺少原始换算凭证')
    receipt = receipts[0]
    resumed_at = _verified_cutover_at(receipt, execution, allow_paused=True)
    payout_at = order.providers.filter(settled_at__isnull=False).order_by(
        'settled_at').values_list('settled_at', flat=True).first()
    _verify_cutover_handover_times(handovers, receipt.created_at, resumed_at, payout_at, return_execution=execution)


def verify_returned_handover_release_times(order_ids):
    """Check the wallet pause and use-event clocks without acquiring order locks."""
    from django.core.exceptions import ValidationError as DjangoValidationError
    from .ordinary_refunded_team_handover import legacy_return_pair

    payments = OrderAddonPayment.objects.filter(intent__order_id__in=order_ids,
        handovers__previous_id__isnull=False).select_related('intent__order').distinct()
    for payment in payments:
        order = payment.intent.order
        refunds = list(order.refund_records.filter(amount__gt=0)[:2])
        if len(refunds) != 1:
            continue
        refund = refunds[0]
        pair = legacy_return_pair(order, payment, refund.created_at, allow_pending=True)
        if not pair:
            continue
        execution = NegotiationExecution.objects.filter(refund=refund).first()
        if not execution:
            raise DjangoValidationError('原加购接替缺少主单退款凭证')
        try:
            verify_returned_handover_cutover(order, execution, pair)
        except SettlementError as exc:
            raise DjangoValidationError(str(exc)) from exc


def _require_cash_profiles(profiles, owners):
    from wallet.deposit_amounts import precise_cash_deposit_ready

    for user_id, account_id in owners:
        profile = profiles.get(user_id)
        if not profile or profile.account_id != account_id or not precise_cash_deposit_ready(profile):
            raise SettlementError('跨单位普通退款及加购结算的现金押金待核对')


def verify_converted_handover_submission(order, payment, *, target, proposal=None):
    """Preflight the legacy funding scope that can later settle in the converted wallet."""
    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.db.models import Q
    from django.utils import timezone
    from club_accounts.models import LegacyAccountMap
    from users.models import EscortProfile
    from wallet.services import WalletAddressingError, get_wallet
    from .ordinary_refund_receipt_evidence import verified_shares, verify_legacy_addon_refund_origin

    execution = NegotiationExecution.objects.filter(refund__order=order, proposal__precise_basis__isnull=True).first()
    old_payments = _legacy_payments_for_cutover(order, execution) if execution else []
    previous = payment.handovers.all()
    if proposal is not None:
        previous = previous.exclude(pk=proposal.pk)
    if (not old_payments or old_payments[0].pk != payment.pk or previous.exists() or order.settled_at
            or OrderPointsSettlement.objects.filter(order=order).filter(
                Q(persons__isnull=False) | Q(addon_settlements__isnull=False)).exists()
            or order.transactions.filter(tx_type='INCOME', status='SUCCESS').exists()):
        raise ValidationError('这笔加购暂不支持百分位接替')
    now = timezone.now()
    try:
        converted_at = _verified_cutover_at(_completed_wallet_cutover(), execution)
        if now < converted_at or (proposal is not None and proposal.created_at < converted_at):
            raise SettlementError('接替申请时点早于钱包换算恢复')
        verify_legacy_addon_refund_origin(order, payment, execution, before=proposal.created_at if proposal else now)
        shares = verified_shares(execution)
        if len(shares) != 1 or shares[0].account_id != payment.intent.provider_id:
            raise SettlementError('原主退的加购负责人待核对')
        seats = list(order.providers.select_for_update().order_by('provider_account_id', 'pk'))
        if (len(seats) != 2 or any(not seat.provider_id or seat.settled_at for seat in seats)
                or {seat.provider_account_id for seat in seats} != {payment.intent.provider_id, target.provider_account_id}
                or target.provider_account_id == payment.intent.provider_id):
            raise SettlementError('原两席的加购接替角色或到账状态待核对')
        profiles = {row.user_id: row for row in EscortProfile.objects.select_for_update().filter(
            user_id__in=[seat.provider_id for seat in seats]).order_by('account_id', 'pk')}
        _require_cash_profiles(profiles, ((seat.provider_id, seat.provider_account_id) for seat in seats))
        for seat in seats:
            if not LegacyAccountMap.objects.filter(account_id=seat.provider_account_id, legacy_user_id=seat.provider_id).exists():
                raise SettlementError('接替陪玩的原账号映射待核对')
            wallet = get_wallet(account_id=seat.provider_account_id, user_id=seat.provider_id,
                                for_update=True, create=False, bind_missing=False)
            if wallet is not None and (not wallet.is_active or wallet.coin_units_per_coin != COIN_HUNDREDTHS):
                raise SettlementError('接替陪玩现有钱包与换算凭证不一致')
    except (DjangoValidationError, PointsFundingPlanError, SettlementError, WalletAddressingError) as exc:
        raise ValidationError('原扣退、钱包换算或两席现金押金待核对') from exc


def _capture_cutover(order, evidence, people, now):
    from django.core.exceptions import ValidationError as DjangoValidationError
    from wallet.models import new_wallet_coin_units
    from .ordinary_refunded_team_handover import verify_legacy_vote

    if evidence.wallet_cutover_id or new_wallet_coin_units() == LEGACY_COIN_UNITS:
        return _converted_at(order, evidence)
    handovers = _handovers_for_cutover(order, evidence.execution)
    if not handovers:
        return None
    if len(people) > 1:
        raise SettlementError('普通退款及加购结算已有多席原单位到账')
    handover = handovers[0]
    try:
        verify_legacy_vote(order, handover.payment, handover, evidence.execution.refund_id, verify_completion=True)
    except (DjangoValidationError, PointsFundingPlanError, ValidationError) as exc:
        raise SettlementError('普通退款及加购的原扣退和接替凭证待核对') from exc
    evidence.wallet_cutover = _completed_wallet_cutover()
    if people:
        evidence.pre_cutover_person = people[0]
    converted_at = _converted_at(order, evidence, posting_at=now)
    if now < converted_at:
        raise SettlementError('普通退款及加购的到账时点早于钱包换算恢复')
    if people:
        person = people[0]
        deposits = _pre_cutover_deposits(order, evidence.execution, person, evidence.wallet_cutover)
        _verify_prior_deposit_inventory(person, deposits)
        evidence.pre_cutover_deposits = deposits
    evidence.save(update_fields=['wallet_cutover', 'pre_cutover_person', 'pre_cutover_deposits', 'updated_at'])
    return converted_at


def _pre_cutover_deposits(order, execution, person, cutover):
    from itertools import pairwise

    from django.db.models import Q
    from wallet.models import IncomeHold, RefundDepositIncomeApplication, Transaction
    from .segment_wallet_cutover import legacy_earnings_deposit_pair

    paused_at = cutover.created_at
    addons = person.settlement.addon_settlements.filter(segment_id=person.segment_id).order_by('pk')
    sources = [person, *addons.select_related('income_transaction__wallet')]
    account_id = person.segment.provider_account_id
    pairs = []
    wallet_balance = None
    for source in sources:
        tx = source.income_transaction
        if not tx:
            continue
        if not source.settled_at <= tx.created_at < paused_at or IncomeHold.objects.filter(income_transaction=tx).exists():
            raise SettlementError('换算前陪玩的实际到账时点或冻结状态待核对')
        if wallet_balance is not None and tx.balance_before != wallet_balance:
            raise SettlementError('换算前陪玩的收益余额待核对')
        application = RefundDepositIncomeApplication.objects.select_related('profile').filter(source_transaction=tx).first()
        if application and (application.account_id != account_id
                or application.profile.account_id != account_id or application.profile.user_id != tx.wallet.user_id
                or application.available_amount != tx.amount
                or not tx.created_at <= application.created_at < paused_at):
            raise SettlementError('换算前陪玩的押金补差凭证待核对')
        last_repayment = None
        if application and application.applied_amount:
            repayments, last_repayment = _pre_cutover_gap_repayments(person, application, cutover)
            pairs.extend(repayments)
        elif application and application.repayments.exists():
            raise SettlementError('换算前陪玩的押金补差凭证待核对')
        debit, credit = legacy_earnings_deposit_pair(order, tx, [person.segment_id], cutoff=paused_at,
                                                     after_repayment=last_repayment)
        if debit:
            if (not debit.remark.startswith(f'订单净收益抵扣押金（{order.service_deposit_percent}%，应缴')
                    or credit.remark != '订单净收益抵扣押金'):
                raise SettlementError('换算前陪玩的普通单抵用途待核对')
            pairs.append([tx.pk, debit.pk, credit.pk, -debit.amount])
        wallet_entry = debit or (last_repayment.provider_transaction if last_repayment else tx)
        wallet_balance = wallet_entry.balance_after
    observed = order.transactions.filter(tx_type__in=(Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME))
    observed = observed.filter(Q(wallet__account_id=account_id) | Q(deposit_owner_id=account_id)
                               | Q(deposit_pair__wallet__account_id=account_id))
    # The original refund has already verified any separate debit from the cash deposit.
    original_refund_debits = execution.shares.filter(account_id=account_id, deposit_deficit__source_kind='DIRECT'
        ).values('deposit_deficit__source_store_transaction_id')
    observed = observed.exclude(pk__in=original_refund_debits)
    balances = {pk: (before, after) for pk, before, after in observed.values_list('pk', 'balance_before', 'balance_after')}
    if set(balances) != {pk for pair in pairs for pk in pair[1:3]}:
        raise SettlementError('换算前陪玩存在未归属的押金流水')
    if any(earlier >= later or balances[earlier][1] != balances[later][0]
           for earlier, later in pairwise(pair[2] for pair in pairs)):
        raise SettlementError('换算前陪玩的门店押金流水余额待核对')
    return pairs


def _verify_pre_cutover_gap_origin(gap, source):
    from .ordinary_refund_receipt_evidence import verified_shares

    refund, original = gap.refund, gap.source_store_transaction
    prior_execution = getattr(refund, 'negotiation_execution', None)
    buyer_return = prior_execution.customer_transaction if prior_execution else None
    if (not refund or gap.source_kind != 'DIRECT' or gap.addon_refund_id
            or refund.order_id == source.order_id or refund.order.required_provider_count != 1
            or not buyer_return or prior_execution.proposal.precise_basis is not None
            or buyer_return.coin_units_per_coin != LEGACY_COIN_UNITS
            or gap.coin_units_per_coin != LEGACY_COIN_UNITS
            or not refund.created_at <= original.created_at <= gap.created_at < source.created_at):
        raise ValueError('原单陪退款扣款的金额或时点不一致')
    shares = verified_shares(prior_execution)
    if (len(shares) != 1 or shares[0].deposit_deficit_id != gap.pk
            or shares[0].coin_units_per_coin != LEGACY_COIN_UNITS):
        raise ValueError('原单陪退款承担与押金缺口不一致')
    wallet_debit = shares[0].wallet_transaction
    if wallet_debit and wallet_debit.coin_units_per_coin != LEGACY_COIN_UNITS:
        raise ValueError('原单陪退款钱包扣款单位不一致')


def _pre_cutover_gap_balances(gap, source, cutover):
    from wallet.refund_deposit import cash_repayment_hundredths, income_repayment_hundredths

    opening = paused = gap.amount_hundredths

    def record(entry, amount, *times, first_id=None):
        nonlocal opening, paused
        if (amount <= 0 or (first_id or entry.pk) <= gap.source_store_transaction_id
                or times[0] < gap.created_at or tuple(sorted(times)) != times):
            raise ValueError('原押金补回顺序待核对')
        if entry.pk < source.pk:
            if times[-1] > source.created_at:
                raise ValueError('原押金补回晚于后续收益')
            opening -= amount
        elif times[0] < source.created_at or (first_id and first_id < source.pk):
            raise ValueError('原押金补回早于后续收益')
        if entry.coin_units_per_coin == LEGACY_COIN_UNITS and times[-1] < cutover.created_at:
            paused -= amount
        elif entry.coin_units_per_coin != COIN_HUNDREDTHS or times[0] < cutover.resumed_at:
            raise ValueError('原押金补回单位与停写时点不一致')

    for row in gap.repayments.select_related('application__source_transaction', 'provider_transaction', 'store_transaction'):
        income = row.application.source_transaction
        record(row.store_transaction, income_repayment_hundredths(row), income.created_at,
               row.application.created_at, row.provider_transaction.created_at, row.store_transaction.created_at,
               row.created_at, first_id=income.pk)
    for row in gap.cash_repayments.select_related('topup__platform_transaction'):
        topup = row.topup
        entry = topup.platform_transaction
        record(entry, cash_repayment_hundredths(row), entry.created_at, topup.created_at, row.created_at)
    closed = gap.closed_at
    if (not 0 <= gap.remaining_hundredths <= paused <= opening
            or bool(closed and closed < cutover.created_at) != (paused == 0)
            or (closed and (closed < gap.created_at or cutover.created_at <= closed < cutover.resumed_at))):
        raise ValueError('原押金缺口的停写余额与结清时点不一致')
    return opening, paused


def _pre_cutover_gap_repayments(person, application, cutover):
    from django.db.models import Q
    from wallet.models import RefundDepositDeficit
    from wallet.refund_deposit import _verify_direct_deficit, verify_legacy_paired_gap

    error = '换算前陪玩的原退款押金补回凭证待核对'
    cycle = person.segment.provider_business_cycle
    source = application.source_transaction
    rows = list(application.repayments.select_related('provider_transaction', 'store_transaction__wallet__user')
                .order_by('provider_transaction_id'))
    if not rows or not cycle or source.coin_units_per_coin != LEGACY_COIN_UNITS:
        raise SettlementError(error)
    platform = rows[0].store_transaction.wallet
    next_wallet_entries = source.wallet.transactions.filter(pk__gt=source.pk).order_by('pk')
    if (platform.coin_units_per_coin != COIN_HUNDREDTHS
            or list(next_wallet_entries.values_list('pk', flat=True)[:len(rows)]) != [row.provider_transaction_id for row in rows]):
        raise SettlementError(error)
    gaps = RefundDepositDeficit.objects.filter(Q(profile_id=application.profile_id) | Q(account_id=application.account_id),
        account_business_cycle=cycle, source_store_transaction_id__lt=source.pk).select_related(
        'profile', 'refund__order', 'source_store_transaction').order_by('created_at', 'pk')
    pairs = []
    budget = convert_coin_units(source.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    balance = source.balance_after
    store_balance = None
    try:
        for gap in gaps:
            if not budget:
                break
            if (gap.profile_id, gap.account_id) != (application.profile_id, application.account_id):
                raise ValueError('原押金缺口账号归属不一致')
            if gap.source_kind == 'DIRECT':
                _verify_direct_deficit(gap, platform, lock=False)
            else:
                verify_legacy_paired_gap(gap, source.wallet, platform, lock=False)
            opening, paused = _pre_cutover_gap_balances(gap, source, cutover)
            if not opening:
                continue
            _verify_pre_cutover_gap_origin(gap, source)
            row = rows[len(pairs)] if len(pairs) < len(rows) else None
            amount = min(opening, budget)
            if (not row or row.deficit_id != gap.pk or row.provider_transaction.balance_before != balance
                    or (store_balance is not None and row.store_transaction.balance_before != store_balance)
                    or convert_coin_units(row.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) != amount):
                raise ValueError('原收益未按押金缺口顺序补回')
            balance = row.provider_transaction.balance_after
            store_balance = row.store_transaction.balance_after
            budget -= amount
            pair = [source.pk, row.provider_transaction_id, row.store_transaction_id, row.amount,
                    application.pk, row.pk, gap.pk, gap.source_store_transaction_id]
            # The existing full-repayment receipt already fixes the paused balance at zero.
            if amount != gap.amount_hundredths:
                pair.append(paused)
            pairs.append(pair)
        if len(pairs) != len(rows) or sum(pair[3] for pair in pairs) != application.applied_amount:
            raise ValueError('原押金补回合计与收益不一致')
    except (ValidationError, ValueError, TypeError) as exc:
        raise SettlementError(error) from exc
    return pairs, rows[-1]


def _verify_prior_deposit_inventory(person, deposits):
    from users.models import EscortProfile
    from wallet.cash_deposits import verify_cash_deposit_balance
    from wallet.models import Wallet
    from wallet.precise_earnings_deposit import verify_earnings_deposit_balance

    account_id = person.segment.provider_account_id
    profile = EscortProfile.objects.filter(account_id=account_id).first()
    if not profile or profile.user_id != person.report.provider_id:
        raise SettlementError('换算前陪玩的押金账号归属待核对')
    if not deposits and (profile.deposit_mode != 'EARNINGS' or not profile.deposit_paid_hundredths):
        return
    wallet = Wallet.objects.filter(account_id=account_id).first()
    store_wallet = Wallet.objects.filter(account__isnull=True, user__username=settings.PLATFORM_SYSTEM_USERNAME).first()
    if (profile.deposit_business_cycle != person.segment.provider_business_cycle
            or not wallet or wallet.user_id != profile.user_id or wallet.coin_units_per_coin != COIN_HUNDREDTHS
            or not store_wallet or store_wallet.coin_units_per_coin != COIN_HUNDREDTHS):
        raise SettlementError('换算前陪玩的押金账号或周期待核对')
    try:
        if profile.deposit_mode != 'EARNINGS' and any(len(pair) > 4 for pair in deposits):
            if profile.deposit_mode != 'CASH' or any(len(pair) == 4 for pair in deposits):
                raise ValueError('原退款补差及普通收益抵扣的合并押金待核对')
            verify_cash_deposit_balance(profile, wallet, store_wallet)
        else:
            verify_earnings_deposit_balance(profile, wallet, store_wallet, lock=False)
    except ValueError as exc:
        raise SettlementError('换算前陪玩的已缴押金与原账待核对') from exc


def _verify_paid_people(order, settlement, execution, economics, *, segment_ids=None):
    """Reconcile already released individual income before another release."""
    from datetime import timedelta
    from django.utils import timezone
    from wallet.models import Transaction
    from .addon_settlement import verified_paid_addons
    from .negotiation_settlement import _check_credit

    evidence = getattr(settlement, 'ordinary_refund_addon_evidence', None)
    converted_at = _converted_at(order, evidence)
    units = COIN_HUNDREDTHS if converted_at else LEGACY_COIN_UNITS
    prior = evidence.pre_cutover_person if converted_at else None
    prior_segment_id = prior.segment_id if prior else None
    expected = {row['segment_id']: row for row in economics['people']}
    person_query = settlement.persons.select_for_update().select_related(
        'segment', 'report', 'income_transaction__wallet').order_by('pk')
    if segment_ids is not None:
        person_query = person_query.filter(segment_id__in=segment_ids)
    people = list(person_query)
    assignments = {row.pk: row for row in order.providers.select_for_update()}
    for person in people:
        posted_before_cutover = bool(prior and person.pk == prior.pk)
        person_units = LEGACY_COIN_UNITS if posted_before_cutover else units
        fact = expected.get(person.segment_id)
        assignment = assignments.get(fact['assignment_id']) if fact else None
        report = person.report
        share = execution.shares.filter(account_id=fact['account_id']).first() if fact else None
        if not fact or not assignment:
            raise SettlementError('普通退款已结算陪玩身份凭证待核对')
        from .negotiation_settlement import negotiated_aftersale_start
        start = negotiated_aftersale_start(order, execution, assignment, share)
        if (not fact or not assignment or person.amount != fact['main_income']
                or assignment.provider_account_id != fact['account_id'] or assignment.provider_id != fact['user_id']
                or assignment.settled_at != person.settled_at or not start or person.settled_at < order.completed_at
                or person.settled_at > timezone.now()
                or (converted_at and not posted_before_cutover and person.settled_at < converted_at)
                or person.settled_at < start + timedelta(hours=order.service_aftersale_hours)
                or report_wait_reason(order, report, person.settled_at)
                or assignment_report_error(order, report, assignment, person.settled_at)):
            raise SettlementError('普通退款已结算陪玩的报单或收益凭证异常')
        if share:
            if (share.settled_at != person.settled_at or share.income_transaction_id != person.income_transaction_id
                    or share.settled_report_id != report.pk or share.report_submitted_at != report.submitted_at):
                raise SettlementError('普通退款已结算陪玩的协商凭证异常')
        else:
            saved = execution.unaffected_report_evidence.get(str(assignment.pk))
            if (not isinstance(saved, dict) or saved.get('report_id') != report.pk
                    or saved.get('settled_at') != person.settled_at.isoformat()
                    or saved.get('submitted_at') != report.submitted_at.isoformat()
                    or saved.get('income_transaction_id') != person.income_transaction_id):
                raise SettlementError('普通退款其他陪玩的结算凭证异常')
        credits = list(order.transactions.filter(tx_type=Transaction.TxType.INCOME, status=Transaction.Status.SUCCESS,
            wallet__account_id=fact['account_id'], wallet__user_id=fact['user_id'],
            remark=f'订单收入：{order.order_no}'))
        if (len(credits) != (1 if person.amount else 0) or (credits and
                (credits[0].pk != person.income_transaction_id or (converted_at and credits[0].created_at < person.settled_at)))):
            raise SettlementError('普通退款已结算陪玩的主单流水异常')
        _check_credit(person.income_transaction, order=order,
                      amount=convert_coin_units(person.amount, LEGACY_COIN_UNITS, person_units),
                      account_id=fact['account_id'], user_id=fact['user_id'], units=person_units, lock_legacy_application=False)
        from wallet.models import RefundDepositRecoveryPermit
        permit = RefundDepositRecoveryPermit.objects.filter(zero_ordinary_addon_person=person).first()
        if permit and (person.amount or person.income_transaction_id or permit.account_id != fact['account_id']
                or permit.profile.account_id != fact['account_id'] or permit.order_id != order.pk
                or not permit.closed_at or permit.close_reason != 'ZERO_ADDON_SETTLED'
                or permit.income_application_id or permit.zero_income_settlement_id
                or permit.zero_negotiated_share_id or permit.zero_points_refund_person_id
                or settlement.addon_settlements.filter(segment_id=person.segment_id).exclude(amount=0).exists()):
            raise SettlementError('普通退款及加购的零收益补差凭证异常')
    parts = _parts(economics)
    paid = verified_paid_addons(order, settlement, parts, people, segment_ids=segment_ids,
        legacy_posting_units=units, pre_cutover_segment_id=prior_segment_id,
        incomplete='普通退款已结算陪玩的加购收益凭证不完整')
    if prior and any(person.pk == prior.pk for person in people):
        original = [] if evidence.pre_cutover_deposits is None else evidence.pre_cutover_deposits
        if _pre_cutover_deposits(order, execution, prior, evidence.wallet_cutover) != original:
            raise SettlementError('换算前陪玩的原押金流水与换算凭证不一致')
    if converted_at and segment_ids is None:
        postings = order.transactions.filter(tx_type=Transaction.TxType.INCOME, status=Transaction.Status.SUCCESS)
        recorded = {row.income_transaction_id for row in paid if row.income_transaction_id}
        recorded.update(person.income_transaction_id for person in people if person.income_transaction_id)
        if order.settled_at and settlement.inviter_transaction_id:
            recorded.add(settlement.inviter_transaction_id)
        if set(postings.values_list('pk', flat=True)) != recorded:
            raise SettlementError('普通退款发现未关联或重复收益流水')
        if not order.settled_at and order.transactions.filter(tx_type='SHOP_INCOME', status='SUCCESS').exists():
            raise SettlementError('普通退款发现提前写入的门店收益流水')
    return people


@with_verification_scope
def verify_recorded_locked(order, *, allow_unfunded_followup=False):
    """Read a reservation and posted people without modifying settlement state."""
    from .ordinary_refunded_addon_funding import plan_locked
    from .points_funding_evidence import verified_order_allocations_locked
    from .addon_funding_release import addon_release_totals
    from .financial_lock import lock_order_money
    from .negotiation_execution import _lock_reverse_addon_people
    lock_order_money()
    _lock_reverse_addon_people(order)
    settlement = OrderPointsSettlement.objects.select_for_update().filter(order=order).first()
    if not settlement:
        raise SettlementError('普通退款及加购结算预留缺失')
    try:
        plan = plan_locked(order.pk, _allow_settled=True, _allow_finalized=bool(order.settled_at))
        allocations = verified_order_allocations_locked(order)
        released = addon_release_totals(allocations)
        uses = [(row.pk, row.amount - released[row.pk]) for row in allocations if row.amount > released[row.pk]]
        execution, economics = _economics_locked(order, plan, uses)
    except (PointsFundingPlanError, ValidationError) as exc:
        raise SettlementError('普通退款及加购的资金凭证待核对') from exc
    combined = plan.combined
    expected = (combined.net_coin_units, combined.net_principal_units, combined.planned_provider_external_units,
        combined.net_gift_units, combined.net_compensation_units, plan.required,
        combined.provider_income_units, combined.inviter_income_units, combined.store_income_units)
    recorded = (settlement.paid_units, settlement.principal_units, settlement.recovery_units,
        settlement.gift_units, settlement.compensation_units, settlement.funding_units,
        settlement.provider_units, settlement.inviter_units, settlement.store_units)
    evidence = OrderOrdinaryRefundAddonSettlementEvidence.objects.select_for_update().filter(settlement=settlement).first()
    from .ordinary_followup_capability import stage_enabled
    if ((plan.remaining and not (allow_unfunded_followup and stage_enabled(
                'ORDINARY_ADDON_FOLLOWUP_UNFUNDED_INTERNAL_TESTING')))
            or plan.releasable or sum(amount for _, amount in uses) != plan.allocated
            or settlement.redemption_id or recorded != expected or settlement.collected_units != combined.collected_units
            or list(settlement.funding_uses.order_by('allocation_id').values_list('allocation_id', 'amount')) != uses
            or not evidence or evidence.execution_id != execution.pk or evidence.facts != economics
            or evidence.facts_hash != _digest(evidence.facts)):
        raise SettlementError('普通退款及加购结算凭证不一致')
    people = _verify_paid_people(order, settlement, execution, economics)
    if plan.remaining and people:
        raise SettlementError('整单补资不足时存在已结算陪玩')
    if order.settled_at:
        _verify_destinations(order, settlement, execution, economics, people)
    elif (settlement.finalized_at or settlement.inviter_transaction_id or settlement.store_transaction_id
          or evidence.rounding_transaction_id
          or order.addon_refunds.filter(rounding_transaction__isnull=False).exists()
          or execution.finalized_at or execution.inviter_transaction_id or execution.shop_transaction_id
          or execution.rounding_transaction_id):
        raise SettlementError('普通退款及加购的最终结算状态异常')
    return settlement, people


def _verify_destinations(order, settlement, execution, economics, people):
    """Final settlement is valid only when every real destination is reconciled."""
    from django.db.models import Q
    from wallet.models import Transaction
    from .negotiation_settlement import _check_credit
    evidence = OrderOrdinaryRefundAddonSettlementEvidence.objects.select_for_update().get(settlement=settlement)
    converted_at = _converted_at(order, evidence)
    units = COIN_HUNDREDTHS if converted_at else LEGACY_COIN_UNITS
    addon_refunds = list(order.addon_refunds.select_related('rounding_transaction').order_by('pk'))
    rounding = execution.rounding_to_store_units + sum(row.rounding_surplus for row in addon_refunds)
    if rounding > settlement.store_units:
        raise SettlementError('退款取整差额资金待核对')
    addon_contribution = retained_addon_contribution(economics)
    if (not order.settled_at or settlement.finalized_at != order.settled_at
            or execution.finalized_at != order.settled_at or len(people) != len(economics['people'])
            or settlement.inviter_transaction_id != execution.inviter_transaction_id
            or settlement.store_transaction_id != execution.shop_transaction_id
            or evidence.rounding_transaction_id != execution.rounding_transaction_id
            or order.settlement_store_funding != settlement.funding_units
            or order.settlement_addon_contribution != addon_contribution
            or (converted_at and settlement.finalized_at < converted_at)):
        raise SettlementError('普通退款及加购的最终结算凭证不完整')
    inviter_tx = settlement.inviter_transaction
    if (converted_at and inviter_tx and (not order.inviter_account_id
            or inviter_tx.wallet.account_id != order.inviter_account_id or inviter_tx.wallet.user_id != order.inviter_id)):
        raise SettlementError('跨单位推荐佣金的收款钱包归属待核对')
    _check_credit(inviter_tx, order=order,
                  amount=convert_coin_units(settlement.inviter_units, LEGACY_COIN_UNITS, units),
                  account_id=order.inviter_account_id, user_id=order.inviter_id, units=units)
    store_credits = [(settlement.store_transaction, settlement.store_units - rounding),
                     (evidence.rounding_transaction, execution.rounding_to_store_units)]
    store_credits.extend((refund.rounding_transaction, refund.rounding_surplus) for refund in addon_refunds)
    for tx, amount in store_credits:
        _check_credit(tx, order=order, amount=convert_coin_units(amount, LEGACY_COIN_UNITS, units),
                      kind='SHOP_INCOME', platform=True, units=units)
    if converted_at and ((inviter_tx and inviter_tx.created_at < settlement.finalized_at)
            or any(tx and tx.created_at < settlement.finalized_at for tx, _ in store_credits)):
        raise SettlementError('普通退款及加购的门店或推荐收入到账时点待核对')
    if settlement.inviter_transaction_id and order.inviter_account_id:
        from club_accounts.models import ClubAccount
        if ClubAccount.objects.filter(pk=order.inviter_account_id, account_type=ClubAccount.AccountType.BOSS).exists():
            from engagement.models import PointFundingLot
            lot = PointFundingLot.objects.filter(account_id=order.inviter_account_id,
                    source_key=f'negotiation-referral:{execution.pk}', kind=PointFundingLot.Kind.PREPAID).first()
            if (not lot or lot.remaining > convert_coin_units(settlement.inviter_units, LEGACY_COIN_UNITS, lot.coin_units_per_coin)
                    or (converted_at and lot.coin_units_per_coin != units)):
                raise SettlementError('普通退款推荐佣金本金来源待核对')
    actual = set(order.transactions.filter(status=Transaction.Status.SUCCESS).filter(
        Q(tx_type=Transaction.TxType.SHOP_INCOME) |
        Q(tx_type=Transaction.TxType.INCOME, remark=f'推荐分佣：{order.order_no}')).values_list('pk', flat=True))
    expected = {pk for pk in (settlement.inviter_transaction_id, settlement.store_transaction_id,
                              evidence.rounding_transaction_id) if pk}
    expected.update(row.rounding_transaction_id for row in addon_refunds if row.rounding_transaction_id)
    if actual != expected:
        raise SettlementError('普通退款门店或推荐收入流水异常')


def reserve_locked(order, *, allow_unfunded_followup=False):
    """Record a balanced whole-order reservation without paying any person.

    All allocations belong to the same store and are revalidated under locks;
    subsequent income posting must verify these facts again before release.
    """
    from .ordinary_followup_capability import stage_enabled
    require_order_funding_access(order)
    if (not transaction.get_connection().in_atomic_block
            or not (_production_order(order) or getattr(settings, 'ORDINARY_REFUNDED_ADDON_SETTLEMENT_INTERNAL_TESTING', False))):
        raise SettlementError('普通退款及加购的整单结算尚未开放')
    from .ordinary_refunded_addon_funding import plan_locked
    from .points_funding_evidence import verified_order_allocations_locked
    from .addon_funding_release import addon_release_totals
    from .financial_lock import lock_order_money
    from .negotiation_execution import _lock_reverse_addon_people
    lock_order_money()
    _lock_reverse_addon_people(order)
    settlement = OrderPointsSettlement.objects.select_for_update().filter(order=order).first()
    if settlement:
        from .models import OrdinaryRefundedAddonPaidRevision
        pending = list(OrdinaryRefundedAddonPaidRevision.objects.filter(settlement=settlement)
                       .select_related('run', 'refund').order_by('pk'))
        current_evidence = getattr(settlement, 'ordinary_refund_addon_evidence', None)
        if current_evidence:
            matching = [row for row in pending if isinstance(row.snapshot, dict)
                        and row.snapshot.get('before_hash') == current_evidence.facts_hash
                        and row.snapshot.get('before_facts') == current_evidence.facts]
            if len(matching) > 1:
                raise SettlementError('存在多个未修订的已付退款版本')
            if matching:
                from .ordinary_refunded_addon_paid_revision import advance_locked
                try:
                    if not advance_locked(order, matching[0]):
                        return None
                    settlement.refresh_from_db()
                except ValidationError as exc:
                    raise SettlementError('已付退款后的结算清单待核对') from exc
    has_paid_people = bool(settlement and settlement.persons.exists())
    try:
        plan = plan_locked(order.pk, _allow_settled=has_paid_people)
        if plan.releasable or (plan.remaining and not allow_unfunded_followup):
            return None
        allocations = verified_order_allocations_locked(order)
        released = addon_release_totals(allocations)
    except (PointsFundingPlanError, ValidationError) as exc:
        raise SettlementError('普通退款及加购的补资凭证待核对') from exc
    uses = [(row.pk, row.amount - released[row.pk]) for row in allocations if row.amount > released[row.pk]]
    if (sum(amount for _, amount in uses) != plan.allocated or plan.allocated > plan.required
            or (plan.remaining and (has_paid_people or not allow_unfunded_followup
                or not stage_enabled('ORDINARY_ADDON_FOLLOWUP_UNFUNDED_INTERNAL_TESTING')))):
        raise SettlementError('普通退款及加购的补资分配不一致')
    combined = plan.combined
    facts = (combined.net_coin_units, combined.net_principal_units, combined.planned_provider_external_units,
             combined.net_gift_units, combined.net_compensation_units, plan.required,
             combined.provider_income_units, combined.inviter_income_units, combined.store_income_units)
    if (combined.net_coin_units < 10 and not (
            combined.net_coin_units == 0
            and (_production_order(order)
                 or getattr(settings, 'ORDINARY_FULL_REFUND_ZERO_SETTLEMENT_INTERNAL_TESTING', False))
            and not plan.addon_history)):
        raise SettlementError('零实付的普通退款及加购结算尚未接通')
    try:
        execution, economics = _economics_locked(order, plan, uses)
    except ValidationError as exc:
        raise SettlementError('普通退款及加购的陪玩份额待核对') from exc
    if settlement:
        stored = (settlement.paid_units, settlement.principal_units, settlement.recovery_units,
                  settlement.gift_units, settlement.compensation_units, settlement.funding_units,
                  settlement.provider_units, settlement.inviter_units, settlement.store_units)
        existing_uses = list(settlement.funding_uses.order_by('allocation_id').values_list('allocation_id', 'amount'))
        if (settlement.redemption_id or settlement.finalized_at or settlement.inviter_transaction_id
                or settlement.store_transaction_id or (not has_paid_people and settlement.addon_settlements.exists())):
            raise SettlementError('普通退款及加购的结算预留已变化，请先核对')
        if has_paid_people and (stored != facts or settlement.collected_units != combined.collected_units or existing_uses != uses):
            raise SettlementError('部分陪玩已结算，后续资金变化尚待核对')
        if stored == facts and existing_uses != uses:
            raise SettlementError('普通退款及加购的补资使用记录待核对')
        # Nothing has been paid yet: a verified change to add-on refunds or
        # funding can safely replace the pending reservation.
        if stored != facts or settlement.collected_units != combined.collected_units:
            (settlement.paid_units, settlement.principal_units, settlement.recovery_units,
             settlement.gift_units, settlement.compensation_units, settlement.funding_units,
             settlement.provider_units, settlement.inviter_units, settlement.store_units) = facts
            settlement.collected_units = combined.collected_units
            settlement.save(update_fields=['paid_units', 'principal_units', 'recovery_units', 'gift_units', 'collected_units',
                'compensation_units', 'funding_units', 'provider_units', 'inviter_units', 'store_units'])
        if existing_uses != uses:
            settlement.funding_uses.all().delete()
            OrderPointsSettlementFunding.objects.bulk_create([
                OrderPointsSettlementFunding(settlement=settlement, allocation_id=pk, amount=amount)
                for pk, amount in uses])
    else:
        settlement = OrderPointsSettlement.objects.create(order=order, redemption=None,
            paid_units=facts[0], principal_units=facts[1], recovery_units=facts[2], gift_units=facts[3],
            compensation_units=facts[4], funding_units=facts[5], provider_units=facts[6],
            inviter_units=facts[7], store_units=facts[8], collected_units=combined.collected_units)
        OrderPointsSettlementFunding.objects.bulk_create([
            OrderPointsSettlementFunding(settlement=settlement, allocation_id=pk, amount=amount) for pk, amount in uses])
    evidence = OrderOrdinaryRefundAddonSettlementEvidence.objects.select_for_update().filter(settlement=settlement).first()
    digest = _digest(economics)
    if evidence:
        if evidence.execution_id != execution.pk or evidence.facts_hash != _digest(evidence.facts):
            raise SettlementError('普通退款及加购的收益凭证待核对')
        if evidence.facts != economics:
            if has_paid_people:
                raise SettlementError('部分陪玩已结算，后续收益变化尚待核对')
            evidence.facts, evidence.facts_hash = economics, digest
            evidence.save(update_fields=['facts', 'facts_hash', 'updated_at'])
    else:
        OrderOrdinaryRefundAddonSettlementEvidence.objects.create(settlement=settlement, execution=execution,
                                                                    facts=economics, facts_hash=digest)
    if has_paid_people:
        _verify_paid_people(order, settlement, execution, economics)
    return settlement


def settle_due_locked(order, *, trace_id=None):
    """Release each matured person's main and add-on income exactly once."""
    from datetime import timedelta
    from django.utils import timezone
    from club_accounts.models import LegacyAccountMap
    from common.logging_utils import new_trace_id
    from users.models import EscortProfile
    from wallet.models import ProviderReport, Transaction
    from .models import OrderSegmentFinancialSnapshot
    from .services import _credit_wallet, finish_provider_settlement

    if not (_production_order(order) or getattr(settings, 'ORDINARY_REFUNDED_ADDON_PERSON_POSTING_INTERNAL_TESTING', False)):
        raise SettlementError('普通退款及加购的逐人收益结算尚未开放')
    if order.settled_at:
        # A completed whole-order settlement is an idempotent replay, but
        # only after its actual per-person and final destination postings have
        # been reconciled.  Do not enter the mutable reservation path again.
        verify_recorded_locked(order)
        return []
    settlement = reserve_locked(order)
    if not settlement:
        return []
    evidence = settlement.ordinary_refund_addon_evidence
    execution, economics = evidence.execution, evidence.facts
    people = _verify_paid_people(order, settlement, execution, economics)
    paid_segments = {person.segment_id for person in people}
    snapshots = {row.segment_id: row for row in OrderSegmentFinancialSnapshot.objects.select_for_update()
                 .filter(segment_id__in=[item['segment_id'] for item in economics['people']]).select_related('segment')}
    assignments = {row.pk: row for row in order.providers.select_for_update().order_by('pk')}
    reports = {row.provider_account_id: row for row in ProviderReport.objects.select_for_update().filter(order=order)}
    cases = list(order.aftersales.filter(status='OPEN'))
    now, trace_id = timezone.now(), trace_id or new_trace_id()
    parts, eligible = _parts(economics), []
    for fact in economics['people']:
        if fact['segment_id'] in paid_segments:
            continue
        assignment = assignments.get(fact['assignment_id'])
        snapshot = snapshots.get(fact['segment_id'])
        report = reports.get(fact['account_id'])
        share = execution.shares.filter(account_id=fact['account_id']).first()
        if (not assignment or not snapshot or assignment.settled_at
                or not LegacyAccountMap.objects.filter(account_id=fact['account_id'], legacy_user_id=fact['user_id']).exists()
                or order.transactions.filter(tx_type=Transaction.TxType.INCOME, status=Transaction.Status.SUCCESS,
                    wallet__account_id=fact['account_id'], remark=f'订单收入：{order.order_no}').exists()):
            raise SettlementError('普通退款待结算陪玩的身份或流水待核对')
        from .negotiation_settlement import negotiated_aftersale_start
        start = negotiated_aftersale_start(order, execution, assignment, share)
        if not start or now < order.completed_at or settlement_wait_reason(
                order, report, account_id=fact['account_id'], open_cases=cases, now=now,
                deadline=start + timedelta(hours=order.service_aftersale_hours)):
            continue
        if (assignment.provider_id != fact['user_id'] or assignment.provider_account_id != fact['account_id']
                or assignment_report_error(order, report, assignment, now)):
            raise SettlementError('普通退款待结算陪玩的报单凭证待核对')
        eligible.append((fact, assignment, snapshot, report, share))
    converted_at = _capture_cutover(order, evidence, people, now) if eligible else _converted_at(order, evidence)
    units = COIN_HUNDREDTHS if converted_at else LEGACY_COIN_UNITS
    profile_facts = [item[0] for item in eligible]
    if converted_at and eligible:
        profile_facts = [fact for fact in economics['people'] if fact['segment_id'] not in paid_segments]
    profiles = {row.user_id: row for row in EscortProfile.objects.select_for_update().filter(
        user_id__in=[fact['user_id'] for fact in profile_facts]).order_by('account_id', 'pk')}
    if converted_at and eligible:
        _require_cash_profiles(profiles, ((fact['user_id'], fact['account_id']) for fact in profile_facts))
        _verify_paid_people(order, settlement, execution, economics)
    settled = []
    for fact, assignment, snapshot, report, share in eligible:
        profile = profiles.get(fact['user_id'])
        if not profile or profile.account_id != fact['account_id']:
            raise SettlementError('普通退款陪玩资料待核对')
        permit = check_refund_recovery(profile, '普通退款押金缺口或补差机会尚未接通')
        person = settle_refunded_person(order, settlement, parts, snapshot=snapshot, assignment=assignment,
            report=report, profile=profile, amount=fact['main_income'], now=now, units=units,
            event='order.ordinary_refund_addon_settle.provider', trace_id=trace_id)
        income = person.income_transaction
        if permit and not fact['main_income'] and not any(
                part.provider_account_id == fact['account_id'] and part.provider_income_units for part in parts):
            from wallet.refund_recovery_order import close_for_zero_ordinary_addon
            close_for_zero_ordinary_addon(profile, person)
        if share:
            share.settled_at, share.income_transaction = now, income
            share.settled_report, share.report_submitted_at = report, report.submitted_at
            share.save(update_fields=['settled_at', 'income_transaction', 'settled_report', 'report_submitted_at'])
        else:
            execution.unaffected_report_evidence = {**execution.unaffected_report_evidence,
                str(assignment.pk): {'report_id': report.pk, 'submitted_at': report.submitted_at.isoformat(),
                    'settled_at': now.isoformat(), 'income_transaction_id': income.pk if income else None}}
            execution.save(update_fields=['unaffected_report_evidence'])
        settled.append(fact['user_id'])
    if settled:
        finish_provider_settlement(order, settled, [item[0]['account_id'] for item in eligible])
        from .notifier import notify_report_update
        for _, _, _, report, _ in eligible:
            transaction.on_commit(lambda report=report: notify_report_update(report))
    if ((_production_order(order) or getattr(settings, 'ORDINARY_REFUNDED_ADDON_FINALIZE_INTERNAL_TESTING', False))
            and not cases and settlement.persons.count() == len(economics['people'])):
        from django.db.models import Q
        people = _verify_paid_people(order, settlement, execution, economics)
        if (order.transactions.filter(status=Transaction.Status.SUCCESS, reversal_of__isnull=True).filter(
                Q(tx_type=Transaction.TxType.SHOP_INCOME) |
                Q(tx_type=Transaction.TxType.INCOME, remark=f'推荐分佣：{order.order_no}')).exists()
                or settlement.finalized_at or execution.finalized_at or order.settled_at):
            raise SettlementError('普通退款及加购已有最终结算流水')
        if settlement.inviter_units and (not (order.inviter_id or order.inviter_account_id)
                or (converted_at and not (order.inviter_id and order.inviter_account_id))):
            raise SettlementError('普通退款推荐人身份待核对')
        settlement.inviter_transaction = _credit_wallet(order=order,
            amount=convert_coin_units(settlement.inviter_units, LEGACY_COIN_UNITS, units),
            tx_type=Transaction.TxType.INCOME, remark=f'推荐分佣：{order.order_no}',
            event='order.ordinary_refund_addon_settle.inviter', trace_id=trace_id, verify_fee_at_close=True,
            user_id=order.inviter_id, account_id=order.inviter_account_id, coin_units_per_coin=units)
        if settlement.inviter_transaction_id and order.inviter_account_id:
            from club_accounts.models import ClubAccount
            if ClubAccount.objects.filter(pk=order.inviter_account_id, account_type=ClubAccount.AccountType.BOSS).exists():
                from engagement.models import PointFundingLot
                PointFundingLot.objects.create(account_id=order.inviter_account_id,
                    source_key=f'negotiation-referral:{execution.pk}', kind=PointFundingLot.Kind.PREPAID,
                    remaining=settlement.inviter_transaction.amount, coin_units_per_coin=units)
        evidence = OrderOrdinaryRefundAddonSettlementEvidence.objects.select_for_update().get(settlement=settlement)
        addon_refunds = list(order.addon_refunds.select_for_update().order_by('pk'))
        rounding = execution.rounding_to_store_units + sum(row.rounding_surplus for row in addon_refunds)
        if rounding > settlement.store_units or evidence.rounding_transaction_id or any(row.rounding_transaction_id for row in addon_refunds):
            raise SettlementError('退款取整差额资金待核对')
        settlement.store_transaction = _credit_wallet(order=order,
            amount=convert_coin_units(settlement.store_units - rounding, LEGACY_COIN_UNITS, units),
            tx_type=Transaction.TxType.SHOP_INCOME, remark=f'平台收入：{order.order_no}',
            event='order.ordinary_refund_addon_settle.store', trace_id=trace_id, platform=True,
            coin_units_per_coin=units)
        evidence.rounding_transaction = _credit_wallet(order=order,
            amount=convert_coin_units(execution.rounding_to_store_units, LEGACY_COIN_UNITS, units),
            tx_type=Transaction.TxType.SHOP_INCOME, remark=f'退款取整差额：{order.order_no}',
            event='order.ordinary_refund_addon_settle.rounding', trace_id=trace_id, platform=True,
            coin_units_per_coin=units)
        evidence.save(update_fields=['rounding_transaction', 'updated_at'])
        for refund in addon_refunds:
            refund.rounding_transaction = _credit_wallet(order=order,
                amount=convert_coin_units(refund.rounding_surplus, LEGACY_COIN_UNITS, units),
                tx_type=Transaction.TxType.SHOP_INCOME, remark=f'加购退款取整差额：{order.order_no}（退款 {refund.pk}）',
                event='order.ordinary_refund_addon_settle.addon_rounding', trace_id=trace_id, coin_units_per_coin=units,
                platform=True)
            refund.save(update_fields=['rounding_transaction'])
        settlement.finalized_at = now
        settlement.save(update_fields=['inviter_transaction', 'store_transaction', 'finalized_at'])
        execution.inviter_transaction, execution.shop_transaction = settlement.inviter_transaction, settlement.store_transaction
        execution.rounding_transaction = evidence.rounding_transaction
        execution.finalized_at = now
        execution.save(update_fields=['inviter_transaction', 'shop_transaction', 'rounding_transaction', 'finalized_at'])
        order.settlement_store_funding = settlement.funding_units
        order.settlement_addon_contribution = retained_addon_contribution(economics)
        order.settled_at = now
        order.save(update_fields=['settlement_store_funding', 'settlement_addon_contribution', 'settled_at'])
        _verify_destinations(order, settlement, execution, economics, people)
        if (settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED and not evidence.wallet_cutover_id
                and execution.proposal.precise_basis is None):
            from .platform_service_fee import _original_cash_payment, record_at_settlement, record_negotiated_fees
            if (order.required_provider_count == 2 and not economics['addon_history'] and execution.refund_id
                    and 0 < execution.refund.amount < order.amount
                    and order.funding_allocations.order_by().values('kind').distinct().count() > 1):
                payment = _original_cash_payment(order)
                if payment is not None:
                    record_at_settlement(order, payment, now, prior_refunds=(execution.refund,))
            else:
                record_negotiated_fees(order)
        if settlement.inviter_transaction_id:
            from .referral import verify_fee
            verify_fee(order, order.amount - (execution.refund.amount if execution.refund_id else 0))
    return settled
