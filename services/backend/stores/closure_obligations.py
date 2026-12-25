"""Store-wide, query-only closure obligation inventory.

This module deliberately does not call per-account refund or retirement helpers:
those helpers have their own locking and lifecycle prerequisites.  A successful
empty query is the only way a reliable category can report zero.
"""
from __future__ import annotations

from collections import Counter

from django.db import DatabaseError, InterfaceError
from django.db.models import Exists, OuterRef, Q

from common.canonical_json import digest

from console.models import AdminAuditLog
from console.payroll_calculation import fingerprint, verified_payroll_run_lines
from console.payroll_models import (
    PayrollRun, PayrollSeparationSettlement, SalaryActivity, SalaryAssignment,
)
from engagement.models import MemberBenefitGrant, MemberTag, PointFundingLot, PointLedger, RewardClaim, RewardItem
from orders.models import AfterSale, Order, OrderContinuation, OrderProvider, Reservation
from wallet.models import (
    BossCard, IncomeHold, ProviderReport, RechargeGiftApproval, StoreCardRefundCase,
    StoreClosureBenefitGrantDisposal, StoreClosurePayrollConfirmation,
    StoreClosureRightsConfirmation, WithdrawRequest,
)
from wallet.closure_asset_models import benefit_grant_fingerprint
from wallet.store_card_refund_models import verify_refund_case_evidence
from wallet.money import LEGACY_COIN_UNITS
from wallet.refund_deposit_models import RefundDepositDeficit, RefundDepositRecoveryPermit
from wallet.wechat_recharge_models import WeChatRechargeIntent

from .context import current_database, current_store


CATEGORY_CODES = (
    'AFTERSALES',
    'DEPOSIT_DEFICITS',
    'GIFT_APPROVALS',
    'INCOME_HOLDS',
    'ORDERS',
    'OTHER_RIGHTS',
    'PAYROLL',
    'RECOVERY_PERMITS',
    'REPORTS',
    'RESERVATIONS',
    'REWARD_CLAIMS',
    'WITHDRAWALS',
)
_FACT_VERSION = 1


def _blocker(code, resource, reference):
    return {'code': code, 'resource': resource, 'reference': reference}


def _record_blocker(code, resource, pk):
    return _blocker(code, resource, f'{resource}:{pk}')


def _store_blocker(store, code, resource):
    return _blocker(code, resource, f'store:{store.pk}')


def _status_rows(queryset, *, resource, blocker_code, amounts=(), kind_field=None):
    fields = ['pk', 'status']
    if kind_field:
        fields.append(kind_field)
    fields.extend(amounts)
    rows = list(queryset.order_by('pk').values_list(*fields))
    facts, blockers = [], []
    for row in rows:
        pk, status = row[:2]
        offset = 2
        fact = {'id': pk, 'type': resource, 'status': status}
        if kind_field:
            fact['kind'] = row[offset]
            offset += 1
        for field, value in zip(amounts, row[offset:]):
            fact[field] = value
        facts.append(fact)
        blockers.append(_record_blocker(blocker_code, resource, pk))
    return len(facts), facts, blockers, 'VERIFIED'


def _read_aftersales(store):
    rows = AfterSale.objects.using(store.database_alias).filter(status='OPEN')
    return _status_rows(
        rows, resource='aftersale', blocker_code='AFTERSALES_OPEN',
    )


def _read_deposit_deficits(store):
    rows = list(
        RefundDepositDeficit.objects.using(store.database_alias)
        .filter(closed_at__isnull=True)
        .order_by('pk')
        .values_list('pk', 'amount', 'remaining', 'coin_units_per_coin', 'remaining_coin_units_per_coin')
    )
    facts = [
        {
            'id': pk, 'type': 'refund_deposit_deficit', 'status': 'OPEN',
            'amount': amount, 'remaining': remaining,
            **({'coin_units_per_coin': original_units, 'remaining_coin_units_per_coin': units}
               if original_units != LEGACY_COIN_UNITS or units != LEGACY_COIN_UNITS else {}),
        }
        for pk, amount, remaining, original_units, units in rows
    ]
    blockers = [
        _record_blocker('DEPOSIT_DEFICITS_OPEN', 'refund_deposit_deficit', pk)
        for pk, _amount, _remaining, _original_units, _units in rows
    ]
    return len(facts), facts, blockers, 'VERIFIED'


def _read_gift_approvals(store):
    rows = RechargeGiftApproval.objects.using(store.database_alias).filter(status='PENDING')
    return _status_rows(
        rows, resource='recharge_gift_approval', blocker_code='GIFT_APPROVALS_PENDING',
        amounts=('standard_amount', 'requested_amount'),
    )


def _read_income_holds(store):
    rows = list(
        IncomeHold.objects.using(store.database_alias)
        .filter(released_at__isnull=True, cancelled_at__isnull=True)
        .order_by('pk')
        .values_list('pk', 'amount', 'recovered_amount')
    )
    facts = [
        {
            'id': pk, 'type': 'income_hold', 'status': 'UNRELEASED',
            'amount': amount, 'recovered_amount': recovered_amount,
        }
        for pk, amount, recovered_amount in rows
    ]
    blockers = [
        _record_blocker('INCOME_HOLDS_UNRELEASED', 'income_hold', pk)
        for pk, _amount, _recovered_amount in rows
    ]
    return len(facts), facts, blockers, 'VERIFIED'


