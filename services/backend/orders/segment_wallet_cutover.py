"""Tie new wallet credits to an unchanged legacy segment settlement plan."""

from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import verified_sources
from engagement.models import DefaultPaymentPointsSnapshot
from wallet.models import (PreciseEarningsDeposit, RefundDepositDeficit, RefundDepositRecoveryPermit,
                           Transaction, new_wallet_coin_units)
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS
from wallet.settlement_clocks import record, require_clock, verify as verify_clock

from .models import OrderParticipationSegment, OrderPlatformSubsidy, OrderSegmentFinancialCoverage
from .settlement import SettlementError

POINTS_ADDON_CUTOVER = 3


def _original_principal(order):
    from .negotiation_zero import marked_execution_id
    from .points_service_payment import needs_integrated_processing
    from .principal_segments import enabled_for_order

    if (order.settlement_mode != order.SettlementMode.REPORT_APPROVAL or order.is_gift_snapshot
            or order.amount <= 0 or order.original_amount != order.amount or order.source_order_id
            or not order.customer_account_id or not order.business_cycle or order.inviter_account_id
            or order.inviter_id or order.inviter_commission or order.payment_status != order.PaymentStatus.PAID
            or needs_integrated_processing(order) or order.refund_records.exists() or marked_execution_id(order)
            or order.transactions.filter(status=Transaction.Status.SUCCESS,
                tx_type__in=(Transaction.TxType.REFUND, Transaction.TxType.EARNINGS_FREEZE,
                             Transaction.TxType.EARNINGS_RELEASE)).exists()
            or order.addon_intents.filter(payment__isnull=False).exists()
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or not OrderSegmentFinancialCoverage.objects.filter(attribution__order=order,
                source='WALLET_NO_POINTS', deal_amount=order.amount).exists()):
        return None
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet')[:2])
    if len(payments) != 1:
        return None
    payment = payments[0]
    if (payment.coin_units_per_coin != LEGACY_COIN_UNITS or payment.amount != -order.amount
            or payment.status != Transaction.Status.SUCCESS or payment.wallet.account_id != order.customer_account_id
            or payment.wallet.user_id != order.customer_id or payment.balance_after < 0
            or payment.balance_before + payment.amount != payment.balance_after
            or payment.reversal_of_id or payment.reversals.exists()):
        return None
    if order.funding_terms is not None:
        if (not isinstance(order.funding_terms, dict)
                or order.funding_terms.get('coin_units_per_coin', LEGACY_COIN_UNITS) != LEGACY_COIN_UNITS
                or not enabled_for_order(order)):
            return None
        source_kind = 'selected'
        sources = list(order.funding_allocations.order_by('pk').values_list('pk', 'lot_id', 'amount'))
    else:
        snapshot = DefaultPaymentPointsSnapshot.objects.filter(order=order, coin_units_per_coin=LEGACY_COIN_UNITS).first()
        if not snapshot or order.funding_allocations.exists():
            return None
        try:
            rows = verified_sources(order, snapshot, lock=False)
        except (ValidationError, ValueError):
            return None
        if any(row.kind != 'PREPAID' or row.refunded_amount for row in rows):
            return None
        source_kind = 'default'
        sources = [(row.pk, row.allocation.lot_id, row.amount) for row in rows]
    return {'payment_id': payment.pk, 'payment_units': payment.coin_units_per_coin,
            'paid_amount': -payment.amount, 'payment_at': payment.created_at.isoformat(),
            'buyer_account_id': order.customer_account_id,
            'buyer_cycle': order.business_cycle, 'source_kind': source_kind, 'sources': [list(row) for row in sources]}


def supports_cutover(order):
    return _original_principal(order) is not None


