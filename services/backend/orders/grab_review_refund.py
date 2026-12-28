"""Reconcile a staff refund with the original buyer application and paid round."""
from django.db import DatabaseError
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.response import Response

from console.models import AdminAuditLog
from console.permissions import get_account_permissions
from engagement.default_funding_refunds import verify_staff_prestart_refund
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookGateUnavailable
from wallet.models import Transaction
from .customer_wallet_cancellation import original_source_rows
from .grab_round_facts import current_round, latest_round_state
from .models import Order, OrderGrabReviewCancellation
from .refunds import current_refund_staff


MARKER = 'grab_review_refund_receipt'


class GrabReviewReceiptReview(APIException):
    status_code = 409
    default_code = 'REFUND_RECEIPT_REVIEW'
    default_detail = '抢单取消申请或原退款资金凭证待核对'


class GrabReviewReceiptConflict(APIException):
    status_code = 409
    default_code = 'REFUND_REQUEST_CONFLICT'
    default_detail = '请求编号已用于其他抢单核对操作'


def current_review_staff(actor):
    current = current_refund_staff(actor)
    if 'order:dispatch' not in get_account_permissions(current):
        raise PermissionDenied('抢单核对权限已变化，请重新登录核对')
    return current


def supports_receipt(order, state, application):
    snapshot = getattr(order, 'default_points_snapshot', None)
    opening = getattr(order, 'grab_opening_intent', None)
    return bool(state and order.required_provider_count == 1 and application and application.request_key
        and opening and opening.state == 'OBSERVED' and state.round.opened_at <= application.created_at
        and order.amount > 0 and order.funding_terms is None and snapshot and not order.is_gift_snapshot
        and not order.source_order_id and not order.requires_boss_selection and not order.provider_account_id
        and not order.provider_id and not order.providers.exists() and not hasattr(order, 'reservation')
        and not hasattr(order, 'points_redemption')
        and not hasattr(order, 'platform_subsidy') and snapshot.sources.exists()
        and not snapshot.sources.exclude(kind='PREPAID').exists())


def _refund_evidence(order, refund, state, application, audit, *, operator_cycle):
    credit = verify_staff_prestart_refund(refund, order, include_legacy=True)
    opening = getattr(order, 'grab_opening_intent', None)
    current_round(state.round.pool, state.round_id)
    payment_id = order.transactions.filter(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS,
        reversal_of__isnull=True).values_list('pk', flat=True).first()
    if (state.status != 'CANCELLED' or state.winner_id or state.reason != refund.reason
            or not opening or opening.state != 'OBSERVED' or opening.paid_amount != order.amount
            or type(operator_cycle) is not int or operator_cycle <= 0
            or application.order_id != order.pk or application.customer_id != order.customer_account_id
            or application.status != 'CANCELLED' or not application.completed_at
            or not state.round.opened_at <= application.created_at <= refund.created_at
            or not order.refunded_at <= application.completed_at <= audit.created_at
            or audit.operator_account_id != refund.operator_account_id or audit.operator_id != refund.operator_id
            or order.cancel_reason != refund.reason or audit.request_body.get('reason') != refund.reason
            or opening.payment_id != payment_id):
        raise GrabReviewReceiptReview()
    return {
        'version': 1, 'audit_id': audit.pk, 'application_id': application.pk,
        'staff_request_id': audit.request_body['client_request_id'], 'staff_path': audit.path,
        'application_request_id': application.request_key, 'application_reason': application.reason,
        'application_created_at': application.created_at.isoformat(),
        'application_completed_at': application.completed_at.isoformat(), 'order_cycle': order.business_cycle,
        'round_id': state.round_id, 'payment_id': opening.payment_id, 'refund_id': refund.pk,
        'credit_id': credit.pk, 'credit_units': credit.coin_units_per_coin, 'operator_cycle': operator_cycle,
        'sources': original_source_rows(order),
    }


def record_verified_refund(order, refund, state, application, audit, actor):
    try:
        evidence = _refund_evidence(order, refund, state, application, audit, operator_cycle=actor.business_cycle)
    except (ValidationError, ValueError) as exc:
        raise GrabReviewReceiptReview() from exc
    refund.benefit_effects = {**refund.benefit_effects, MARKER: evidence}
    refund.save(update_fields=['benefit_effects'])
    state.ranking_snapshot = {**state.ranking_snapshot, MARKER: refund.pk}
    state.save(update_fields=['ranking_snapshot'])