def _read_orders(store):
    alias = store.database_alias
    outstanding = Q(status__in=[
        Order.Status.PENDING, Order.Status.GRABBED, Order.Status.IN_SERVICE,
    ])
    outstanding |= Q(status=Order.Status.COMPLETED, settled_at__isnull=True)
    orders = list(
        Order.objects.using(alias)
        .filter(outstanding)
        .order_by('pk')
        .values_list(
            'pk', 'status', 'payment_status', 'settled_at', 'amount',
            'provider_income', 'inviter_commission',
        )
    )
    # A completed header can be final while one provider share is still unpaid.
    # Count unique orders, but retain each outstanding share as a separate fact.
    shares = list(
        OrderProvider.objects.using(alias)
        .filter(order__status=Order.Status.COMPLETED, settled_at__isnull=True)
        .order_by('pk')
        .values_list(
            'pk', 'order_id', 'settlement_base', 'provider_income', 'released_at',
        )
    )
    facts, blockers, order_ids = [], [], set()
    for pk, status, payment_status, settled_at, amount, provider_income, inviter_commission in orders:
        order_ids.add(pk)
        facts.append({
            'id': pk, 'type': 'order', 'status': status,
            'payment_status': payment_status, 'settled': settled_at is not None,
            'amount': amount, 'provider_income': provider_income,
            'inviter_commission': inviter_commission,
        })
        blockers.append(_record_blocker('ORDERS_OUTSTANDING', 'order', pk))
    for pk, order_id, settlement_base, provider_income, released_at in shares:
        order_ids.add(order_id)
        facts.append({
            'id': pk, 'type': 'order_provider', 'order_id': order_id,
            'status': 'UNSETTLED', 'settlement_base': settlement_base,
            'provider_income': provider_income, 'released': released_at is not None,
        })
        blockers.append(_record_blocker('ORDERS_OUTSTANDING', 'order_provider', pk))
    return len(order_ids), facts, blockers, 'VERIFIED'