def _points_refund(order, manifest):
    from .models import OrderPointsRefund
    from .points_service_refund import verify_refund_history_locked
    from .points_transfer_wallet_refund import MARKER

    terms = manifest.plan.get('points_funding', {})
    if not isinstance(terms, dict):
        raise SettlementError('积分转单的结算资金清单待核对')
    posting_id = terms.get('refund_posting_id')
    if not posting_id or terms.get('addons'):
        return None
    proof = OrderPointsRefund.objects.filter(redemption__order=order, negotiation_posting__pk=posting_id).select_related(
        'refund', 'redemption__payment', 'negotiation_posting__funding_release_evidence').first()
    if not proof or not isinstance(proof.refund.benefit_effects, dict) or MARKER not in proof.refund.benefit_effects:
        return None
    try:
        if verify_refund_history_locked(proof.refund_id).pk != proof.pk:
            raise SettlementError('积分转单的原退款流水待核对')
    except ValidationError as exc:
        raise SettlementError('积分转单的原退款流水待核对') from exc
    release = getattr(proof.negotiation_posting, 'funding_release_evidence', None)
    if not release or not proof.negotiation_posting.termination_processed_at:
        raise SettlementError('积分转单的结案或补资释放待核对')
    return {'posting_id': posting_id, 'refund_id': proof.refund_id, 'credit_id': proof.coin_transaction_id,
            'payment_at': proof.redemption.payment.created_at.isoformat(), 'release_id': release.pk,
            'release_hash': release.evidence_hash,
            'terminated_at': proof.negotiation_posting.termination_processed_at.isoformat()}


def _points_room_addon(order, manifest, *, pause_id=None):
    from stores.context import current_store
    from wallet.models import WalletBookPause
    from .models import OrderAddonPayment, OrderOriginalShareTransfer, OrderPointsRedemption
    from .points_service_payment import verify_original_payment

    terms = manifest.plan.get('points_funding')
    if (not isinstance(terms, dict) or not terms.get('addons') or not order.room_required_snapshot
            or order.prestart_handoffs.exists()):
        return None
    payments = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent', 'buyer_transaction')[:2])
    transfers = list(OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order)[:2])
    if len(payments) != 1 or len(transfers) != 1:
        return None
    payment, transfer = payments[0], transfers[0]
    if payment.coin_units_per_coin != LEGACY_COIN_UNITS:
        return None
    has_main_refund = order.refund_records.exists()
    has_addon_refund = order.addon_refunds.exists()
    if has_main_refund and not has_addon_refund:
        return None
    event = (_room_addon_refund(order, manifest, payment) if has_addon_refund else _room_addon_handover(payment, transfer))
    if not event:
        return None
    event_proof, event_at = event
    if has_main_refund:
        main_proof, event_at = _room_main_refund(order, manifest, payment, event_proof, event_at)
        event_proof.update(main_proof)
    receipts = WalletBookPause.objects.filter(conversion_result__changed=True,
        resumed_coin_units=COIN_HUNDREDTHS, resumed_at__isnull=False)
    pauses = list((receipts.filter(pk=pause_id) if pause_id else receipts)[:2])
    redemption = OrderPointsRedemption.objects.filter(order=order).select_related('payment__wallet', 'ledger').first()
    store = current_store()
    if len(pauses) != 1 or not redemption or not store:
        raise SettlementError('积分加购缺少本店钱包换算或原实付凭证')
    pause = pauses[0]
    if (pause.conversion_result.get('store') != store.slug
            or pause.conversion_result.get('coin_units_per_coin') != COIN_HUNDREDTHS
            or not redemption.payment.created_at <= payment.buyer_transaction.created_at
            <= event_at < pause.created_at <= pause.resumed_at):
        raise SettlementError('积分加购的原付款、售后或本店钱包换算时间待核对')
    try:
        if verify_original_payment(order, redemption) != LEGACY_COIN_UNITS:
            raise SettlementError('积分加购的原付款单位待核对')
    except ValidationError as exc:
        raise SettlementError('积分加购的原付款凭证待核对') from exc
    return ({'redemption_id': redemption.pk, 'payment_at': redemption.payment.created_at.isoformat(),
             'addon_payment_id': payment.pk, 'transfer_id': transfer.pk, **event_proof,
             'pause_id': pause.pk, 'resumed_at': pause.resumed_at.isoformat()}, pause.created_at)


def _room_addon_handover(payment, transfer):
    from .models import OrderAddonHandover

    handovers = list(payment.handovers.all()[:2])
    if len(handovers) != 1 or payment.intent.segment_id != transfer.previous_segment_id:
        return None
    handover = handovers[0]
    if (handover.kind != OrderAddonHandover.Kind.STANDARD or handover.status != 'ACCEPTED'
            or handover.version != 1 or handover.previous_id or handover.target_segment_id != transfer.next_segment_id
            or not handover.accepted_at):
        return None
    if not payment.buyer_transaction.created_at < transfer.created_at <= handover.created_at <= handover.accepted_at:
        raise SettlementError('积分加购的原付款或接替时间待核对')
    return {'handover_id': handover.pk}, handover.accepted_at


