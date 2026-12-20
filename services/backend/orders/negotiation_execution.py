"""Atomic accounting and evidence checks for an agreed in-service refund."""
from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from club_accounts.models import ClubAccount, LegacyAccountMap
from stores.db import transaction
from users.models import EscortProfile
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.models import Transaction, Wallet
from common.canonical_json import digest
from .financial_lock import lock_order_money
from .models import NegotiationExecution, NegotiationExecutionShare, NegotiationProposal, OrderRefund
from .negotiation_financial import preview
from .negotiation_proposals import _decisions, _lock_case, _scope, _verified, enabled
from .precise_negotiation import (CASH_DEPOSIT_RECOVERY_VERSION, FIXED_REFUND_VERSION, ORDINARY_DISCOUNT_REFUND_VERSION,
                                  SELECTED_PRINCIPAL_REFUND_VERSION,
                                  VIP_RENEWAL_REFUND_VERSION,
                                  agreement_cycles, cash_deposit_recovery_allowed, exact_terms,
                                  full_refund_wallet_key, full_wallet_evidence, is_mixed_full_refund,
                                  releases_funding_after_partial_refund, terms_unit)
from .refunds import authorized_refund, current_refund_staff


def _allocation_hash(allocations):
    return digest(allocations)


def _lock_reverse_addon_people(order, *, include_cutover=False):
    """Lock existing provider profiles and wallets in account order."""
    if (order.required_provider_count != 2 or (not include_cutover and not order.addon_intents.filter(
            payment__refund_records__isnull=False).exists())):
        return
    assignments = list(order.providers.order_by('provider_account_id', 'pk'))
    if (not assignments or any(not row.provider_account_id or not row.provider_id for row in assignments)
            or len({row.provider_account_id for row in assignments}) != len(assignments)
            or len({row.provider_id for row in assignments}) != len(assignments)):
        raise ValidationError('双陪账号归属待核对')
    for row in assignments:
        profiles = list(EscortProfile.objects.select_for_update().filter(
            Q(account_id=row.provider_account_id) | Q(user_id=row.provider_id)).order_by('pk'))
        if len(profiles) != 1 or profiles[0].account_id != row.provider_account_id or profiles[0].user_id != row.provider_id:
            raise ValidationError('双陪押金账号归属待核对')
    for row in assignments:
        wallets = list(Wallet.objects.select_for_update().filter(
            Q(account_id=row.provider_account_id) | Q(user_id=row.provider_id)).order_by('pk'))
        if len(wallets) > 1 or any(wallet.account_id not in (None, row.provider_account_id)
                or wallet.user_id not in (None, row.provider_id) for wallet in wallets):
            raise ValidationError('双陪钱包账号归属待核对')