def other_rights_concrete(store):
    """Return current concrete OTHER_RIGHTS facts and blockers without a confirmation."""
    from wallet.wechat_recharge import RechargeIntentConflict
    from wallet.wechat_recharge_closure import verified_closure_refund
    from wallet.wechat_recharge_external_refunds import external_refund_completed
    from wallet.wechat_recharge_termination import verified_channel_closure
    from .models import StoreClosureNotice, StoreGuaranteeContract
    from .guarantee import GuaranteeError, contract_summary, public_status
    from .platform_pass_repayment_read import reconciliation_snapshot

    alias = store.database_alias
    facts, blockers = [], []
    failed = False
    grants = list(MemberBenefitGrant.objects.using(alias).order_by('pk'))
    disposals = {
        row.grant_id: row
        for row in StoreClosureBenefitGrantDisposal.objects.using(alias).all()
    }
    for grant in grants:
        disposal = disposals.get(grant.pk)
        disposed = bool(
            disposal is not None and disposal.action == 'WRITE_OFF'
            and disposal.grant_snapshot_sha256 == benefit_grant_fingerprint(grant)
        )
        facts.append({
            'id': grant.pk, 'type': 'member_benefit_grant', 'kind': grant.kind,
            'quantity': grant.quantity,
            'disposition': 'DISPOSED' if disposed else 'UNSETTLED',
        })
        if not disposed:
            blockers.append(_record_blocker(
                'MEMBER_BENEFIT_GRANT_UNSETTLED', 'member_benefit_grant', grant.pk,
            ))
    exposed = (Q(last_submit_at__isnull=False) | Q(payment_expires_at__isnull=False) | ~Q(prepay_id='')
               | ~Q(notify_url='') | ~Q(channel_close_evidence='') | ~Q(refund_observation='')
               | Q(refund_transaction_id__isnull=False))
    needs_verification = (Q(channel_closed_at__isnull=True) | ~Q(channel_close_evidence='')
                          | ~Q(refund_observation='') | Q(refund_transaction_id__isnull=False))
    orders = WeChatRechargeIntent.objects.using(alias).filter(
        Q(channel_receipt__isnull=False, channel_receipt__recharge__isnull=True)
        | (Q(channel_receipt__isnull=True) & exposed & needs_verification)
    ).select_related('channel_receipt__closure_refund').order_by('pk')
    notice = StoreClosureNotice.objects.filter(store_id=store.pk).first()
    # One read puts a payment racing its callback on exactly one side.
    for order in orders:
        receipt = getattr(order, 'channel_receipt', None)
        if receipt:
            if verified_closure_refund(receipt, notice):
                continue
            try:
                if external_refund_completed(receipt, notice):
                    continue
            except RechargeIntentConflict:
                pass
            code, resource, pk = 'WECHAT_RECHARGE_PENDING', 'wechat_recharge_receipt', receipt.pk
        else:
            if verified_channel_closure(order):
                continue
            code, resource, pk = 'WECHAT_RECHARGE_ORDER_UNRESOLVED', 'wechat_recharge_intent', order.pk
        facts.append({'id': pk, 'type': resource, 'amount_fen': order.amount_fen})
        blockers.append(_record_blocker(code, resource, pk))
    resource = 'provider_pass_refund'
    try:
        repayment = reconciliation_snapshot(store)
    except (DatabaseError, InterfaceError):
        failed = True
        facts.append({'type': resource, 'status': 'READ_FAILED'})
        blockers.append(_store_blocker(store, 'PASS_REFUND_REPAYMENT_READ_FAILED', resource))
    else:
        if not repayment['refunds'] and repayment['status'] != 'OK':
            facts.append({'type': resource, 'status': repayment['status']})
            blockers.append(_store_blocker(store, 'PASS_REFUND_REPAYMENT_REVIEW', resource))
        # A shared receipt only reduces this obligation once allocated to the refund.
        for refund in repayment['refunds']:
            remaining = refund['remaining_coin_hundredths']
            if remaining == 0:
                continue
            pk = refund['refund_id']
            status = 'REVIEW' if remaining is None else 'OUTSTANDING'
            facts.append({
                'id': pk, 'type': resource, 'status': status,
                'remaining_coin_hundredths': remaining,
            })
            blockers.append(_record_blocker(f'PASS_REFUND_REPAYMENT_{status}', resource, pk))
    contract = StoreGuaranteeContract.objects.filter(store_id=store.pk).first()
    if contract is not None:
        try:
            summary = contract_summary(contract)
            public = public_status(store)
        except GuaranteeError:
            facts.append({
                'id': str(contract.pk), 'type': 'store_guarantee_contract', 'status': 'REVIEW',
            })
            blockers.append(_record_blocker(
                'GUARANTEE_REFUND_PENDING', 'store_guarantee_contract', contract.pk,
            ))
        else:
            facts.append({
                'id': str(contract.pk), 'type': 'store_guarantee_contract',
                'status': summary['status'], 'public_status': public['status'],
                'amount_due_fen': summary['amount_due_fen'],
                'net_received_fen': summary['net_received_fen'],
            })
            if summary['net_received_fen'] != 0 or public['status'] == 'PENDING_REVIEW':
                blockers.append(_record_blocker(
                    'GUARANTEE_REFUND_PENDING', 'store_guarantee_contract', contract.pk,
                ))
    cards = list(BossCard.objects.using(alias).order_by('pk'))
    cases = list(StoreCardRefundCase.objects.using(alias).select_related('card').order_by('pk'))
    cases_by_card = {}
    for case in cases:
        cases_by_card.setdefault(case.card_id, []).append(case)
        facts.append({
            'id': str(case.pk), 'type': 'store_card_refund_case',
            'card_id': case.card_id, 'status': case.status,
        })
        if case.status == 'FROZEN':
            blockers.append(_record_blocker(
                'STORE_CARD_REFUND_PENDING', 'store_card_refund_case', case.pk,
            ))
    for card in cards:
        facts.append({
            'id': card.pk, 'type': 'store_card', 'status': card.status,
            'principal_hundredths': card.principal_hundredths,
        })
        if card.principal_hundredths > 0 or card.status == BossCard.Status.FROZEN:
            blockers.append(_record_blocker('STORE_CARD_REFUND_PENDING', 'store_card', card.pk))
        for case in cases_by_card.get(card.pk, []):
            if case.status == 'PAID' and not verify_refund_case_evidence(case, card, store.slug):
                blockers.append(_record_blocker(
                    'STORE_CARD_REFUND_PENDING', 'store_card_refund_case', case.pk,
                ))
    return facts, blockers, failed


def _read_other_rights(store):
    facts, concrete_blockers, failed = other_rights_concrete(store)
    alias = store.database_alias
    confirmation = StoreClosureRightsConfirmation.objects.using(alias).order_by(
        '-confirmed_at', '-id',
    ).first()
    if confirmation is None:
        blockers = [_store_blocker(store, 'OTHER_RIGHTS_UNVERIFIABLE', 'other_rights')]
        blockers.extend(concrete_blockers)
        return None, facts, blockers, 'UNVERIFIABLE'
    facts.append({
        'id': str(confirmation.pk), 'type': 'closure_rights_confirmation',
        'confirmed_at': confirmation.confirmed_at.isoformat(),
        'proof_sha256': confirmation.proof_sha256,
    })
    if failed:
        return None, facts, concrete_blockers, 'UNVERIFIABLE'
    if concrete_blockers:
        return len(concrete_blockers), facts, concrete_blockers, 'VERIFIED'
    return 0, facts, [], 'CLEAR'


def _verified_payroll_run_amounts(run):
    amounts = {}
    for account_id, line in verified_payroll_run_lines(run).items():
        amount = line.get('total_fen')
        if type(amount) is not int:
            return {}
        amounts[account_id] = amount
    return amounts