def _room_closed_episode(proposal, payment, *, addon_payment_id, status):
    from .addon_refund import case_opening_records

    case, opened_at = proposal.case, proposal.case_opened_at
    error = '积分加购的原退款、结案或补资凭证待核对'
    try:
        openings = case_opening_records(case, addon_payment_id, proposal.case_request_id, opened_at) if opened_at else []
    except ValidationError as exc:
        raise SettlementError(error) from exc
    if (len(openings) != 1 or openings[0].get('affected_segment_ids') != [payment.intent.segment_id]
            or openings[0].get('affected_provider_account_ids') != [payment.intent.provider_id]):
        raise SettlementError(error)
    later = case.history[case.history.index(openings[0]) + 1:]
    next_index = next((index for index, row in enumerate(later) if row.get('status') == 'OPEN'), len(later))
    next_open = later[next_index] if next_index < len(later) else None
    resolved = [row for row in later[:next_index] if row.get('status') == status
        and row.get('created_at') == opened_at.isoformat() and row.get('client_request_id') == proposal.case_request_id
        and row.get('addon_payment_id') == addon_payment_id and row.get('affected_segment_ids') == [payment.intent.segment_id]
        and row.get('affected_provider_account_ids') == [payment.intent.provider_id]
        and type(row.get('operator_id')) is int and row['operator_id'] > 0]
    try:
        resolved_at = parse_datetime(resolved[0]['resolved_at']) if len(resolved) == 1 else None
        next_opened_at = parse_datetime(next_open['created_at']) if next_open is not None else None
    except (KeyError, TypeError, ValueError):
        resolved_at = next_opened_at = None
    current_episode = (case.created_at, case.client_request_id) == (opened_at, proposal.case_request_id)
    if (not resolved_at or resolved_at.utcoffset() is None
            or (current_episode and (case.status, case.resolved_at, case.operator_id)
                != (status, resolved_at, resolved[0]['operator_id']))
            or (next_open is not None and (not next_opened_at or next_opened_at.utcoffset() is None
                                          or not resolved_at < next_opened_at <= case.created_at))
            or (not current_episode and not next_opened_at)):
        raise SettlementError(error)
    return resolved_at, resolved[0]['operator_id']


def _room_addon_refund(order, manifest, payment):
    from .addon_funding_release import verify_run
    from .addon_refund import _execution_receipt
    from .addon_refund_execution import _verify_refund_audit
    from .points_transfer_refund_access import room_direct_addon_refund

    refund = room_direct_addon_refund(order)
    if not refund or refund.payment_id != payment.pk:
        return None
    proposal = refund.proposal
    resolved_at, resolver_id = _room_closed_episode(proposal, payment, addon_payment_id=payment.pk, status='RESOLVED')
    run = refund.funding_release_run
    if (not proposal.accepted_at
            or not proposal.case_opened_at <= proposal.created_at <= proposal.accepted_at <= refund.buyer_transaction.created_at
            <= refund.created_at <= run.created_at <= resolved_at
            or refund.buyer_coin_units_per_coin != LEGACY_COIN_UNITS or refund.rounding_surplus
            or refund.provider_transaction_id or refund.rounding_transaction_id
            or not run.points_addon_hash or manifest.plan['points_funding'].get('addon_refund_ids') != [refund.pk]
            or manifest.people.filter(settled_at__lte=refund.created_at).exists()):
        raise SettlementError('积分加购的原退款、结案或补资凭证待核对')
    try:
        audit = _verify_refund_audit(refund)
        if not refund.created_at <= audit.created_at <= resolved_at or not _execution_receipt(proposal, refund):
            raise SettlementError('积分加购的原返款流水待核对')
        verify_run(run)
    except ValidationError as exc:
        raise SettlementError('积分加购的原返款或补资释放待核对') from exc
    return ({'addon_refund_id': refund.pk, 'refund_transaction_id': refund.buyer_transaction_id,
             'case_id': proposal.case_id, 'case_resolved_at': resolved_at.isoformat(), 'case_resolved_by': resolver_id,
             'release_id': run.pk, 'release_hash': run.points_addon_hash}, resolved_at)