def prepare_locked(case_id, proposal_id, *, operator):
    """Revalidate agreement and available funds under the eventual write locks."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('协商退款核对必须在门店资金事务内执行')
    if not enabled() or not authorized_refund(operator) or not operator.is_active or not operator.can_login:
        raise ValidationError('仅有退款权限的有效后台账号可处理协商退款')
    if type(proposal_id) is not int or proposal_id <= 0:
        raise ValidationError('协商方案无效')
    order, case = _lock_case(case_id)
    # The shared money mutex must be acquired before any account/profile or
    # wallet locks, matching the other cross-wallet order-money operations.
    lock_order_money()
    from .precise_discount_funding import prelock_receipts
    prelock_receipts(order)
    _lock_reverse_addon_people(order)
    scope = _scope(order, case)
    proposal = NegotiationProposal.objects.select_for_update().filter(case=case, pk=proposal_id).first()
    latest = NegotiationProposal.objects.select_for_update().filter(case=case).order_by('-version').first()
    if not proposal or not latest or proposal.pk != latest.pk or proposal.affected_accounts != scope:
        raise ValidationError('协商方案已变化，请重新核对')
    _verified(case, proposal)
    from .ordinary_transfer_addon_agreement import applies as addon_applies, verify_locked as verify_addons
    from .points_service_payment import needs_integrated_processing
    if not needs_integrated_processing(order) and addon_applies(order):
        verify_addons(proposal, compare_current=True)
    _decisions(case, proposal, lock=True)
    if proposal.status != 'ACCEPTED':
        raise ValidationError('协商方案尚未获得全部当事人同意')
    if proposal.precise_basis is not None:
        # Staff balance adjustments take the owner wallet before the same
        # principal lots and do not share the order money lock.
        customer = Wallet.objects.select_for_update().filter(
            account_id=order.customer_account_id, user_id=order.customer_id).first()
        if not customer or customer.pk != proposal.precise_basis.get('wallet_id'):
            raise ValidationError('原付款钱包的账号归属待核对')
        cycles = agreement_cycles(proposal.precise_basis)
        if cycles and not ClubAccount.objects.select_for_update().filter(pk=order.customer_account_id, account_type='BOSS',
                business_cycle=cycles['customer_business_cycle'], is_active=True, can_login=True,
                license_membership_active=True).exists():
            raise ValidationError('老板业务周期已变化，原协商退款须先核对')
    calculation = preview(order, scope, proposal.refund_units, lock=True)
    if (calculation['provider_terms'] != proposal.provider_terms
            or calculation.get('precise_basis') != proposal.precise_basis):
        raise ValidationError('订单收益或退款分摊已变化，请重新确认方案')
    if not needs_integrated_processing(order) and calculation.get('segment_pending_plan') != proposal.ordinary_segment_pending_plan:
        raise ValidationError('逐段承担计划已变化，请重新确认方案')
    if (not needs_integrated_processing(order)
            and calculation.get('ordinary_paid_settlement_snapshot') != proposal.ordinary_paid_settlement_snapshot):
        raise ValidationError('已结算记录已变化，请重新确认方案')

    # The payment and every funding allocation are examined again while the
    # caller holds the transaction.  Later refund writes must use these same
    # rows and revalidate their lots; this is not a cross-request quote.
    list(order.transactions.select_for_update().order_by('pk'))
    payment = order.transactions.select_for_update().select_related('wallet').get(
        tx_type='PAY', status='SUCCESS', reversal_of__isnull=True)
    if (not payment.wallet.is_active or payment.wallet.account_id != order.customer_account_id
            or payment.wallet.user_id != order.customer_id):
        raise ValidationError('原付款钱包的账号归属不完整，请先核对')
    if order.funding_terms is not None and not (proposal.precise_basis or {}).get('selected_principal'):
        from engagement.funding_wallet import validate_order_funding_sources
        from engagement.models import PointFundingLot
        allocations = list(order.funding_allocations.select_for_update().select_related('lot').order_by('pk'))
        lots = {lot.pk: lot for lot in PointFundingLot.objects.select_for_update().filter(
            pk__in={item.lot_id for item in allocations}).order_by('pk')}
        if (not allocations or len(lots) != len({item.lot_id for item in allocations})
                or sum(item.amount for item in allocations) != order.amount
                or any(item.refunded_amount for item in allocations)):
            raise ValidationError('原付款资金来源或退款记录不完整，请先核对')
        for item in allocations:
            item.lot = lots[item.lot_id]
        validate_order_funding_sources(order, allocations)

    assignments = {item.provider_account_id: item for item in order.providers.all()}
    profiles = {p.account_id: p for p in EscortProfile.objects.select_for_update().filter(
        account_id__in=scope).order_by('pk')}
    user_ids = [assignments[account].provider_id for account in scope]
    wallets = list(Wallet.objects.select_for_update().filter(
        Q(account_id__in=scope) | Q(user_id__in=user_ids)).order_by('pk'))
    from .ordinary_addon_production import eligible as ordinary_addon_eligible
    from .points_checkout_test import ordinary_production_enabled
    prior_addon = order.addon_intents.filter(payment__refund_records__isnull=False).exists()
    if ordinary_production_enabled() and prior_addon:
        from .models import OrderOriginalShareTransfer
        transferred = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
        from .ordinary_transfer_capability import permits as transfer_permits
        if transferred and transfer_permits(order):
            from django.utils import timezone
            from .ordinary_transfer_addon_prior import verify_locked
            verify_locked(order, boundary=timezone.now())
        else:
            from .ordinary_zero_followup_capability import eligible as zero_followup_eligible
            zero_supported = proposal.refund_units == 0 and zero_followup_eligible(order)
            if not ordinary_addon_eligible(order, proposal=proposal) and not zero_supported:
                raise ValidationError('当前加购退款后的主单协商暂未开放')
            from .ordinary_addon_prior_refund import verify_locked
            verify_locked(order)
    plans = []
    burden_units = terms_unit(proposal.precise_basis)
    from wallet.refund_deposit import enabled as refund_deposit_enabled
    exact_cash = refund_deposit_enabled() and cash_deposit_recovery_allowed(order, proposal.precise_basis)
    for term in proposal.provider_terms:
        account_id = term['account_id']
        assignment, profile = assignments[account_id], profiles.get(account_id)
        matches = [wallet for wallet in wallets if wallet.account_id == account_id or wallet.user_id == assignment.provider_id]
        if (not profile or profile.user_id != assignment.provider_id or profile.deposit_paid < 0
                or not LegacyAccountMap.objects.select_for_update().filter(
                    account_id=account_id, legacy_user_id=assignment.provider_id).exists()
                or len(matches) > 1 or any(not wallet.is_active or wallet.balance < 0
                    or wallet.account_id not in (None, account_id)
                    or wallet.user_id not in (None, assignment.provider_id) for wallet in matches)):
            raise ValidationError('陪玩钱包或押金归属不完整，请先核对')
        # Older valid wallets may only carry one of the two identity columns.
        # Resolve and backfill it under the same money transaction, using the
        # shared identity rules; conflicting identities must still fail closed.
        if matches:
            from wallet.services import get_wallet, WalletAddressingError
            try:
                wallet = get_wallet(account_id=account_id, user_id=assignment.provider_id,
                                    for_update=True, create=False)
            except WalletAddressingError as exc:
                raise ValidationError('陪玩钱包或押金归属不完整，请先核对') from exc
        else:
            wallet = None
        pending = min(term['burden_units'], term['original_income_units'])
        remaining = term['burden_units'] - pending
        deposit_available = profile.deposit_paid
        if burden_units == COIN_HUNDREDTHS:
            from wallet.deposit_amounts import precise_cash_deposit_ready
            if (not wallet or (wallet.account_id, wallet.user_id) != (account_id, assignment.provider_id)
                    or wallet.coin_units_per_coin != burden_units
                    or assignment.provider_business_cycle != assignment.provider_account.business_cycle
                    or not precise_cash_deposit_ready(profile)):
                raise ValidationError('陪玩百分位钱包、押金或业务周期待核对')
            deposit_available = profile.deposit_paid_hundredths if exact_cash else 0
        if remaining and wallet and wallet.coin_units_per_coin != burden_units:
            raise ValidationError('陪玩钱包的百分位退款承担待核对')
        available = min(remaining, wallet.balance if wallet else 0)
        remaining -= available
        deposit = min(remaining, deposit_available)
        shortfall = remaining - deposit
        plans.append({'account_id': account_id, 'assignment': assignment, 'profile': profile, 'wallet': wallet,
                      'pending_units': pending, 'wallet_units': available, 'deposit_units': deposit,
                      'shortfall_units': shortfall})
    if any(item['shortfall_units'] for item in plans):
        if burden_units == COIN_HUNDREDTHS:
            raise ValidationError('陪玩可用钱包余额不足，本次不能退款')
        raise ValidationError('陪玩待结算收益、可用余额及押金不足，本次不能退款')
    return {'order': order, 'case': case, 'proposal': proposal, 'calculation': calculation, 'providers': plans}


def parse_execution_request(data, *, post, amount_confirmation=False):
    from collections.abc import Mapping
    from rest_framework.serializers import IntegerField

    required = {'proposal_id', 'client_request_id'}
    accepted = (required, required | {'refund_units', 'coin_units_per_coin'}) if amount_confirmation else (required,)
    if not isinstance(data, Mapping) or set(data) not in accepted:
        raise ValidationError('协商退款请求格式无效')
    raw_id = data.get('proposal_id')
    if post and type(raw_id) is not int:
        raise ValidationError('协商方案编号无效')
    proposal_id = IntegerField(min_value=1).run_validation(raw_id)
    request_id = data.get('client_request_id')
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64 or request_id != request_id.strip():
        raise ValidationError('退款操作凭证无效')
    return proposal_id, request_id


def execution_response(receipt):
    from rest_framework.response import Response

    zero = not receipt.refund_id
    result = {'status':'COMPLETED', 'execution_id':receipt.pk,
        'order_id':receipt.zero_order_id if zero else receipt.refund.order_id, 'refund_id':receipt.refund_id,
        'refund_units':0 if zero else receipt.refund.amount, 'processed_at':receipt.termination_processed_at,
        'client_request_id':receipt.zero_request_id if zero else receipt.refund.client_request_id}
    from .precise_negotiation import project_amounts
    basis = receipt.proposal.precise_basis
    if not zero and not receipt.customer_transaction_id and receipt.store_card_return_id:
        card_return = receipt.store_card_return
        result.update(proposal_id=receipt.proposal_id, coin_units_per_coin=LEGACY_COIN_UNITS,
                      store_card_return_id=card_return.pk, card_id=card_return.payment.card_id,
                      returned_hundredths=card_return.returned_hundredths)
    elif basis is not None:
        result.update(proposal_id=receipt.proposal_id, customer_transaction_id=receipt.customer_transaction_id)
    elif not zero:
        from .legacy_negotiation_wallet import requires_proof as requires_cutover_proof
        if requires_cutover_proof(receipt.refund, execution=receipt):
            credit = receipt.customer_transaction
            result.update(coin_units_per_coin=LEGACY_COIN_UNITS, proposal_id=receipt.proposal_id,
                          customer_transaction_id=credit.pk, wallet_amount=credit.amount,
                          wallet_coin_units_per_coin=credit.coin_units_per_coin)
    return Response({'code':0, 'data':project_amounts(result, basis, api_units=receipt.proposal.api_coin_units_per_coin,
        amount_fields=('refund_units',)),
        'msg':'协商终止已完成' if zero else '协商退款已完成'})


def verify_execution_request(execution):
    """Check the accepted proposal and request attached to the posted refund."""
    from .refunds import request_fingerprint

    proposal, refund = execution.proposal, execution.refund
    if (proposal.status != 'ACCEPTED' or execution.terms_hash != proposal.terms_hash
            or not execution.accepted_at or execution.accepted_at != proposal.accepted_at
            or refund.order_id != proposal.case.order_id or refund.operator_account_id != execution.operator_id
            or refund.amount != proposal.refund_units or not isinstance(refund.benefit_effects, dict)
            or refund.benefit_effects.get('negotiation_execution_version') != 1
            or refund.reason != proposal.explanation or not refund.client_request_id
            or refund.request_fingerprint != request_fingerprint(refund.amount, refund.reason,
                {'proposal_id': proposal.pk, 'terms_hash': proposal.terms_hash})):
        raise ValidationError('协商退款凭证不一致，请联系管理员核对')


def verify_execution(execution, *, team_period_end=None, waiver_receipt_read=False):
    """Fail closed when persisted refund evidence no longer matches its agreement."""
    from .negotiation_proposals import _decisions, _verified
    if execution.refund_id and not execution.customer_transaction_id and execution.store_card_return_id:
        from .store_card_refund import verify_execution as verify_card_execution
        return verify_card_execution(execution)
    if not execution.refund_id or not execution.customer_transaction_id:
        raise ValidationError('该协商凭证不包含退款')
    proposal, refund = execution.proposal, execution.refund
    case, tx = proposal.case, execution.customer_transaction
    if waiver_receipt_read:
        from .main_order_waiver import _ordinary_refund_prefix

        if _ordinary_refund_prefix(refund.order, refund).pk != execution.pk:
            raise ValidationError('续免原退款轮次待核对')
    # After this refund, the same AfterSale row can be reopened for a later
    # episode. Verify against the proposal's recorded episode, not mutable
    # current case timestamps or request ID.
    from copy import copy
    episode = copy(case)
    episode.created_at, episode.client_request_id = proposal.case_opened_at, proposal.case_request_id
    _verified(episode, proposal)
    _decisions(episode, proposal, lock=not waiver_receipt_read)
    from .legacy_negotiation_wallet import requires_proof as requires_cutover_proof, verify_credit
    cutover = requires_cutover_proof(refund, execution=execution)
    if proposal.precise_basis is not None:
        if cutover:
            raise ValidationError('协商原付款单位待核对')
        from .precise_negotiation import verify_refund
        verify_refund(execution, team_period_end=team_period_end, lock_sources=not waiver_receipt_read)
    elif cutover:
        verify_credit(execution)
    verify_execution_request(execution)
    if (tx.order_id != case.order_id or tx.tx_type != 'REFUND' or tx.status != 'SUCCESS'
            or (proposal.precise_basis is None and not cutover and (tx.amount != refund.amount
                or tx.coin_units_per_coin != LEGACY_COIN_UNITS))
            or tx.wallet.account_id != case.account_id
            or tx.wallet.user_id != case.order.customer_id or tx.operator_account_id != execution.operator_id
            or tx.operator_id != refund.operator_id or tx.reversal_of_id or tx.reversals.exists()
            or tx.balance_after != tx.balance_before + tx.amount):
        raise ValidationError('协商退款凭证不一致，请联系管理员核对')
    if case.order.funding_terms is not None and not (proposal.precise_basis or {}).get('selected_principal'):
        from engagement.funding_plan import FundingPlanError, RefundablePart, plan_refund
        from engagement.funding_wallet import validate_order_funding_sources
        from engagement.models import PointFundingLot
        allocations = list(case.order.funding_allocations.select_for_update().order_by('pk'))
        lots = {lot.pk: lot for lot in PointFundingLot.objects.select_for_update().filter(
            pk__in={row.lot_id for row in allocations}).order_by('pk')}
        if (not allocations or len(lots) != len({row.lot_id for row in allocations})
                or sum(row.amount for row in allocations) != case.order.amount
                or sum(row.refunded_amount for row in allocations) != sum(
                    case.order.refund_records.values_list('amount', flat=True))):
            raise ValidationError('协商退款的原资金来源记录不完整')
        for row in allocations:
            row.lot = lots[row.lot_id]
        validate_order_funding_sources(case.order, allocations)
        followup = None
        if refund.benefit_effects.get('ordinary_transfer_followup_version') == 1:
            from .models import OrdinaryTransferFollowupRound
            from .ordinary_transfer_followup import _hash
            followup = OrdinaryTransferFollowupRound.objects.select_for_update().filter(execution=execution).first()
            if (not followup or followup.order_id != case.order_id or followup.proposal_id != proposal.pk
                    or followup.facts_hash != _hash(proposal.pk, followup.facts)):
                raise ValidationError('追加协商逐轮凭证缺失')
        try:
            if followup:
                before = {item['id']: item for item in followup.facts['funding_sources']}
                if set(before) != {row.pk for row in allocations} or any(
                        before[row.pk]['kind'] != row.kind or before[row.pk]['amount'] != row.amount
                        or before[row.pk]['lot_id'] != row.lot_id for row in allocations):
                    raise ValidationError('追加协商原付款来源已变化')
                delta = plan_refund([RefundablePart(row.pk, row.kind, row.amount,
                                    before[row.pk]['refunded_amount']) for row in allocations], refund.amount)
                expected = {row.pk: before[row.pk]['refunded_amount'] + delta[row.pk] for row in allocations}
            else:
                expected = plan_refund([RefundablePart(row.pk, row.kind, row.amount) for row in allocations], refund.amount)
            plan_refund([RefundablePart(row.pk, row.kind, row.amount, row.refunded_amount) for row in allocations], 0)
        except FundingPlanError as exc:
            raise ValidationError('协商退款的原资金来源记录异常') from exc
        if any(row.refunded_amount < expected[row.pk] for row in allocations):
            raise ValidationError('协商退款的原资金来源记录异常')
    mixed_full = is_mixed_full_refund(proposal.precise_basis)
    shares = execution.shares.order_by('account_id')
    if not waiver_receipt_read:
        shares = shares.select_for_update()

    if not mixed_full:
        shares = shares.select_related('assignment', 'wallet_transaction__wallet', 'deposit_deficit')
    rows = list(shares)
    transfer_evidence = None
    if refund.benefit_effects.get('ordinary_transfer_negotiation_version') == 1:
        from .negotiation_transfer_evidence import verify_locked
        transfer_evidence = verify_locked(execution)
        if not transfer_evidence:
            raise ValidationError('转单协商凭证缺失')
    if refund.benefit_effects.get('ordinary_transfer_followup_version') == 1:
        from .models import OrdinaryTransferFollowupRound
        from .ordinary_transfer_followup import _hash
        transfer_evidence = OrdinaryTransferFollowupRound.objects.select_for_update().filter(execution=execution).first()
        if (not transfer_evidence or transfer_evidence.order_id != case.order_id
                or transfer_evidence.facts_hash != _hash(proposal.pk, transfer_evidence.facts)
                or transfer_evidence.facts.get('provider_terms') != proposal.provider_terms
                or transfer_evidence.facts.get('segment_pending_plan') != proposal.ordinary_segment_pending_plan
                or sorted(segment for ids in transfer_evidence.facts.get('segments', {}).values() for segment in ids)
                   != (proposal.affected_segment_ids or [])):
            raise ValidationError('追加协商逐轮收益凭证缺失')
        from .ordinary_retained_segment_shares import verify_plan
        try:
            verify_plan(transfer_evidence.facts, rows)
        except ValueError as exc:
            raise ValidationError('追加协商逐段扣款凭证异常') from exc
    from .addon_main_deduction import deductions_at
    prior_addon_deductions = deductions_at(case.order, before=execution.created_at)
    terms = {item['account_id']: item for item in proposal.provider_terms}
    burden_units = terms_unit(proposal.precise_basis)
    exact = exact_terms(proposal.precise_basis)
    from .precise_team_negotiation import covers_both_seats
    from .precise_team_recovery import needs_team_recovery
    exact_person = exact if not covers_both_seats(proposal.precise_basis) else None
    if [row.account_id for row in rows] != sorted(terms):
        raise ValidationError('协商退款陪玩承担记录不完整')
    for row in rows:
        term = terms[row.account_id]
        if (row.coin_units_per_coin != burden_units or row.assignment.order_id != case.order_id
                or row.assignment.provider_account_id != row.account_id
                or row.original_income != term['original_income_units']
                or (burden_units == LEGACY_COIN_UNITS and not transfer_evidence and row.original_income != row.assignment.provider_income
                    - prior_addon_deductions.get(row.account_id, 0))
                or (exact_person and (row.retained_income != exact_person.get('retained_income', 0)
                    or row.original_income != exact_person['provider_income']))
                or row.burden != term['burden_units']
                or row.retained_income != term['retained_units']
                or row.original_income != row.pending_deduction + row.retained_income
                or row.burden != row.pending_deduction + row.wallet_deduction + row.deposit_deduction):
            raise ValidationError('协商退款陪玩收益或承担记录不一致')
        wallet_tx, deficit = row.wallet_transaction, row.deposit_deficit
        if row.wallet_deduction:
            if (not wallet_tx or wallet_tx.order_id != case.order_id or wallet_tx.tx_type != 'REFUND'
                    or wallet_tx.amount != -row.wallet_deduction or wallet_tx.status != 'SUCCESS'
                    or wallet_tx.coin_units_per_coin != burden_units
                    or wallet_tx.wallet.account_id != row.account_id or wallet_tx.wallet.user_id != row.assignment.provider_id
                    or wallet_tx.operator_account_id != execution.operator_id or wallet_tx.operator_id != refund.operator_id
                    or wallet_tx.balance_after != wallet_tx.balance_before + wallet_tx.amount
                    or wallet_tx.reversal_of_id or wallet_tx.reversals.exists()):
                raise ValidationError('陪玩钱包扣款凭证异常')
        elif wallet_tx:
            raise ValidationError('陪玩钱包扣款凭证异常')
        if row.deposit_deduction:
            if (not deficit or deficit.refund_id != refund.pk or deficit.account_id != row.account_id
                    or deficit.amount != row.deposit_deduction or deficit.coin_units_per_coin != burden_units
                    or deficit.source_kind != 'DIRECT'):
                raise ValidationError('陪玩押金扣款凭证异常')
            from wallet.refund_deposit import _verify_direct_deficit
            try:
                if mixed_full or needs_team_recovery(proposal.precise_basis):
                    # Deposit replenishment holds the system wallet before the deficit.
                    _verify_direct_deficit(deficit, deficit.source_store_transaction.wallet,
                                           lock=False, mixed_origin_already_verified=True)
                else:
                    platform = Wallet.objects.select_for_update().filter(
                        user__username=settings.PLATFORM_SYSTEM_USERNAME).first()
                    if platform is None:
                        raise ValidationError('原门店系统钱包待核对')
                    _verify_direct_deficit(deficit, platform)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        elif deficit:
            raise ValidationError('陪玩押金扣款凭证异常')
    allocations = refund.negotiated_allocation
    if not isinstance(allocations, list) or execution.allocation_hash != _allocation_hash(allocations):
        raise ValidationError('协商退款分摊记录不完整')
    by_assignment = {row.assignment_id: row for row in rows}
    matched = set()
    from .precise_team_negotiation import previous_paid_seat

    team = (proposal.precise_basis or {}).get('team')
    previous_paid = previous_paid_seat(proposal.precise_basis)
    if team and [item.get('share_id') for item in allocations if isinstance(item, dict)] != [
            seat['assignment_id'] for seat in team['seats']]:
        raise ValidationError('双陪原退款分摊的席位待核对')
    for item in allocations:
        if not isinstance(item, dict):
            raise ValidationError('协商退款分摊记录已变化')
        share = by_assignment.get(item.get('share_id'))
        if not share:
            if team:
                seat = next((seat for seat in team['seats'] if seat['assignment_id'] == item.get('share_id')), None)
                paid_before = previous_paid and previous_paid['assignment_id'] == item.get('share_id')
                if not seat or item != {'key': f'provider:{seat["assignment_id"]}', 'role': 'PROVIDER',
                        'account_id': seat['account_id'], 'user_id': seat['user_id'], 'share_id': seat['assignment_id'],
                        'entitlement': seat['income'], 'amount': 0,
                        'retained': previous_paid['retained'] if paid_before else seat['income'],
                        'settled': bool(paid_before or str(item.get('share_id')) in team.get('prior_paid', {})),
                        'coin_units_per_coin': COIN_HUNDREDTHS}:
                    raise ValidationError('双陪未受影响席位的原分摊待核对')
            continue  # An unaffected participant may subsequently transfer.
        assignment = share.assignment
        term = terms[share.account_id]
        expected = {'key':f'provider:{assignment.pk}', 'role':'PROVIDER',
            'account_id':assignment.provider_account_id, 'user_id':assignment.provider_id,
            'share_id':assignment.pk, 'entitlement':term['original_income_units'],
            'amount':term['burden_units'] if term else 0,
            'retained':term['retained_units'] if term else assignment.provider_income}
        if burden_units != LEGACY_COIN_UNITS:
            expected['coin_units_per_coin'] = burden_units
        if not isinstance(item, dict) or type(item.get('settled')) is not bool or {k:v for k,v in item.items() if k != 'settled'} != expected:
            raise ValidationError('协商退款分摊记录已变化')
        if assignment.pk in matched:
            raise ValidationError('协商退款分摊记录重复')
        matched.add(assignment.pk)
    if matched != set(by_assignment):
        raise ValidationError('协商退款分摊记录不完整')
    burden_base = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, burden_units)
    rounding = convert_coin_units(execution.rounding_to_store_units, LEGACY_COIN_UNITS, burden_units)
    shop_return = (proposal.precise_basis or {}).get('refund_split', {}).get('shop_return', 0)
    if (sum(row.burden for row in rows) + shop_return - burden_base != rounding
            or refund.recovered_coin_units_per_coin != burden_units
            or refund.recovered_amount != sum(row.wallet_deduction + row.deposit_deduction for row in rows)):
        raise ValidationError('协商退款分摊或追回合计异常')
    return rows


@transaction.atomic
def apply_refund(case_id, proposal_id, *, operator, legacy_operator, request_id):
    """Post the refund and external burden together inside the caller's transaction.

    The feature-gated termination flow consumes its receipt in the same outer
    transaction; live use remains disabled until the required validation.
    """
    from .refunds import request_fingerprint
    if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
        from console.payroll_event_barrier import lock_payment_refund_events
        lock_payment_refund_events()
    book_enabled = settings.WALLET_BOOK_WRITE_GATE_ENABLED
    if (not enabled() or not isinstance(request_id, str) or not 1 <= len(request_id) <= 64
            or request_id != request_id.strip() or (not book_enabled and not authorized_refund(operator))):
        raise ValidationError('退款权限或操作凭证无效')
    if legacy_operator is not None:
        from club_accounts.models import LegacyAccountMap
        if not LegacyAccountMap.objects.filter(account=operator, legacy_user_id=legacy_operator.pk).exists():
            raise ValidationError('退款经办人的业务账号与历史身份不一致')
    order, case = _lock_case(case_id)
    lock_order_money()
    from .precise_discount_funding import prelock_receipts
    prelock_receipts(order)
    _lock_reverse_addon_people(order)
    if book_enabled:
        operator = current_refund_staff(operator)
    existing = NegotiationExecution.objects.select_for_update().filter(proposal_id=proposal_id, proposal__case=case).first()
    if existing:
        if existing.store_card_return_id:
            operator = current_refund_staff(operator)
        if not existing.refund_id or existing.operator_id != operator.pk or existing.refund.client_request_id != request_id:
            raise ValidationError('该方案已处理，请核对原退款记录')
        verify_execution(existing)
        if order.addon_intents.filter(payment__refund_records__created_at__lt=existing.created_at).exists():
            if existing.refund.benefit_effects.get('ordinary_transfer_negotiation_version') == 1:
                from .ordinary_transfer_addon_prior import verify_locked
            else:
                from .ordinary_addon_prior_refund import verify_locked
            verify_locked(order, boundary=existing.created_at)
        return existing
    if (OrderRefund.objects.filter(order=order, client_request_id=request_id).exists()
            or NegotiationExecution.objects.filter(zero_order=order, zero_request_id=request_id).exists()):
        raise ValidationError('操作凭证已用于其他协商处理')
    from wallet.store_card_payment import is_card_principal_order
    if is_card_principal_order(order):
        from .store_card_refund import post_locked
        return post_locked(order, case, proposal_id, operator=operator, legacy_operator=legacy_operator,
                           request_id=request_id)
    plan = prepare_locked(case_id, proposal_id, operator=operator)
    order, proposal = plan['order'], plan['proposal']
    from .negotiation_transfer_preview import agreement_testing_available
    transfer_snapshot = None
    if agreement_testing_available(order):
        from .models import OrderPointsFundingAllocation
        from .ordinary_transfer_capability import permits as production_permits
        if (not production_permits(order) and (plan['calculation']['funding_if_recovered']['required_units']
                or OrderPointsFundingAllocation.objects.filter(service_order=order).exists())):
            raise ValidationError('转单退款的门店补资及释放尚待接通')
        from .negotiation_transfer_evidence import make_snapshot_locked
        transfer_snapshot = make_snapshot_locked(order, plan['calculation'])
    from wallet.refund_deposit import enabled as refund_deposit_enabled
    if any(item['deposit_units'] for item in plan['providers']) and not refund_deposit_enabled():
        raise ValidationError('退款押金处理尚未启用，请联系管理员核对')
    if not proposal.refund_units:
        raise ValidationError('零退款的协商终止处理尚未接通')
    if order.consumption_confirmed_at:
        raise ValidationError('订单实销已确认，请先核对')
    from .direct_payment_models import DirectPaymentIntent
    if DirectPaymentIntent.objects.filter(order=order).exists():
        raise ValidationError('微信直付订单的协商退款尚未接通')
    from .models import OrderPlatformSubsidy
    if OrderPlatformSubsidy.objects.filter(order=order).exists():
        raise ValidationError('平台补贴订单的协商退款尚未接通')
    precise = proposal.precise_basis is not None
    from .precise_team_recovery import WALLET_EVIDENCE, capture_wallets, needs_team_recovery
    team_recovery = needs_team_recovery(proposal.precise_basis)
    full_wallet_key = full_refund_wallet_key(proposal.precise_basis)
    selected_principal = precise and proposal.precise_basis.get('selected_principal')
    discount = precise and proposal.precise_basis.get('ordinary_discount')
    burden_units = terms_unit(proposal.precise_basis)
    if order.funding_terms is None and order.point_allocations.exists() and not precise:
        raise ValidationError('历史付款来源须先核对，暂不能自动退款')
    payment = order.transactions.select_for_update().select_related('wallet').get(
        tx_type='PAY', status='SUCCESS', reversal_of__isnull=True)
    customer = Wallet.objects.select_for_update().get(pk=payment.wallet_id)
    legacy_wallet_basis = None
    if not precise and customer.coin_units_per_coin == COIN_HUNDREDTHS:
        from .legacy_negotiation_wallet import basis_for
        from wallet.deposit_amounts import precise_cash_deposit_ready
        providers = plan['providers']
        if len(providers) != 1 or not customer.is_active or order.business_cycle != order.customer_account.business_cycle:
            raise ValidationError('旧协商老板钱包或业务周期待核对')
        item = providers[0]
        wallet, assignment, profile = item['wallet'], item['assignment'], item['profile']
        if (item['wallet_units'] or item['deposit_units'] or item['shortfall_units']
                or plan['calculation']['rounding_to_store_units'] or not wallet or wallet.coin_units_per_coin != COIN_HUNDREDTHS
                or not precise_cash_deposit_ready(profile)
                or assignment.provider_business_cycle != assignment.provider_account.business_cycle):
            raise ValidationError('旧协商的陪玩待结收益、钱包或业务周期待核对')
        from wallet.models import get_platform_wallet
        shop = get_platform_wallet(for_update=True)
        if not shop.is_active or shop.coin_units_per_coin != COIN_HUNDREDTHS:
            raise ValidationError('旧协商的门店钱包单位待核对')
        legacy_wallet_basis = basis_for(order, proposal, customer)
    units = COIN_HUNDREDTHS if precise or legacy_wallet_basis else LEGACY_COIN_UNITS
    credit = convert_coin_units(proposal.refund_units, LEGACY_COIN_UNITS, units)
    if customer.coin_units_per_coin != units or not customer.is_active:
        raise ValidationError('老板钱包归属或记账单位待核对')
    if customer.balance + credit > coin_amount_limit(units):
        raise ValidationError('老板钱包余额超过系统范围')
    from engagement.refunds import lock_refund_vip_operation
    vip_operation = lock_refund_vip_operation()
    discount_coupon = None
    if discount:
        from .precise_discount import verify_terms
        from .settlement import SettlementError

        try:
            discount_coupon = verify_terms(order, order.precise_settlement, list(order.providers.order_by('pk')),
                                           lock_coupon=True)['coupon']
        except SettlementError as exc:
            raise ValidationError(str(exc)) from exc

    affected = {item['account_id']: item for item in proposal.provider_terms}
    from .addon_main_deduction import deductions_at
    from .precise_team_negotiation import original_income, previous_paid_seat, team_rebalances_funding
    prior_addon_deductions = deductions_at(order)
    previous_paid = previous_paid_seat(proposal.precise_basis)
    allocations = []
    for assignment in order.providers.select_for_update().order_by('pk'):
        term = affected.get(assignment.provider_account_id)
        amount = term['burden_units'] if term else 0
        income = original_income(proposal.precise_basis, assignment) - prior_addon_deductions.get(assignment.provider_account_id, 0)
        retained = term['retained_units'] if term else income
        if previous_paid and assignment.pk == previous_paid['assignment_id']:
            retained = previous_paid['retained']
        allocations.append({'key':f'provider:{assignment.pk}', 'role':'PROVIDER',
            'account_id':assignment.provider_account_id, 'user_id':assignment.provider_id,
            'share_id':assignment.pk, 'entitlement':term['original_income_units'] if term else income, 'amount':amount,
            'retained':retained,
            'settled':bool(assignment.settled_at),
            **({'coin_units_per_coin': burden_units} if burden_units != LEGACY_COIN_UNITS else {})})
    if book_enabled or full_wallet_key or discount or team_recovery:
        operator = current_refund_staff(operator)
    from .precise_discount_funding import SHORTFALL_KEY, REFUND_FUNDING_KEY, capture_refund_funding, verify_refund_source_allocations
    if discount and SHORTFALL_KEY in discount:
        verify_refund_source_allocations(order, require_confirmed=(is_mixed_full_refund(proposal.precise_basis)
            or releases_funding_after_partial_refund(proposal.precise_basis)))
    if precise and proposal.precise_basis.get('staff_grab', {}).get('reserved'):
        verify_refund_source_allocations(order, require_confirmed=True)
    if precise and proposal.precise_basis.get('team', {}).get('staff_grab', {}).get('reserved'):
        verify_refund_source_allocations(order, require_confirmed=True)
    refund = OrderRefund.objects.create(order=order, amount=proposal.refund_units, reason=proposal.explanation,
        operator=legacy_operator, operator_account=operator, client_request_id=request_id,
        request_fingerprint=request_fingerprint(proposal.refund_units, proposal.explanation,
                                                {'proposal_id':proposal.pk, 'terms_hash':proposal.terms_hash}),
        negotiated_allocation=allocations)
    before = customer.balance
    customer.balance += credit
    customer.save(update_fields=['balance'])
    customer_tx = Transaction.objects.create(wallet=customer, order=order, tx_type='REFUND', amount=credit,
        coin_units_per_coin=units,
        balance_before=before, balance_after=customer.balance, operator=legacy_operator, operator_account=operator,
        remark=f'协商退款：{order.order_no}')
    prior_selected_refund = None
    if selected_principal:
        from engagement.funding_wallet import refund_locked_order_funding
        if selected_principal['version'] == 3:
            refund_locked_order_funding(order, customer, refund.amount, verified_precise_wallet=True)
        else:
            team = proposal.precise_basis.get('team') or {}
            if team.get('version') == 2 and team.get('staff_grab'):
                prior_selected_refund = OrderRefund.objects.get(pk=team['previous'][2], order=order)
            refund_locked_order_funding(order, customer, refund.amount, selected_principal_payment=payment,
                                        allow_mixed_principal_refund=selected_principal['version'] in (2, 4),
                                        allow_nonprincipal_return=(selected_principal['version'] == 4
                                            or team_rebalances_funding(proposal.precise_basis)),
                                        prior_selected_refund=prior_selected_refund)
        refund.customer_transaction = customer_tx
    elif precise:
        from engagement.default_funding_refunds import refund_default_sources
        refund_default_sources(order, refund.amount, wallet_units=units)
        refund.customer_transaction = customer_tx
    elif legacy_wallet_basis:
        from engagement.funding_wallet import refund_locked_order_funding
        refund_locked_order_funding(order, customer, refund.amount, legacy_signed_principal=True)
        refund.customer_transaction = customer_tx
    elif order.funding_terms is not None:
        from engagement.funding_wallet import refund_locked_order_funding
        refund_locked_order_funding(order, customer, proposal.refund_units)
    from engagement.services import reverse_order_points
    reverse_order_points(order, refund=refund)
    from engagement.refunds import reverse_refund_benefits
    refund.benefit_effects = reverse_refund_benefits(order, refund, operator, vip_operation=vip_operation)
    refund.benefit_effects['negotiation_execution_version'] = 1
    if legacy_wallet_basis:
        from .legacy_negotiation_wallet import EVIDENCE_KEY
        refund.benefit_effects[EVIDENCE_KEY] = legacy_wallet_basis
    if precise:
        from .precise_team_negotiation import BOTH_SEATS_REFUND_VERSION, covers_both_seats
        if covers_both_seats(proposal.precise_basis):
            refund.benefit_effects[BOTH_SEATS_REFUND_VERSION] = 1
        refund.benefit_effects['preexisting_completion_at'] = order.completed_at.isoformat() if order.completed_at else None
        if burden_units == COIN_HUNDREDTHS and any(item['deposit_units'] for item in plan['providers']):
            refund.benefit_effects[CASH_DEPOSIT_RECOVERY_VERSION] = 1
        if proposal.precise_basis.get('fixed_commission'):
            refund.benefit_effects[FIXED_REFUND_VERSION] = 1
        if selected_principal:
            refund.benefit_effects[SELECTED_PRINCIPAL_REFUND_VERSION] = selected_principal['version']
        if proposal.precise_basis.get('vip_renewal'):
            refund.benefit_effects[VIP_RENEWAL_REFUND_VERSION] = proposal.precise_basis['vip_renewal']['version']
        if discount:
            refund.benefit_effects[ORDINARY_DISCOUNT_REFUND_VERSION] = discount['version']
    if transfer_snapshot:
        refund.benefit_effects['ordinary_transfer_negotiation_version'] = 1
    cumulative_amount = refund.amount + (prior_selected_refund.amount if prior_selected_refund else 0)
    full = cumulative_amount == order.amount
    if discount:
        from coupons.benefits import restore_order_coupons
        from .precise_discount import coupon_outcome

        if full and discount_coupon and discount_coupon['restore_on_refund'] and restore_order_coupons(
                order, user_coupon_id=discount_coupon['user_coupon_id']) != 1:
            raise ValidationError('百分位优惠订单的原券返还待核对')
        refund.benefit_effects['order_coupon_results'] = coupon_outcome(discount_coupon, full=full)
        if SHORTFALL_KEY in discount:
            refund.benefit_effects[REFUND_FUNDING_KEY] = capture_refund_funding(refund, customer_tx, proposal.terms_hash)
    elif full:
        from coupons.benefits import restore_order_coupons
        from coupons.models import UserCoupon
        coupons = list(UserCoupon.objects.select_for_update().filter(
            order=order, status=UserCoupon.Status.USED).select_related('coupon').order_by('pk'))
        restore_order_coupons(order)
        if coupons:
            refund.benefit_effects['order_coupon_results'] = [
                {'name': row.coupon.name, 'outcome': 'RETURNED' if row.restore_on_refund else 'NOT_RETURNED'}
                for row in coupons]
    execution = NegotiationExecution.objects.create(proposal=proposal, refund=refund, customer_transaction=customer_tx,
        operator=operator, terms_hash=proposal.terms_hash, allocation_hash=_allocation_hash(allocations), accepted_at=proposal.accepted_at,
        unaffected_report_evidence=(proposal.precise_basis or {}).get('team', {}).get('prior_paid', {}),
        rounding_to_store_units=plan['calculation']['rounding_to_store_units'])
    if team_recovery:
        refund.benefit_effects[WALLET_EVIDENCE] = capture_wallets(execution, plan['providers'])
    if transfer_snapshot:
        from .negotiation_transfer_evidence import persist_locked
        persist_locked(execution, transfer_snapshot)
    for item in plan['providers']:
        wallet, wallet_tx, deficit = item['wallet'], None, None
        if full_wallet_key:
            refund.benefit_effects[full_wallet_key] = full_wallet_evidence(
                wallet, item['assignment'], execution.created_at)
        if item['wallet_units']:
            before = wallet.balance; wallet.balance -= item['wallet_units']; wallet.save(update_fields=['balance'])
            wallet_tx = Transaction.objects.create(wallet=wallet, order=order, tx_type='REFUND', amount=-item['wallet_units'],
                coin_units_per_coin=burden_units,
                balance_before=before, balance_after=wallet.balance, operator=legacy_operator, operator_account=operator,
                remark=f'协商退款承担：{order.order_no}')
        if item['deposit_units']:
            from wallet.refund_deposit import charge_refund_deposit
            try:
                deficit = charge_refund_deposit(refund=refund, profile=item['profile'], amount=item['deposit_units'],
                                                operator=legacy_operator, operator_account=operator, units=burden_units)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
        term = affected[item['account_id']]
        NegotiationExecutionShare.objects.create(execution=execution, assignment=item['assignment'],
            account_id=item['account_id'], original_income=term['original_income_units'], burden=term['burden_units'],
            pending_deduction=item['pending_units'], wallet_deduction=item['wallet_units'],
            deposit_deduction=item['deposit_units'], retained_income=term['retained_units'],
            coin_units_per_coin=burden_units,
            wallet_transaction=wallet_tx, deposit_deficit=deficit)
    refund.recovered_amount = sum(item['wallet_units'] + item['deposit_units'] for item in plan['providers'])
    refund.recovered_coin_units_per_coin = burden_units
    refund.save(update_fields=['recovered_amount', 'recovered_coin_units_per_coin', 'benefit_effects', 'customer_transaction'])
    from django.utils import timezone
    order.payment_status = order.PaymentStatus.REFUNDED if full else order.PaymentStatus.PARTIALLY_REFUNDED
    order.refunded_at = timezone.now()
    order.save(update_fields=['payment_status', 'refunded_at', 'updated_at'])
    if (proposal.precise_basis or {}).get('team', {}).get('version') == 2:
        from .precise_team_negotiation import record_followup
        record_followup(order, execution)
    if not transfer_snapshot:
        from .original_attribution import mark_review
        mark_review(order, '协商退款后原价份额待核对')
    verify_execution(execution)
    return execution