def _payroll_separation_audits(alias, separations):
    references = Counter(row.reference.strip().casefold() for row in separations)
    candidates = {
        (row.confirmed_by_id, str(row.final_run_id), str(row.account_id)): row
        for row in separations
        if row.settled_fen > 0 and row.reference.strip() and references[row.reference.strip().casefold()] == 1
    }
    if not candidates:
        return {}

    audits = AdminAuditLog.objects.using(alias).filter(
        path='/api/admin/payroll/separation-settlements/', method='POST', status_code=200,
        resource='payroll', object_id='',
        operator_account_id__in={actor_id for actor_id, _, _ in candidates},
    ).order_by('pk').values_list('pk', 'operator_account_id', 'request_body', 'created_at')
    verified, amounts_by_run = {}, {}
    for pk, actor_id, body, created_at in audits.iterator():
        if not isinstance(body, dict) or body.get('all_wages_settled') is not True:
            continue
        # These actions share the POST route but never record a separation payment.
        if body.get('action') in ('reemploy', 'set_reemployment_plan'):
            continue
        run_id, account_id, amount = body.get('run_id'), body.get('account_id'), body.get('settled_fen')
        reference, note = body.get('reference'), body.get('note', '')
        if (type(run_id) not in (int, str) or type(account_id) not in (int, str) or type(amount) is not int
                or not isinstance(reference, str) or not isinstance(note, str)):
            continue
        # Match the saved IDs' decimal form without parsing or coercing audit strings.
        row = candidates.get((actor_id, str(run_id), str(account_id)))
        if (row is None or row.pk in verified or row.settled_fen != amount or row.reference != reference.strip()
                or row.note != note.strip() or created_at < row.confirmed_at):
            continue
        run = row.final_run
        if run.pk not in amounts_by_run:
            amounts_by_run[run.pk] = _verified_payroll_run_amounts(run)
        if run.confirmed_at <= row.confirmed_at and amounts_by_run[run.pk].get(row.account_id) == amount:
            verified[row.pk] = pk
    return verified


_MISSING = object()


def _payroll_iso(value):
    return value.isoformat() if value is not None else None


def payroll_activity_fingerprint(activity):
    """Hash the mutable wage facts of one salary activity after payroll coverage."""
    order = getattr(activity, 'order', None) if activity.order_id else None
    recharge = getattr(activity, 'recharge', None) if activity.recharge_id else None
    recharge_tx = getattr(recharge, 'recharge_tx', None) if recharge is not None else None
    aftersale = getattr(activity, 'aftersale', None) if activity.aftersale_id else None
    return digest({
        'version': 1,
        'id': activity.pk,
        'account_id': activity.account_id,
        'kind': activity.kind,
        'source_key': activity.source_key,
        'client_request_id': activity.client_request_id,
        'request_fingerprint': activity.request_fingerprint,
        'is_void': activity.is_void,
        'order_id': activity.order_id,
        'order': None if order is None else {
            'id': order.pk, 'amount': order.amount, 'status': order.status,
            'payment_status': order.payment_status,
            'settled_at': _payroll_iso(order.settled_at),
        },
        'recharge_id': activity.recharge_id,
        'recharge': None if recharge is None else {
            'id': recharge.pk, 'amount': recharge.amount, 'gift_amount': recharge.gift_amount,
            'recharge_tx_id': recharge.recharge_tx_id,
            'recharge_tx': None if recharge_tx is None else {
                'id': recharge_tx.pk, 'amount': recharge_tx.amount, 'status': recharge_tx.status,
            },
        },
        'aftersale_id': activity.aftersale_id,
        'aftersale': None if aftersale is None else {
            'id': aftersale.pk, 'status': aftersale.status,
            'resolved_at': _payroll_iso(aftersale.resolved_at),
        },
        'source_snapshot': activity.source_snapshot,
        'performed_at': _payroll_iso(activity.performed_at),
        'recognition_month': _payroll_iso(activity.recognition_month),
        'reason': activity.reason,
        'created_by_id': activity.created_by_id,
        'created_at': _payroll_iso(activity.created_at),
    }, ascii_safe=False)


def _payroll_activity_rows(store):
    return list(
        SalaryActivity.objects.using(store.database_alias)
        .select_related('order', 'recharge__recharge_tx', 'aftersale').order_by('pk')
    )


def payroll_activity_fingerprints(store, *, activities=None):
    rows = _payroll_activity_rows(store) if activities is None else activities
    return {str(row.pk): payroll_activity_fingerprint(row) for row in rows}


def _valid_activity_fingerprints(value):
    return bool(
        isinstance(value, dict)
        and all(
            isinstance(key, str) and key.isdigit() and key.isascii()
            and isinstance(digest_value, str) and len(digest_value) == 64
            and all(char in '0123456789abcdef' for char in digest_value)
            for key, digest_value in value.items()
        )
    )