def _room_main_refund(order, manifest, payment, addon_proof, addon_closed_at):
    from .models import PointsNegotiationPosting

    if order.required_provider_count != 1 or order.refund_records.count() != 1:
        raise SettlementError('同单主退款与加购退款的结算范围待核对')
    # The locked points settlement plan verifies the actual refund, releases and completion decisions.
    posting = PointsNegotiationPosting.objects.select_related('proposal__case', 'points_refund__refund',
        'points_refund__coin_transaction', 'points_refund__points_ledger', 'funding_release_evidence').filter(
            pk=manifest.plan['points_funding'].get('refund_posting_id'),
            points_refund__redemption__order=order, points_refund__refund__order=order,
            termination_processed_at__isnull=False).first()
    release = getattr(posting, 'funding_release_evidence', None)
    if not release or not release.evidence_hash:
        raise SettlementError('同单主退款、结案或补资释放凭证待核对')
    main = posting.points_refund
    proposal = posting.proposal
    if (proposal.case_id != addon_proof['case_id'] or not proposal.case_opened_at
            or not addon_closed_at < proposal.case_opened_at <= proposal.created_at <= posting.accepted_at
            or main.is_final or not main.coin_transaction_id
            or main.coin_transaction.coin_units_per_coin != LEGACY_COIN_UNITS
            or not posting.accepted_at <= main.refund.created_at <= main.coin_transaction.created_at
                <= posting.created_at <= posting.termination_processed_at
            or (main.points_ledger_id and not main.coin_transaction.created_at <= main.points_ledger.created_at <= posting.created_at)
            or posting.rounding_to_store_units or posting.rounding_transaction_id
            or proposal.affected_accounts != [payment.intent.provider_id]
            or proposal.affected_segment_ids != [payment.intent.segment_id]):
        raise SettlementError('同单主退款的原范围、返款单位或售后时序待核对')
    closed_at, _ = _room_closed_episode(proposal, payment, addon_payment_id=None, status='PARTIALLY_REFUNDED')
    if not posting.created_at <= closed_at <= posting.termination_processed_at:
        raise SettlementError('同单主退款的结案与实际返还时序待核对')
    completions = list(payment.completion_requests.filter(points_posting=posting, segment_id=payment.intent.segment_id,
        provider_id=payment.intent.provider_id, status='ACCEPTED', accepted_at__gte=posting.termination_processed_at)[:2])
    if len(completions) != 1 or not completions[0].snapshot_hash:
        raise SettlementError('同单退款的原加购完成凭证待核对')
    completion = completions[0]
    if manifest.people.filter(settled_at__lt=completion.accepted_at).exists():
        raise SettlementError('同单退款的原加购确认晚于实际到账')
    return ({'main_posting_id': posting.pk, 'main_refund_id': main.refund_id,
             'main_refund_transaction_id': main.coin_transaction_id, 'main_points_ledger_id': main.points_ledger_id,
             'main_closed_at': closed_at.isoformat(), 'main_terminated_at': posting.termination_processed_at.isoformat(),
             'main_release_id': release.pk,
             'main_release_hash': release.evidence_hash, 'addon_completion_id': completion.pk,
             'addon_completion_hash': completion.snapshot_hash}, completion.accepted_at)


