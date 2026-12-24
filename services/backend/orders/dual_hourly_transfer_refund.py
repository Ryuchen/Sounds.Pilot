"""Original principal return for a signed, audited transferred seat."""
from dataclasses import asdict
from hashlib import sha256

from django.conf import settings
from django.db import DatabaseError
from django.db.models import Q
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied

from club_accounts.models import ClubAccount, LegacyAccountMap
from engagement.default_funding_refunds import refund_default_sources
from wallet.models import IdempotencyKey, Transaction
from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit
from wallet.services import WalletAddressingError, claim_idempotency_key, get_wallet
from wallet.settlement_clocks import clock_scope, require_clock, sample

from .dual_hourly_transfer_confirmation import CONFIRM_SCOPE, verified_signatures
from .dual_hourly_transfer_plan import (
    Confirmation, _incoming_completion, _original_source, _plan, _require_within_aftersale, _seat_segments,
)
from .early_completion_models import TransferredHourlyAgreement, TransferredHourlyConfirmation
from .early_completion_rounds import EarlyCompletionConflict, _participant_cycle
from .models import OrderRefund
from .precise_discount import coupon_outcome
from .precise_settlement import _valid_credit
from .settlement import SettlementError


PROOF = 'transferred_hourly_completion_v1'
REFUND_SCOPE = 'order.dual-hours.transfer-refund'


def is_transferred_refund(refund):
    return isinstance(refund.benefit_effects, dict) and PROOF in refund.benefit_effects


def transferred_refund(order):
    return order.refund_records.filter(benefit_effects__has_key=PROOF).first()


def waits_for_refund(order):
    if TransferredHourlyConfirmation.objects.filter(agreement__order=order).count() == 3:
        return True
    # The final original response also holds the funds if a linked signature is missing.
    accounts = order.providers.values('provider_account_id')
    return IdempotencyKey.objects.filter(
        Q(account_id=order.customer_account_id) | Q(account_id__in=accounts),
        scope=CONFIRM_SCOPE, response__order_id=order.pk, response__state='CONFIRMED',
    ).exists()


def _fingerprint(order, agreement, incoming):
    return sha256(f'{order.pk}:{agreement.pk}:{agreement.seat_number}:{incoming.pk}:'
                  f'{incoming.provider_business_cycle}'.encode()).hexdigest()


def _priced_evidence(order, agreement, payment, source, coupon, clock, *, refund=None):
    from .segment_settlement import _report_versions

    purchased, affected, _ = _seat_segments(order, agreement.seat_number)
    outgoing, incoming = affected
    if (purchased != agreement.purchased_seconds or outgoing.original_transfer_out.pk != agreement.transfer_id
            or (payment.pk, source.pk) != (agreement.payment_id, agreement.source_id)
            or order.dual_hourly_agreements.exists()):
        raise SettlementError('该席原付款或转单范围待核对')
    cutoff = refund.created_at if refund else clock.at
    rows = verified_signatures(order, agreement, affected, cutoff)
    signatures = {row.segment_id: Confirmation(row.actor_id, row.business_cycle, row.actual_seconds,
                                               row.confirmed_at) for row in rows}
    fact = _incoming_completion(order, outgoing, incoming, cutoff, required=True)
    plan = _plan(order, agreement.seat_number, signatures.pop(None), signatures, agreement.threshold_seconds,
                 payment, source, coupon, incoming_end=fact.completed_at, refund=refund)
    reports = []
    for person in plan.settlement.persons:
        if person.account_id in (outgoing.provider_account_id, incoming.provider_account_id):
            if person.freeze_until is None:
                raise SettlementError('该席各段须通过原报单审核')
            reports.extend(_report_versions(person, clock=clock))
    if {report['segment_id'] for report in reports} != {segment.pk for segment in affected} or any(
        parse_datetime(report['reviewed_at']) > cutoff
        or (report['segment_id'] == incoming.pk and parse_datetime(report['submitted_at']) < fact.completed_at)
        for report in reports
    ):
        raise SettlementError('该席各段原报单审核时间待核对')
    proof = {
        'agreement_id': agreement.pk, 'payment_id': payment.pk, 'source_id': source.pk,
        'confirmation_ids': [row.pk for row in rows], 'completion_fact_id': fact.pk,
        'reports': reports, 'actual_seconds': plan.actual_seconds, 'billable_seconds': plan.billable_seconds,
        'deductions': sorted([segment_id, amount] for segment_id, amount in plan.provider_deductions.items()),
        'segments': [asdict(line) for line in plan.settlement.segments],
        'store_income': plan.settlement.store_income, 'rounding_to_store': plan.rounding_to_store,
    }
    effects = {PROOF: proof}
    if coupon:
        proof['shared_coupon'] = {'threshold': coupon['threshold'], 'seats': coupon['seats']}
        effects['order_coupon_results'] = coupon_outcome(coupon['coupon'], full=False)
    return plan, effects