def payroll_outstanding(store, *, confirmed_fingerprints=_MISSING):
    """Return payroll facts and every current concrete unsettled payroll blocker."""
    alias = store.database_alias
    facts, blockers = [], []
    runs = list(PayrollRun.objects.using(alias).order_by('pk'))
    covered_months = set()
    covered_activity_ids = set()
    for run in runs:
        facts.append({
            'id': run.pk, 'type': 'payroll_run', 'month': run.month.isoformat(),
            'fingerprint': run.fingerprint,
        })
        covered_months.add(run.month)
        snapshot = run.snapshot
        if isinstance(snapshot, dict) and isinstance(snapshot.get('activity_ids'), list):
            covered_activity_ids.update(
                item for item in snapshot['activity_ids'] if type(item) is int
            )
    assignments = list(
        SalaryAssignment.objects.using(alias).order_by('pk').values_list('pk', 'month', 'account_id')
    )
    for pk, month, account_id in assignments:
        if month not in covered_months:
            facts.append({
                'id': pk, 'type': 'salary_assignment', 'account_id': account_id,
                'month': month.isoformat(), 'status': 'UNCONFIRMED',
            })
            blockers.append(_record_blocker(
                'PAYROLL_ASSIGNMENT_UNCONFIRMED', 'salary_assignment', pk,
            ))
    activity_rows = _payroll_activity_rows(store)
    activities_by_id = {row.pk: row for row in activity_rows}
    current_fingerprints = {
        row.pk: payroll_activity_fingerprint(row) for row in activity_rows
    }
    stored = None
    if confirmed_fingerprints is not _MISSING:
        if _valid_activity_fingerprints(confirmed_fingerprints):
            stored = confirmed_fingerprints
        else:
            blockers.append(_store_blocker(store, 'PAYROLL_ACTIVITY_UNVERIFIABLE', 'salary_activity'))
            stored = {}
    changed_ids = set()
    if stored is not None:
        for key, stored_fingerprint in stored.items():
            pk = int(key)
            if current_fingerprints.get(pk) != stored_fingerprint:
                changed_ids.add(pk)
                row = activities_by_id.get(pk)
                facts.append({
                    'id': pk, 'type': 'salary_activity',
                    'account_id': row.account_id if row is not None else None,
                    'kind': row.kind if row is not None else None,
                    'status': 'CHANGED',
                })
                blockers.append(_record_blocker('PAYROLL_ACTIVITY_CHANGED', 'salary_activity', pk))
    for row in activity_rows:
        if row.pk in changed_ids:
            continue
        if stored is not None and str(row.pk) in stored:
            if not row.is_void and row.pk not in covered_activity_ids:
                facts.append({
                    'id': row.pk, 'type': 'salary_activity', 'account_id': row.account_id,
                    'kind': row.kind, 'status': 'UNSETTLED',
                })
                blockers.append(_record_blocker(
                    'PAYROLL_ACTIVITY_UNSETTLED', 'salary_activity', row.pk,
                ))
            continue
        if row.is_void:
            continue
        if row.pk not in covered_activity_ids:
            facts.append({
                'id': row.pk, 'type': 'salary_activity', 'account_id': row.account_id,
                'kind': row.kind, 'status': 'UNSETTLED',
            })
            blockers.append(_record_blocker(
                'PAYROLL_ACTIVITY_UNSETTLED', 'salary_activity', row.pk,
            ))
        elif stored is not None:
            facts.append({
                'id': row.pk, 'type': 'salary_activity', 'account_id': row.account_id,
                'kind': row.kind, 'status': 'CHANGED',
            })
            blockers.append(_record_blocker('PAYROLL_ACTIVITY_CHANGED', 'salary_activity', row.pk))
    separations = list(
        PayrollSeparationSettlement.objects.using(alias).prefetch_related('final_run').order_by('pk')
    )
    audits = _payroll_separation_audits(alias, separations)
    for row in separations:
        fact = {
            'id': row.pk, 'type': 'payroll_separation', 'final_run_id': row.final_run_id,
            'account_id': row.account_id, 'receipt_state': 'REVIEW',
        }
        if row.pk in audits:
            fact.update(
                receipt_state='VERIFIED', audit_id=audits[row.pk], settled_fen=row.settled_fen,
                reference_sha256=fingerprint(row.reference),
            )
        else:
            blockers.append(_record_blocker(
                'PAYROLL_SEPARATION_RECEIPT_REVIEW', 'payroll_separation', row.pk,
            ))
        facts.append(fact)
    return facts, blockers


def _read_payroll(store):
    alias = store.database_alias
    confirmation = StoreClosurePayrollConfirmation.objects.using(alias).order_by(
        '-confirmed_at', '-id',
    ).first()
    if confirmation is None:
        facts, concrete_blockers = payroll_outstanding(store)
        blockers = [_store_blocker(store, 'PAYROLL_UNVERIFIABLE', 'payroll')]
        blockers.extend(concrete_blockers)
        return None, facts, blockers, 'UNVERIFIABLE'
    snapshot = confirmation.snapshot_before if isinstance(confirmation.snapshot_before, dict) else {}
    facts, concrete_blockers = payroll_outstanding(
        store, confirmed_fingerprints=snapshot.get('activity_fingerprints'),
    )
    facts.append({
        'id': str(confirmation.pk), 'type': 'closure_payroll_confirmation',
        'confirmed_at': confirmation.confirmed_at.isoformat(),
        'proof_sha256': confirmation.proof_sha256,
    })
    if concrete_blockers:
        return len(concrete_blockers), facts, concrete_blockers, 'VERIFIED'
    return 0, facts, [], 'CLEAR'