def verify_cutover(order, manifest):
    """Return the IDs of already paid legacy recipients, or None for an old plan."""
    proof = manifest.legacy_wallet_cutover
    if proof is None:
        return None
    version = proof.get('version') if isinstance(proof, dict) else None
    if not isinstance(manifest.plan, dict):
        raise SettlementError('逐段结算的原付款与钱包切换凭证待核对')
    points = 'points_funding' in manifest.plan
    paused_at = None
    if version not in (1, 2, POINTS_ADDON_CUTOVER) or (version != 1) != points:
        raise SettlementError('逐段结算的钱包切换版本待核对')
    if version == POINTS_ADDON_CUTOVER:
        archived = proof.get('funding')
        if not isinstance(archived, dict) or not isinstance(archived.get('pause_id'), str) or not archived['pause_id']:
            raise SettlementError('积分加购缺少本店原钱包换算凭证')
        facts = _points_room_addon(order, manifest, pause_id=archived['pause_id'])
        funding, paused_at = facts if facts else (None, None)
    else:
        funding = _points_refund(order, manifest) if points else _original_principal(order)
    if (proof.get('funding') != funding
            or not funding or manifest.order_id != order.pk or proof.get('plan_hash') != manifest.plan_hash
            or 'ordinary_transfer_funding' in manifest.plan):
        raise SettlementError('逐段结算的原付款与钱包切换凭证待核对')
    at = proof.get('recorded_at')
    prior = proof.get('legacy_people')
    try:
        observed = parse_datetime(at) if isinstance(at, str) else None
    except ValueError:
        observed = None
    earliest = funding.get('resumed_at') or funding.get('terminated_at') or funding['payment_at']
    if (not observed or observed.utcoffset() is None or observed < parse_datetime(earliest)
            or observed < parse_datetime(funding['payment_at'])
            or not isinstance(prior, list)
            or (version == 2 and prior)
            or (version == POINTS_ADDON_CUTOVER and len(prior) > 1)
            or proof.get('legacy_posted_before') != (paused_at.isoformat() if paused_at and prior else None)
            or any(type(pk) is not int or pk <= 0 for pk in prior) or len(set(prior)) != len(prior)):
        raise SettlementError('逐段结算的钱包切换时点或原到账记录待核对')
    rows = manifest.people.order_by('pk').values_list('pk', 'settled_at')
    if ([pk for pk, _ in rows if pk in prior] != prior
            or any(posted > observed if pk in prior else posted < observed for pk, posted in rows)
            or (paused_at and any(posted >= paused_at for pk, posted in rows if pk in prior))):
        raise SettlementError('逐段结算的原到账记录与钱包切换时点不一致')
    verify_clock(order, 'MANIFEST', manifest.pk, 'CUTOVER', observed, require_clock())
    return set(prior)


def capture_cutover(order, manifest, clock):
    """Append the posting unit boundary without changing the original plan or credits."""
    if manifest.legacy_wallet_cutover is not None:
        return verify_cutover(order, manifest) is not None
    if new_wallet_coin_units() != COIN_HUNDREDTHS:
        return False
    if 'ordinary_transfer_funding' in manifest.plan:
        return False
    points = 'points_funding' in manifest.plan
    funding = _points_refund(order, manifest) if points else _original_principal(order)
    version = 2 if points else 1
    paused_at = None
    if points and not funding:
        facts = _points_room_addon(order, manifest)
        funding, paused_at = facts if facts else (None, None)
        version = POINTS_ADDON_CUTOVER
    if not funding:
        return False
    prior = list(manifest.people.order_by('pk').values_list('pk', flat=True))
    if (version == 2 and prior) or (version == POINTS_ADDON_CUTOVER and len(prior) > 1):
        raise SettlementError('积分转单已有未归属的原到账')
    manifest.legacy_wallet_cutover = {'version': version, 'funding': funding, 'plan_hash': manifest.plan_hash,
        'recorded_at': clock.at.isoformat(), 'legacy_people': prior}
    if paused_at and prior:
        manifest.legacy_wallet_cutover['legacy_posted_before'] = paused_at.isoformat()
    manifest.save(update_fields=['legacy_wallet_cutover'])
    record(order, 'MANIFEST', manifest.pk, 'CUTOVER', clock)
    return True


def legacy_addon_deposit_pair(order, manifest, income, segment_ids, *, remark):
    """Prove the pre-pause posting and any adjacent debit in its original unit."""
    if not income:
        return None, None
    from club_accounts.models import LegacyAccountMap
    from wallet.models import IncomeHold, RefundDepositIncomeApplication

    cutoff = parse_datetime(manifest.legacy_wallet_cutover['legacy_posted_before'])
    account_id, user_id = income.wallet.account_id, income.wallet.user_id
    if (income.remark != remark or income.created_at >= cutoff
            or not LegacyAccountMap.objects.filter(account_id=account_id, legacy_user_id=user_id).exists()
            or IncomeHold.objects.filter(income_transaction=income).exists()):
        raise SettlementError('换算前的逐段收益时点或归属待核对')
    application = RefundDepositIncomeApplication.objects.filter(source_transaction=income).select_related('profile').first()
    if application and (application.account_id != account_id or application.profile.account_id != account_id
            or application.profile.user_id != user_id or application.available_amount != income.amount
            or application.applied_amount or application.repayments.exists()
            or not income.created_at <= application.created_at < cutoff):
        raise SettlementError('换算前的逐段押金补差凭证待核对')
    return legacy_earnings_deposit_pair(order, income, segment_ids, cutoff=cutoff)


