"""Signed, per-refund release of a started staff team's original reservations."""
from copy import copy

from django.core import signing
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import NegotiationExecution, OrderPreciseFundingRelease
from .points_funding_allocation import PointsFundingAllocationError, plan_rebalance
from .precise_team_negotiation import (
    basis_for, previous_paid_seat, required_team_funding, round_facts, staff_prior_paid_team, team_rebalances_funding,
    verify_linked_payout,
)


SNAPSHOT_KEY = 'precise_team_funding_release'
SALT = 'orders.precise-team-funding-release.v1'


def _previous(execution):
    team = execution.proposal.precise_basis['team']
    if team['version'] != 2:
        return None
    order = execution.refund.order
    proof = team['previous']
    previous = NegotiationExecution.objects.filter(pk=proof[0], refund__order=order).select_related(
        'proposal', 'refund__order', 'customer_transaction').first()
    if (not previous or round_facts(previous) != proof or previous.proposal.case_id != execution.proposal.case_id
            or previous.proposal.precise_basis.get('team', {}).get('version') != 1
            or not previous.termination_processed_at
            or not previous.termination_processed_at < execution.refund.created_at):
        raise ValidationError('双陪本轮释放缺少前轮实退凭证')
    return previous


def _verified_refunded_credit(execution):
    from engagement.selected_funding_precision import fingerprint_rows, verify_principal_for_negotiation
    from .negotiation_execution import verify_execution_request
    from .negotiation_proposals import _decisions, _verified
    from .negotiation_termination import verify_refund_episode_closed
    from .precise_negotiation import _exact_credit

    refund, credit, basis = execution.refund, execution.customer_transaction, execution.proposal.precise_basis
    order = refund.order
    cutoff = execution.termination_processed_at
    store = current_store()
    if (not store or order._state.db != store.database_alias or execution.proposal.case.order_id != order.pk
            or not cutoff or not _exact_credit(credit, order, Transaction.TxType.REFUND,
                basis['partial_refund']['refund_hundredths'], refund.created_at)
            or not credit.created_at <= execution.created_at <= cutoff
            or (credit.pk, credit.wallet_id, credit.wallet.account_id, credit.wallet.user_id) != (
                refund.customer_transaction_id, basis['wallet_id'], order.customer_account_id, order.customer_id)):
        raise ValidationError('双陪本轮释放与原实际退款不符')
    case = type(execution.proposal.case).objects.get(pk=execution.proposal.case_id)
    episode = copy(case)
    episode.created_at = execution.proposal.case_opened_at
    episode.client_request_id = execution.proposal.case_request_id
    _verified(episode, execution.proposal)
    _decisions(episode, execution.proposal)
    verify_execution_request(execution)
    verify_refund_episode_closed(execution, case)
    refunds = list(order.refund_records.select_related('customer_transaction__wallet').order_by('created_at', 'pk')[:3])
    if len(refunds) not in (1, 2) or refund.pk not in {row.pk for row in refunds}:
        raise ValidationError('双陪本轮释放缺少原退款序列')
    returned = 0
    for row in refunds:
        value = convert_coin_units(row.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        if (not _exact_credit(row.customer_transaction, order, 'REFUND', value, row.created_at)
                or row.customer_transaction.wallet_id != credit.wallet_id):
            raise ValidationError('双陪的原退款流水待核对')
        returned += value
    payment = order.transactions.select_related('wallet').filter(pk=basis['payment_id']).first()
    if not payment or payment.wallet_id != credit.wallet_id:
        raise ValidationError('双陪本轮释放缺少原扣款')
    sources = verify_principal_for_negotiation(order, payment, returned=returned, allow_mixed=True,
                                               allow_nonprincipal_return=True)
    if fingerprint_rows(sources) != basis['sources']:
        raise ValidationError('双陪本轮释放缺少原扣款批次')
    return credit, sum(row.amount for row in refunds)


def _facts(execution, earlier):
    from .precise_discount_funding_release import verify_original_allocations_for_read

    credit, returned_total = _verified_refunded_credit(execution)
    refund, basis = execution.refund, execution.proposal.precise_basis
    order = refund.order
    allocations = list(order.service_funding_allocations.filter(created_at__lte=refund.created_at)
                       .select_related('receipt').order_by('pk'))
    if [[row.pk, row.amount] for row in allocations] != basis['team']['staff_grab'].get('reserved', []):
        raise ValidationError('双陪本轮释放缺少原预留清单')
    # The use ledger scanner calls this proof. It may check original control
    # operations, but must never call back into the use ledger scanner.
    retained_addon = basis['team'].get('retained_addon')
    if staff_prior_paid_team(basis) or previous_paid_seat(basis) or retained_addon:
        previous = _previous(execution)
        episode = copy(execution.proposal.case)
        episode.created_at = execution.proposal.case_opened_at
        episode.client_request_id = execution.proposal.case_request_id
        original = basis_for(order, getattr(order, 'precise_settlement', None), list(order.providers.order_by('pk')),
            execution.proposal.affected_accounts, refund=refund, requested=refund.amount, lock=False,
            previous=previous, returned_total=returned_total,
            proposal_at=execution.proposal.created_at, case=episode, verify_usage=False)
        if original != basis:
            raise ValidationError('双陪原到账或补资凭证待核对')
        if previous_paid_seat(basis) or retained_addon:
            from .precise_team_recovery import verify_recovery

            shares = list(execution.shares.select_related('assignment', 'settled_report', 'income_transaction__wallet')[:2])
            if len(shares) != 1 or shares[0].account_id != basis['scope']:
                raise ValidationError('双陪本轮承担席位待核对')
            verify_recovery(execution, shares)
            verify_linked_payout(order, execution, shares[0], earliest=execution.termination_processed_at,
                                 finalized_at=execution.finalized_at)
            if retained_addon:
                from .precise_team_retained_addon import verified_credit_ids

                verified_credit_ids(order, execution, retained_addon)
    else:
        verify_original_allocations_for_read(order, allocations, cutoff=refund.created_at, verify_usage=False)
    required = required_team_funding(basis)
    try:
        plan = plan_rebalance(allocations=[(row.pk, row.amount, earlier.get(row.pk, 0)) for row in allocations],
                             required=required)
    except PointsFundingAllocationError as exc:
        raise ValidationError('双陪本轮释放后的净补资待核对') from exc
    releases = [[row.allocation_id, row.amount] for row in plan.release_parts]
    return {'version': 1, 'store': current_store().slug, 'order_id': order.pk, 'payment_id': basis['payment_id'],
            'execution_id': execution.pk, 'terms_hash': execution.terms_hash, 'refund_id': refund.pk,
            'credit_id': credit.pk, 'closed_at': execution.termination_processed_at.isoformat(), 'required': required,
            'allocations': [[row.pk, row.receipt_id, row.amount] for row in allocations],
            'earlier': [[pk, amount] for pk, amount in sorted(earlier.items())], 'released': releases}


def verified_released(execution):
    """Verify closed revisions without rescanning the receipt usage ledger."""
    basis, refund = execution.proposal.precise_basis, execution.refund
    if not isinstance(refund.benefit_effects, dict):
        raise ValidationError('双陪本轮缺少退款资金凭证')
    earlier = _previous_releases(execution)
    rows = list(OrderPreciseFundingRelease.objects.filter(refund=refund).order_by('-allocation_id'))
    saved = refund.benefit_effects.get(SNAPSHOT_KEY)
    if not team_rebalances_funding(basis):
        if rows or saved is not None:
            raise ValidationError('双陪原本金退款存在未核对的补资释放')
        return earlier
    if not execution.termination_processed_at and not rows and saved is None:
        return earlier
    expected = _facts(execution, earlier)
    try:
        signed = signing.loads(saved, salt=SALT) if isinstance(saved, str) else None
    except signing.BadSignature as exc:
        raise ValidationError('双陪本轮释放签名待核对') from exc
    if (signed != expected or [[row.allocation_id, row.amount] for row in rows] != expected['released']
            or any(row.created_at < execution.termination_processed_at for row in rows)):
        raise ValidationError('双陪本轮释放的原金额待核对')
    return {**earlier, **{row.allocation_id: earlier.get(row.allocation_id, 0) + row.amount for row in rows}}


def _previous_releases(execution):
    previous = _previous(execution)
    if previous is None:
        return {}
    if (team_rebalances_funding(execution.proposal.precise_basis)
            and not team_rebalances_funding(previous.proposal.precise_basis)):
        _verified_refunded_credit(previous)
    return verified_released(previous)


def post_locked(execution):
    from stores.db import transaction
    from .precise_discount_funding_release import post_releases_locked

    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('双陪退款释放须在本店资金事务内执行')
    refund = execution.refund
    facts = _facts(execution, _previous_releases(execution))
    refund.benefit_effects[SNAPSHOT_KEY] = signing.dumps(facts, salt=SALT)
    refund.save(update_fields=['benefit_effects'])
    try:
        post_releases_locked(refund, facts['released'])
    except DjangoValidationError as exc:
        raise ValidationError('双陪退款的原补资释放待核对') from exc
    verified_released(execution)