def _read_recovery_permits(store):
    rows = list(
        RefundDepositRecoveryPermit.objects.using(store.database_alias)
        .filter(closed_at__isnull=True)
        .order_by('pk')
        .values_list('pk', 'order_id')
    )
    facts = [
        {
            'id': pk, 'type': 'refund_deposit_recovery_permit',
            'order_id': order_id, 'status': 'OPEN',
        }
        for pk, order_id in rows
    ]
    blockers = [
        _record_blocker(
            'RECOVERY_PERMITS_OPEN', 'refund_deposit_recovery_permit', pk,
        )
        for pk, _order_id in rows
    ]
    return len(facts), facts, blockers, 'VERIFIED'


def _read_reports(store):
    rows = ProviderReport.objects.using(store.database_alias).filter(
        status__in=[ProviderReport.Status.DRAFT, ProviderReport.Status.PENDING],
    )
    return _status_rows(
        rows, resource='provider_report', blocker_code='REPORTS_PENDING',
        amounts=('amount', 'payout_amount'),
    )


def _read_reservations(store):
    rows = Reservation.objects.using(store.database_alias).filter(status__in=[
        Reservation.Status.PENDING, Reservation.Status.CONFIRMED,
    ])
    return _status_rows(
        rows, resource='reservation', blocker_code='RESERVATIONS_ACTIVE',
    )


def _paid_continuation_is_verified(claim, alias):
    """Read-only receipt validation; never trust reward_state='PAID' alone."""
    if not claim.has_staff_verification():
        return False
    participants = claim.participants if isinstance(claim.participants, list) else []
    if not participants:
        return False
    account_ids = []
    for item in participants:
        if not isinstance(item, dict):
            return False
        identity = (
            item.get('provider_account_id'), item.get('provider_id'),
            item.get('provider_business_cycle'),
        )
        if any(type(value) is not int or value <= 0 for value in identity):
            return False
        account_ids.append(identity[0])
    if len(set(account_ids)) != len(account_ids):
        return False
    rewards = list(
        claim.rewards.using(alias)
        .select_related('transaction__wallet')
        .order_by('pk')
    )
    if len(rewards) != len(participants):
        return False
    try:
        return all(reward.has_verified_payment() for reward in rewards)
    except (DatabaseError, InterfaceError):
        raise
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def _completed_tags_without_delivery_evidence(alias):
    claims = list(
        RewardClaim.objects.using(alias)
        .filter(status=RewardClaim.Status.COMPLETED, kind_snapshot=RewardItem.Kind.TAG)
        .order_by('pk')
        .only('id', 'account', 'operator', 'created_at', 'completed_at', 'expires_at', 'details')
    )
    tags = MemberTag.objects.using(alias).only(
        'event_key', 'account', 'title', 'expires_at', 'created_at', 'reviewed_at', 'reviewed_by', 'suspended_at',
    ).in_bulk([f'claim:{claim.pk}:tag' for claim in claims], field_name='event_key')
    unverified = []
    for claim in claims:
        tag = tags.get(f'claim:{claim.pk}:tag')
        title = claim.details.get('tag') if isinstance(claim.details, dict) else None
        if (tag is None or tag.account_id != claim.account_id or tag.expires_at != claim.expires_at
                or not claim.operator_id or not claim.completed_at or claim.completed_at < claim.created_at
                or not tag.reviewed_by_id or not tag.reviewed_at or tag.reviewed_at < claim.completed_at
                or tag.created_at < claim.completed_at or not tag.title.strip()):
            unverified.append(claim.pk)
        # A suspended tag can retain the title delivered before a member requests an edit.
        elif tag.suspended_at is None and (not isinstance(title, str) or title.strip() != tag.title):
            unverified.append(claim.pk)
    return unverified


def _lottery_points_receipt_is_verified(claim, ledgers):
    from engagement.services import LotteryReceiptReview, _lottery_points_after_draw

    draw = getattr(claim, 'lotterydraw', None)
    if (draw is None or draw.account_id != claim.account_id or draw.business_cycle < 1
            or draw.event_key != claim.event_key
            or not draw.event_key.startswith(f'draw:{claim.account_id}:{draw.business_cycle}:')):
        return False
    prize = getattr(draw, 'prize', None)
    if prize is None or prize.reward_id != claim.reward_id or prize.campaign_id != draw.campaign_id:
        return False

    batch = draw.batch
    if batch is None:
        # A legacy single draw has no batch or recorded rarity.
        if draw.batch_id is not None or draw.draw_index != 1 or draw.rarity:
            return False
    else:
        expected_key = batch.event_key if batch.count == 1 else f'{batch.event_key}:{draw.draw_index}'
        if ((batch.account_id, batch.business_cycle, batch.campaign_id, batch.campaign_version)
                != (draw.account_id, draw.business_cycle, draw.campaign_id, draw.campaign_version)
                or not 1 <= draw.draw_index <= batch.count or draw.event_key != expected_key
                or batch.total_point_cost != draw.point_cost * batch.count):
            return False
    try:
        points_after = _lottery_points_after_draw(draw, ledgers, previous=None)
    except LotteryReceiptReview:
        return False
    return batch is None or draw.draw_index != batch.count or points_after == batch.points_balance