def legacy_earnings_deposit_pair(order, income, segment_ids, *, cutoff, after_repayment=None):
    from .segment_settlement import _store_wallet_matches, _valid_tx

    account_id = income.wallet.account_id
    wallet_entry = after_repayment.provider_transaction if after_repayment else income
    store_entry = after_repayment.store_transaction if after_repayment else None
    previous = store_entry or income
    debit = income.wallet.transactions.filter(pk__gt=wallet_entry.pk).order_by('pk').first()
    if not debit or debit.order_id != order.pk or debit.tx_type != Transaction.TxType.DEPOSIT:
        return None, None
    net_income = wallet_entry.balance_after - income.balance_before
    credit = Transaction.objects.filter(deposit_pair=debit).select_related('wallet__user').first()
    cycles = set(OrderParticipationSegment.objects.filter(pk__in=segment_ids, attribution__order=order,
        provider_account_id=account_id).values_list('provider_business_cycle', flat=True))
    cycle = debit.deposit_business_cycle
    if (not cycle or cycles != {cycle} or not credit or not _store_wallet_matches(credit, cutover=True)
            or not previous.pk < debit.pk < credit.pk or not previous.created_at <= debit.created_at <= credit.created_at < cutoff
            or debit.deposit_pair_id or debit.balance_before != wallet_entry.balance_after
            or (store_entry and (store_entry.wallet_id != credit.wallet_id or store_entry.balance_after != credit.balance_before))
            or not 0 < -debit.amount <= net_income * order.service_deposit_percent // 100
            or not _valid_tx(debit, order=order, account_id=account_id, amount=debit.amount, kind=Transaction.TxType.DEPOSIT)
            or not _valid_tx(credit, order=order, account_id=None, amount=-debit.amount, kind=Transaction.TxType.DEPOSIT_INCOME)
            or any(tx.deposit_owner_id != account_id or tx.deposit_business_cycle != cycle for tx in (debit, credit))):
        raise SettlementError('换算前的逐段收益押金配对待核对')
    return debit, credit


def require_recipient(order, person, profile, cycle, *, refund_deficit_id=None):
    segments = list(OrderParticipationSegment.objects.filter(pk__in=person.segment_ids,
        attribution__order=order, provider_account_id=person.account_id).values_list('provider_business_cycle', flat=True))
    open_deficits = RefundDepositDeficit.objects.filter(account_id=person.account_id, remaining__gt=0)
    if not person.income and refund_deficit_id:
        open_deficits = open_deficits.exclude(pk=refund_deficit_id, profile=profile, account_business_cycle=cycle)
    if (not cycle or segments != [cycle] * len(person.segment_ids) or open_deficits.exists()
            or RefundDepositRecoveryPermit.objects.filter(profile=profile, closed_at__isnull=True).exists()):
        raise SettlementError('逐段结算陪玩原周期或押金补差待核对')


def precise_deposit_pair(order, income, segment_ids):
    """Read the deduction already made alongside this exact credit."""
    if not income:
        return None, None
    posting = PreciseEarningsDeposit.objects.filter(income_transaction=income).select_related(
        'profile', 'provider_transaction', 'store_transaction__wallet__user').first()
    if not posting:
        return None, None
    from wallet.precise_earnings_deposit import verify_earnings_deposit
    cycles = set(OrderParticipationSegment.objects.filter(pk__in=segment_ids,
        attribution__order=order, provider_account_id=income.wallet.account_id).values_list('provider_business_cycle', flat=True))
    if cycles != {posting.account_business_cycle}:
        raise SettlementError('逐段收益抵扣押金的原履约周期待核对')
    if not income.created_at <= posting.provider_transaction.created_at <= posting.store_transaction.created_at:
        raise SettlementError('逐段收益抵扣押金的配对时点待核对')
    try:
        verify_earnings_deposit(posting)
    except ValueError as exc:
        raise SettlementError('逐段收益抵扣押金的配对流水待核对') from exc
    return posting.provider_transaction, posting.store_transaction