def verify_transferred_refund(order, refund):
    if (not is_transferred_refund(refund) or refund.order_id != order.pk
            or bool(order.completed_at) != (order.status == order.Status.COMPLETED)):
        raise SettlementError('原同席退款凭证待核对')
    agreement = TransferredHourlyAgreement.objects.filter(order=order).select_related('transfer__next_segment').first()
    if not agreement:
        raise SettlementError('原同席提前完成协议待核对')
    incoming = agreement.transfer.next_segment
    credit = refund.customer_transaction
    fingerprint = _fingerprint(order, agreement, incoming)
    receipt = IdempotencyKey.objects.filter(account_id=incoming.provider_account_id,
                                          request_id=refund.client_request_id).first()
    if (not receipt or receipt.scope != REFUND_SCOPE or receipt.request_fingerprint != fingerprint
            or receipt.response != {'refund_id': refund.pk} or refund.request_fingerprint != fingerprint
            or refund.operator_account_id != incoming.provider_account_id
            or not refund.operator_id or not order.providers.filter(provider_account_id=incoming.provider_account_id,
                provider_id=refund.operator_id, provider_business_cycle=incoming.provider_business_cycle,
                released_at__isnull=True).exists()
            or refund.recovered_amount or refund.negotiated_allocation or refund.recovery_lines.exists()
            or not _valid_credit(credit, order_id=order.pk, amount=refund.amount,
                                 kind=Transaction.TxType.REFUND, units=LEGACY_COIN_UNITS)
            or (credit.operator_account_id, credit.operator_id) != (refund.operator_account_id, refund.operator_id)
            or credit.created_at != refund.created_at or order.refunded_at != refund.created_at):
        raise SettlementError('原同席退款回执或余额流水待核对')
    payment, source, coupon = _original_source(order, agreement.seat_number, refund=refund)
    clock = require_clock()
    if (credit.wallet_id != payment.wallet_id or not payment.created_at <= credit.created_at <= clock.at
            or payment.pk >= credit.pk or (order.settled_at and credit.created_at > order.settled_at)):
        raise SettlementError('该席返款与原付款钱包或时点不符')
    with clock_scope(clock):
        plan, effects = _priced_evidence(order, agreement, payment, source, coupon, clock, refund=refund)
    if plan.refund_amount != refund.amount or refund.benefit_effects != effects:
        raise SettlementError('原同席退款分段金额待核对')
    return plan


def _target_assignment(order, agreement, seat_number, actor):
    incoming = agreement.transfer.next_segment
    assignment = order.providers.filter(provider_account=actor,
        provider_business_cycle=incoming.provider_business_cycle, released_at__isnull=True).first()
    if (actor.account_type != 'PROVIDER' or agreement.seat_number != seat_number
            or incoming.provider_account_id != actor.pk or not assignment):
        raise PermissionDenied('仅本店目标席接替陪玩可办理提前完成退款')
    _participant_cycle(order, incoming, actor)
    return assignment


def _prepare_refund(order, agreement, assignment, *, lock):
    from .early_completion_hours import _dual_hourly_fee_amounts

    if not settings.EARLY_COMPLETION_HOURS_ENABLED or not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        raise SettlementError('双陪小时单按席提前完成或平台服务费尚未开放')
    if lock:
        from .financial_lock import lock_order_money

        lock_order_money()
    wallet = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id,
                        for_update=lock, create=False, bind_missing=False)
    outgoing = agreement.transfer.previous_segment
    incoming = agreement.transfer.next_segment
    expected = {(order.customer_account_id, order.business_cycle, 'BOSS'),
                (outgoing.provider_account_id, outgoing.provider_business_cycle, 'PROVIDER'),
                (incoming.provider_account_id, incoming.provider_business_cycle, 'PROVIDER')}
    accounts = ClubAccount.objects.filter(pk__in=[pk for pk, _, _ in expected],
        is_active=True, can_login=True, license_membership_active=True).order_by('pk')
    if lock:
        accounts = accounts.select_for_update()
    if (set(accounts.values_list('pk', 'business_cycle', 'account_type')) != expected
            or not wallet or not wallet.is_active or wallet.coin_units_per_coin != LEGACY_COIN_UNITS
            or not LegacyAccountMap.objects.filter(account_id=incoming.provider_account_id,
                                                   legacy_user_id=assignment.provider_id).exists()):
        raise SettlementError('原钱包或退款签认账号待核对')
    payment, source, coupon = _original_source(order, agreement.seat_number, lock=lock)
    clock = sample(fresh=lock)
    _require_within_aftersale(order, clock.at)
    with clock_scope(clock):
        plan, effects = _priced_evidence(order, agreement, payment, source, coupon, clock)

    _dual_hourly_fee_amounts(order, plan.refund_amount, LEGACY_COIN_UNITS)
    if (wallet.pk != payment.wallet_id or wallet.balance != payment.wallet.balance
            or wallet.balance + plan.refund_amount > coin_amount_limit(LEGACY_COIN_UNITS)):
        raise SettlementError('原付款钱包或退款余额范围待核对')
    return plan, effects, clock