def _completed_lottery_points_without_receipt(alias):
    claims = list(
        RewardClaim.objects.using(alias)
        .filter(status=RewardClaim.Status.COMPLETED, kind_snapshot=RewardItem.Kind.POINTS, source='LOTTERY')
        .select_related('lotterydraw__batch', 'lotterydraw__prize')
        .order_by('pk')
    )
    keys = [key for claim in claims for key in (claim.event_key, f'{claim.event_key}:award')]
    ledgers = PointLedger.objects.using(alias).in_bulk(keys, field_name='event_key')
    return [claim.pk for claim in claims if not _lottery_points_receipt_is_verified(claim, ledgers)]


def _read_reward_claims(store):
    from engagement.services import (
        original_lottery_credit, valid_balance_reward_funding_lot, valid_balance_reward_transaction,
    )
    from wallet.models import Transaction

    alias = store.database_alias
    count, facts, blockers, _state = _status_rows(
        RewardClaim.objects.using(alias).filter(status__in=[
            RewardClaim.Status.PENDING, RewardClaim.Status.FULFILLING,
        ]),
        resource='reward_claim', blocker_code='REWARD_CLAIMS_OUTSTANDING',
        amounts=('points_spent', 'balance_amount'), kind_field='kind_snapshot',
    )
    unverified_claims = [(pk, RewardItem.Kind.TAG) for pk in _completed_tags_without_delivery_evidence(alias)]
    unverified_claims.extend((pk, RewardItem.Kind.POINTS) for pk in _completed_lottery_points_without_receipt(alias))
    reversals = Transaction.objects.using(alias).filter(
        reversal_of_id=OuterRef('balance_transaction_id'), status=Transaction.Status.SUCCESS,
    )
    balance_claims = list(
        RewardClaim.objects.using(alias)
        .filter(status=RewardClaim.Status.COMPLETED, kind_snapshot=RewardItem.Kind.BALANCE)
        .select_related('balance_transaction__wallet')
        .annotate(credit_reversed=Exists(reversals))
        .order_by('pk')
    )
    lots = PointFundingLot.objects.using(alias).in_bulk(
        [f'reward-claim:{claim.pk}' for claim in balance_claims], field_name='source_key',
    )
    for claim in balance_claims:
        credit = original_lottery_credit(claim)
        lot = lots.get(f'reward-claim:{claim.pk}')
        if (credit is None or claim.credit_reversed or not valid_balance_reward_transaction(claim, credit)
                or not valid_balance_reward_funding_lot(claim, credit, lot)
                or (claim.balance_transaction_id is None and credit.reversals.using(alias)
                    .filter(status=Transaction.Status.SUCCESS).exists())):
            unverified_claims.append((claim.pk, RewardItem.Kind.BALANCE))
            continue
        facts.append({
            'id': claim.pk, 'type': 'reward_claim', 'status': claim.status,
            'kind': claim.kind_snapshot, 'receipt_state': 'VERIFIED',
            'transaction_id': credit.pk, 'account_id': claim.account_id, 'wallet_id': credit.wallet_id,
            'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
            'balance_before': credit.balance_before, 'balance_after': credit.balance_after,
            'created_at': credit.created_at.isoformat(),
            'receipt_binding': 'LINKED' if claim.balance_transaction_id else 'LEGACY_LOTTERY',
            'funding_lot_id': lot.pk, 'funding_lot_remaining': lot.remaining,
            'funding_lot_coin_units_per_coin': lot.coin_units_per_coin,
            'funding_lot_created_at': lot.created_at.isoformat(),
        })
    for claim_id, kind in unverified_claims:
        facts.append({
            'id': claim_id, 'type': 'reward_claim', 'status': RewardClaim.Status.COMPLETED,
            'kind': kind, 'receipt_state': 'REVIEW',
        })
        blockers.append(_record_blocker('REWARD_CLAIMS_OUTSTANDING', 'reward_claim', claim_id))
    claims = list(
        OrderContinuation.objects.using(alias)
        .filter(
            Q(status='PENDING')
            | (Q(status='VERIFIED') & ~Q(reward_state='INELIGIBLE'))
        )
        .order_by('pk')
        .only(
            'id', 'status', 'reward_state', 'continuation_order',
            'verified_by', 'verified_at', 'participants',
        )
    )
    for claim in claims:
        receipt_state = 'NOT_APPLICABLE'
        if claim.status == 'VERIFIED' and claim.reward_state == 'PAID':
            if _paid_continuation_is_verified(claim, alias):
                continue
            receipt_state = 'REVIEW'
        facts.append({
            'id': claim.pk, 'type': 'order_continuation',
            'status': claim.status, 'reward_state': claim.reward_state,
            'receipt_state': receipt_state,
        })
        blockers.append(_record_blocker(
            'REWARD_CLAIMS_OUTSTANDING', 'order_continuation', claim.pk,
        ))
        count += 1
    if unverified_claims:
        return None, facts, blockers, 'UNVERIFIABLE'
    return count, facts, blockers, 'VERIFIED'