def verify_recorded_refund(order, audit, *, operator_cycle=None):
    """Verify money and review facts without requiring present-day staff permissions."""
    from .staff_grab_funding import REFUND_KEY, marked, verify_posted_refund

    try:
        refunds = list(order.refund_records.select_related('customer_transaction__wallet')[:2])
        if marked(order) or any(isinstance(refund.benefit_effects, dict) and REFUND_KEY in refund.benefit_effects
                                for refund in refunds):
            if len(refunds) != 1:
                raise GrabReviewReceiptReview()
            refund = refunds[0]
            proof = refund.benefit_effects.get(REFUND_KEY) if isinstance(refund.benefit_effects, dict) else None
            if (not isinstance(proof, dict) or proof.get('review') is not True
                    or not isinstance(audit.request_body, dict) or audit.request_body.get('action') != 'CANCEL'
                    or refund.client_request_id != audit.request_body.get('client_request_id')
                    or (operator_cycle is not None and operator_cycle != proof.get('operator_cycle'))):
                raise GrabReviewReceiptReview()
            verify_posted_refund(order, refund)
            return refund
        state = latest_round_state(order.pk, seats=1) if order.required_provider_count == 1 else None
        pointer = state.ranking_snapshot.get(MARKER) if state and isinstance(state.ranking_snapshot, dict) else None
        markers = [refund for refund in refunds if isinstance(refund.benefit_effects, dict) and MARKER in refund.benefit_effects]
        if not markers and pointer is None:
            return None
        if len(refunds) != 1 or len(markers) != 1 or pointer != markers[0].pk:
            raise GrabReviewReceiptReview()
        refund = markers[0]
        marker = refund.benefit_effects[MARKER]
        application = OrderGrabReviewCancellation.objects.filter(order=order).first()
        if (not isinstance(marker, dict) or not supports_receipt(order, state, application) or audit.status_code != 200
                or audit.method != 'POST' or audit.resource != 'grab-review' or audit.object_id != str(order.pk)
                or not isinstance(audit.request_body, dict) or set(audit.request_body) != {'action', 'reason', 'client_request_id'}
                or audit.request_body['action'] != 'CANCEL'):
            raise GrabReviewReceiptReview()
        cycle = marker.get('operator_cycle') if operator_cycle is None else operator_cycle
        expected = _refund_evidence(order, refund, state, application, audit, operator_cycle=cycle)
        if marker != expected:
            raise GrabReviewReceiptReview()
    except (ValidationError, ValueError) as exc:
        raise GrabReviewReceiptReview() from exc
    return refund


def verify_original(order, audit, request, actor):
    if (audit.operator_account_id != actor.pk or audit.operator_id != getattr(request.legacy_user, 'pk', None)
            or audit.request_body != dict(request.data)):
        raise GrabReviewReceiptConflict()
    refund = verify_recorded_refund(order, audit, operator_cycle=actor.business_cycle)
    if refund is None:
        return None
    if audit.path != request.path:
        raise GrabReviewReceiptConflict()
    return {'order_id': order.pk, 'action': 'CANCEL'}


def recover_original(request, order_id):
    actor = current_review_staff(request.account)
    try:
        with read_wallet_book():
            audits = list(AdminAuditLog.objects.filter(resource='grab-review', object_id=str(order_id),
                request_body__client_request_id=request.data['client_request_id'])[:2])
            if not audits:
                return None
            if len(audits) != 1:
                raise GrabReviewReceiptReview()
            order = Order.objects.filter(pk=order_id).first()
            if order is None:
                raise GrabReviewReceiptReview()
            data = verify_original(order, audits[0], request, actor)
    except DatabaseError as exc:
        raise WalletBookGateUnavailable() from exc
    except ValueError as exc:
        raise WalletBookGateUnavailable() from exc
    if data is None:
        return None
    current_review_staff(request.account)
    request._request._business_audit_recorded = True
    return Response({'code': 0, 'data': data})