def _write_gates_known_open(order):
    from console.payroll_models import PayrollEventBarrier
    from stores.context import current_store
    from stores.db import transaction
    from wallet.models import WalletBookWriteGate

    book = settings.WALLET_BOOK_WRITE_GATE_ENABLED
    payroll = settings.PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED
    if not (book or payroll):
        return True
    store = current_store()
    connection = transaction.get_connection()
    if (not store or order._state.db != store.database_alias
            or connection.alias != store.database_alias or connection.vendor != 'mysql'
            or (settings.ISOLATED_CONTROL_PLANE and connection.alias == 'default')):
        return False
    if book and (not settings.ISOLATED_CONTROL_PLANE
                 or not WalletBookWriteGate.objects.filter(pk=1, paused=False).exists()):
        return False
    return not payroll or PayrollEventBarrier.objects.filter(pk=1).exists()


def ready_amount(order, agreement):
    """Project the current seat's refund with plain reads. POST repeats it under money locks."""
    from stores.db import transaction

    try:
        with transaction.atomic():
            if not _write_gates_known_open(order):
                return None
            incoming = agreement.transfer.next_segment
            assignment = _target_assignment(order, agreement, agreement.seat_number, incoming.provider_account)
            plan, _, _ = _prepare_refund(order, agreement, assignment, lock=False)
            return plan.refund_amount
    except (DatabaseError, PermissionDenied, SettlementError, WalletAddressingError):
        return None


def apply_locked(order, agreement, seat_number, actor, key, *, pause):
    from common.logging_utils import new_trace_id
    from site_messages.order_refund_notice import record
    from stores.context import current_currency_name
    from stores.db import transaction
    from wallet.notifier import notify_wallet_update
    from .notifier import notify_order_update
    from .services import _credit_wallet

    assignment = _target_assignment(order, agreement, seat_number, actor)
    fingerprint = _fingerprint(order, agreement, agreement.transfer.next_segment)
    receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
    if receipt:
        if receipt.scope != REFUND_SCOPE or receipt.request_fingerprint != fingerprint:
            raise EarlyCompletionConflict('请求编号已用于其他操作或席位')
        refund = transferred_refund(order)
        if not refund or refund.client_request_id != key:
            raise SettlementError('原同席退款回执待核对')
        verify_transferred_refund(order, refund)
        return refund
    if transferred_refund(order):
        raise EarlyCompletionConflict('已办理单席提前完成，请按原请求编号查看')
    if pause is not None:
        raise pause
    plan, effects, clock = _prepare_refund(order, agreement, assignment, lock=True)
    if not claim_idempotency_key(account=actor, request_id=key, scope=REFUND_SCOPE):
        raise EarlyCompletionConflict('请求编号已用于其他操作或席位')
    reason = '双陪小时预约同席转单提前完成退差额'
    refund = OrderRefund.objects.create(order=order, amount=plan.refund_amount, reason=reason,
        operator_id=assignment.provider_id, operator_account=actor, created_at=clock.at,
        client_request_id=key, request_fingerprint=fingerprint, benefit_effects=effects)
    refund_default_sources(order, refund.amount)
    credit = _credit_wallet(order=order, amount=refund.amount, tx_type=Transaction.TxType.REFUND,
        remark=f'{reason}：{order.order_no}', event=REFUND_SCOPE, trace_id=new_trace_id(),
        user_id=order.customer_id, account_id=order.customer_account_id,
        posting_clock=clock, operator=refund.operator, operator_account=actor)
    refund.customer_transaction = credit
    refund.save(update_fields=['customer_transaction'])
    order.payment_status = order.PaymentStatus.PARTIALLY_REFUNDED
    order.refunded_at = clock.at
    order.save(update_fields=['payment_status', 'refunded_at'])
    if IdempotencyKey.objects.filter(account=actor, request_id=key, scope=REFUND_SCOPE).update(
        request_fingerprint=fingerprint, response={'refund_id': refund.pk},
    ) != 1:
        raise SettlementError('原同席退款回执待核对')
    with clock_scope(clock):
        verify_transferred_refund(order, refund)
    transaction.on_commit(lambda: notify_order_update(order), robust=True)
    transaction.on_commit(lambda: notify_wallet_update(credit.wallet), robust=True)
    refund_coins = refund.amount // LEGACY_COIN_UNITS
    record((refund, refund.amount, credit.pk), account_id=order.customer_account_id,
           legacy_user_id=order.customer_id, cycle=order.business_cycle, can_open_order=True,
           title='订单部分退款', preview=f'订单「{order.order_no}」已退还 {refund_coins} {current_currency_name()}至余额。')
    return refund