def _paid_withdrawal_proof(store, withdrawal):
    """Return the matched store payout and control audit references."""
    from wallet.withdraw_notifications import _verify_message_fact
    from wallet.withdraw_release import matches_paid_fee

    from .models import PlatformWithdrawalAuditReceipt
    from .platform_withdrawal_audit import read_event, receipt_matches

    event = withdrawal.platform_events.using(store.database_alias).filter(action='paid').first()
    if event is None:
        return None
    try:
        if not _verify_message_fact(withdrawal, 'paid', event) or not matches_paid_fee(withdrawal, event.detail):
            return None
        facts = read_event(store, withdrawal.pk, event.pk)
    except (TypeError, ValueError, OverflowError):
        return None

    receipt = PlatformWithdrawalAuditReceipt.objects.select_related('audit').filter(
        store_id=store.pk, tenant_event_id=event.pk,
    ).first()
    if receipt is None or not receipt_matches(receipt, store, facts):
        return None
    return {'event_id': event.pk, 'audit_id': receipt.audit_id}


def _read_withdrawals(store):
    rows = WithdrawRequest.objects.using(store.database_alias).filter(status__in=[
        WithdrawRequest.Status.PENDING,
        WithdrawRequest.Status.APPROVED,
        WithdrawRequest.Status.STORE_APPROVED,
        WithdrawRequest.Status.PLATFORM_APPROVED,
        WithdrawRequest.Status.PAYMENT_UNKNOWN,
    ])
    count, facts, blockers, state = _status_rows(
        rows, resource='withdrawal', blocker_code='WITHDRAWALS_IN_FLIGHT',
        amounts=('amount', 'tax_amount', 'actual_amount'),
    )
    paid = WithdrawRequest.objects.using(store.database_alias).filter(
        workflow_version=2, status=WithdrawRequest.Status.PAID,
    ).order_by('pk')
    for withdrawal in paid.iterator():
        fact = {'id': withdrawal.pk, 'type': 'withdrawal', 'status': withdrawal.status}
        proof = _paid_withdrawal_proof(store, withdrawal)
        if proof is not None:
            facts.append({**fact, 'receipt_state': 'VERIFIED', **proof})
            continue
        facts.append({**fact, 'receipt_state': 'REVIEW'})
        blockers.append(_record_blocker('WITHDRAWAL_RECEIPT_REVIEW', 'withdrawal', withdrawal.pk))
        count, state = None, 'UNVERIFIABLE'
    return count, facts, blockers, state


_READERS = {
    'AFTERSALES': _read_aftersales,
    'DEPOSIT_DEFICITS': _read_deposit_deficits,
    'GIFT_APPROVALS': _read_gift_approvals,
    'INCOME_HOLDS': _read_income_holds,
    'ORDERS': _read_orders,
    'OTHER_RIGHTS': _read_other_rights,
    'PAYROLL': _read_payroll,
    'RECOVERY_PERMITS': _read_recovery_permits,
    'REPORTS': _read_reports,
    'RESERVATIONS': _read_reservations,
    'REWARD_CLAIMS': _read_reward_claims,
    'WITHDRAWALS': _read_withdrawals,
}


def _assert_store_context(store):
    selected = current_store()
    if store is None or selected is None or current_database() != store.database_alias:
        raise ValueError('门店上下文与闭店义务扫描目标不一致')
    if any(
        getattr(selected, field, None) != getattr(store, field, None)
        for field in ('pk', 'slug', 'database_alias')
    ):
        raise ValueError('门店上下文与闭店义务扫描目标不一致')


def closure_obligation_readiness(store):
    """Return a complete store-wide inventory without writing any business row.

    ``count=None`` always means that the category cannot be proven, whether the
    cause is a failed read or a model that lacks a final fulfillment/payment
    state.  Known positive blockers from other categories remain visible.
    """
    _assert_store_context(store)
    metrics, blockers = [], []
    facts = {
        'version': _FACT_VERSION,
        'store': {'id': store.pk, 'slug': store.slug},
        'categories': {},
    }
    for code in CATEGORY_CODES:
        try:
            count, records, category_blockers, state = _READERS[code](store)
        except (DatabaseError, InterfaceError):
            count, records, state = None, [], 'READ_FAILED'
            category_blockers = [_store_blocker(
                store, f'{code}_READ_FAILED', code.lower(),
            )]
        metrics.append({'code': code, 'count': count})
        blockers.extend(category_blockers)
        facts['categories'][code] = {'state': state, 'records': records}

    blockers.sort(key=lambda row: (row['code'], row['resource'], row['reference']))
    complete = all(row['count'] is not None for row in metrics)
    if not complete:
        status = 'UNKNOWN'
    elif any(row['count'] > 0 for row in metrics):
        status = 'BLOCKED'
    else:
        status = 'CLEAR'
    return {
        'complete': complete,
        'status': status,
        'metrics': metrics,
        'blockers': blockers,
        'facts_sha256': digest(facts, ascii_safe=False),
    }


__all__ = ['closure_obligation_readiness']
