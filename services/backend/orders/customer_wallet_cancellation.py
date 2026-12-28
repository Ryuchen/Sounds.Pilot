"""Recover a paid unpooled cancellation from the original store ledger."""
from django.db import DatabaseError
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from club_accounts.models import ClubAccount
from engagement.default_funding_refunds import verify_full_restoration
from stores.db import transaction
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookGateUnavailable
from wallet.models import IdempotencyKey, Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.receipts import fingerprint_for
from wallet.services import DERIVED_KEY_PREFIX, normalize_request_id
from .models import Order, OrderGrabPoolOpeningIntent


SCOPE = 'order.customer_cancel'
REFUND_REASON = '客户取消订单'
ORIGINAL_SOURCES = 'customer_cancellation_sources'


class CancellationReceiptConflict(APIException):
    status_code = 409
    default_code = 'REQUEST_ID_CONFLICT'
    default_detail = '请求编号已用于其他操作，请核对原取消申请'


class CancellationReceiptUnavailable(APIException):
    status_code = 409
    default_code = 'FUND_RESULT_UNAVAILABLE'
    default_detail = '原取消退款凭证待核对，请查看订单或联系门店'


def request_key(request):
    raw = request.data.get('client_request_id')
    if raw in (None, ''):
        return ''
    key = normalize_request_id(raw)
    if not key or key.startswith(DERIVED_KEY_PREFIX):
        raise ValidationError('取消订单请求编号无效')
    return key


def current_owner(actor, order):
    return (actor._state.db == transaction.get_connection().alias
            and actor.pk == order.customer_account_id and actor.business_cycle == order.business_cycle
            and ClubAccount.objects.filter(pk=actor.pk, business_cycle=actor.business_cycle,
                account_type=ClubAccount.AccountType.BOSS, license_membership_active=True,
                is_active=True, can_login=True).exists())


def supports_receipt(order, *, for_new=True):
    from .grab_round_facts import pool_exists
    from .staff_grab_funding import marked

    if marked(order):
        return (not pool_exists(order.pk) and OrderGrabPoolOpeningIntent.objects.filter(
            order=order, state__in=['PENDING', 'OBSERVED']).exists())

    snapshot = getattr(order, 'default_points_snapshot', None)
    return (bool(order.amount and order.customer_account_id and snapshot)
            and order.funding_terms is None and not order.is_gift_snapshot
            and not hasattr(order, 'points_redemption')
            and not hasattr(order, 'platform_subsidy') and not pool_exists(order.pk)
            and (not for_new or not OrderGrabPoolOpeningIntent.objects.filter(order=order).exists())
            and snapshot.sources.exists() and not snapshot.sources.exclude(kind='PREPAID').exists())


def original_source_rows(order):
    from .staff_grab_funding import marked

    if marked(order):
        return order.funding_terms.get('sources') if isinstance(order.funding_terms, dict) else None
    snapshot = getattr(order, 'default_points_snapshot', None)
    if snapshot is None:
        return None
    return [list(row) for row in snapshot.sources.order_by('pk').values_list(
        'pk', 'allocation_id', 'allocation__lot_id', 'kind', 'amount')]


def record_sources(order, refund):
    refund.benefit_effects = {**refund.benefit_effects, ORIGINAL_SOURCES: original_source_rows(order)}
    refund.save(update_fields=['benefit_effects'])


def original_sources_match(order, refund):
    sources = original_source_rows(order)
    return bool(sources and isinstance(refund.benefit_effects, dict)
                and refund.benefit_effects.get(ORIGINAL_SOURCES) == sources)


def verify_paid_cancellation(order, actor, key, reason):
    from .refunds import request_fingerprint
    from .staff_grab_funding import marked, verify_posted_refund

    refunds = list(order.refund_records.select_related('customer_transaction__wallet').all()[:2])
    if (len(refunds) != 1 or order.status != Order.Status.CANCELLED or order.payment_status != Order.PaymentStatus.REFUNDED
            or not order.cancelled_at or not order.refunded_at or order.in_service_at or order.settled_at
            or order.cancel_reason != (reason or '客户取消') or not supports_receipt(order, for_new=False)):
        raise CancellationReceiptUnavailable()
    refund = refunds[0]
    credit = refund.customer_transaction
    actions = list(order.status_logs.filter(action='CANCEL', from_status=Order.Status.PENDING,
        to_status=Order.Status.CANCELLED, operator_account_id=actor.pk, reason=reason).values_list('created_at', flat=True)[:2])
    if (refund.client_request_id != key or refund.reason != REFUND_REASON or refund.operator_account_id != actor.pk
            or refund.request_fingerprint != request_fingerprint(order.amount, REFUND_REASON, None)
            or refund.amount != order.amount or refund.recovered_amount or refund.negotiated_allocation
            or not original_sources_match(order, refund)
            or refund.recovery_lines.exists() or not credit or credit.order_id != order.pk
            or credit.tx_type != Transaction.TxType.REFUND or credit.status != Transaction.Status.SUCCESS
            or (credit.wallet.account_id, credit.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or (credit.operator_id, credit.operator_account_id) != (refund.operator_id, actor.pk)
            or credit.amount != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, credit.coin_units_per_coin)
            or credit.balance_after != credit.balance_before + credit.amount
            or credit.reversal_of_id or credit.reversals.exists()
            or not order.cancelled_at <= refund.created_at <= credit.created_at <= order.refunded_at
            or len(actions) != 1 or actions[0] < order.refunded_at):
        raise CancellationReceiptUnavailable()
    if marked(order):
        verify_posted_refund(order, refund)
    else:
        verify_full_restoration(order, refund, principal_only=True)
    return refund


def wallet_credit(receipt):
    tx = receipt.customer_transaction
    return {'amount': tx.amount, 'coin_units_per_coin': tx.coin_units_per_coin, 'transaction_id': tx.pk}


def recover_cancellation(request, order_id, key, reason):
    if not key:
        return None
    actor = request.account
    try:
        with read_wallet_book():
            receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
            if receipt is None:
                return None
            if receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint_for(request.path, request.data):
                raise CancellationReceiptConflict()
            order = Order.objects.filter(pk=order_id, customer_account=actor).first()
            if order is None or not current_owner(actor, order):
                raise PermissionDenied('无权核对原取消和退款')
            refund = verify_paid_cancellation(order, actor, key, reason)
            body = receipt.response
            data = body.get('data') if isinstance(body, dict) and body.get('code') == 0 else None
            summary = data.get('refund_summary') if isinstance(data, dict) else None
            units = data.get('coin_units_per_coin', LEGACY_COIN_UNITS) if isinstance(data, dict) else None
            if (not isinstance(summary, dict) or summary.get('id') != refund.pk
                    or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS) or data.get('id') != order_id
                    or data.get('status') != Order.Status.CANCELLED or data.get('payment_status') != Order.PaymentStatus.REFUNDED
                    or data.get('client_request_id') != key or data.get('wallet_credit') != wallet_credit(refund)
                    or data.get('amount') != convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
                    or summary.get('amount') != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units)):
                raise CancellationReceiptUnavailable()
    except (ValidationError, ValueError) as exc:
        raise CancellationReceiptUnavailable() from exc
    except DatabaseError as exc:
        raise WalletBookGateUnavailable() from exc
    if not current_owner(actor, order):
        raise PermissionDenied('无权核对原取消和退款')
    return Response(body)
