"""Recover a timed buyer cancellation from the original paid grab round."""
from django.conf import settings
from django.db import DatabaseError
from django.db.models import Q
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response

from engagement.default_funding_refunds import verify_full_restoration
from stores.db import transaction
from wallet.book_snapshot import read_wallet_book
from wallet.book_write_gate import WalletBookGateUnavailable
from wallet.models import Transaction
from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
from common.api_envelope import error_response, error_from_status
from .customer_wallet_cancellation import current_owner, original_source_rows, wallet_credit
from .grab_round_facts import current_round, latest_round_state
from .models import Order, OrderGrabReceiptProbe, OrderGrabRound, OrderRefund
from .settlement import SettlementError


MARKER = 'timed_grab_wallet_refund'


class TimedGrabRefundReview(APIException):
    status_code = 409
    default_code = 'REFUND_RECEIPT_REVIEW'
    default_detail = '原取消登记、抢单轮次或钱包返款待核对'


def supports_wallet_receipt(order):
    from .staff_grab_funding import marked

    snapshot = getattr(order, 'default_points_snapshot', None)
    opening = getattr(order, 'grab_opening_intent', None)
    native_sources = marked(order) or (snapshot and order.funding_terms is None
        and snapshot.sources.exists() and not snapshot.sources.exclude(kind='PREPAID').exists())
    return bool(order.amount > 0 and order.customer_account_id and order.required_provider_count in (1, 2)
        and opening and opening.state == 'OBSERVED' and native_sources
        and not order.provider_account_id and not order.provider_id and not order.providers.exists()
        and not order.is_gift_snapshot and not order.requires_boss_selection and not order.source_order_id
        and not order.in_service_at and not order.settled_at and not order.consumption_confirmed_at
        and not hasattr(order, 'reservation') and not hasattr(order, 'platform_subsidy')
        and not hasattr(order, 'points_redemption')
        and not hasattr(order, 'grab_review_cancellation'))


def _verified_evidence(order, state, probe, refund):
    from .grab_receipt_probe import _effective_state
    from .staff_grab_funding import marked, verify_posted_refund

    credit = refund.customer_transaction
    buyer = order.customer_account_id
    reason = (probe.payload.get('reason') or '客户取消') if isinstance(probe.payload, dict) else None
    if (not supports_wallet_receipt(order) or state.status != 'CANCELLED' or state.winner_id
            or not isinstance(state.ranking_snapshot, dict)
            or state.round_id != probe.round_id or probe.kind != 'BOSS_CANCEL' or probe.actor_id != buyer
            or probe.actor_business_cycle != order.business_cycle or _effective_state(probe, None) != 'BEFORE'
            or order.status != order.Status.CANCELLED or order.payment_status != order.PaymentStatus.REFUNDED
            or not order.refunded_at or order.cancel_reason != reason or refund.reason != reason
            or refund.amount != order.amount or refund.operator_account_id != buyer or refund.operator_id
            or refund.recovered_amount or refund.negotiated_allocation or refund.recovery_lines.exists()
            or not credit or credit.order_id != order.pk or credit.tx_type != Transaction.TxType.REFUND
            or credit.status != Transaction.Status.SUCCESS or credit.operator_account_id != buyer or credit.operator_id
            or (credit.wallet.account_id, credit.wallet.user_id) != (buyer, order.customer_id)
            or credit.amount != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, credit.coin_units_per_coin)
            or credit.balance_after != credit.balance_before + credit.amount or credit.reversal_of_id or credit.reversals.exists()
            or not probe.upper_observed_at or not probe.upper_observed_at <= refund.created_at <= credit.created_at <= order.refunded_at
            or list(order.refund_records.values_list('pk', flat=True)) != [refund.pk]):
        raise TimedGrabRefundReview()
    current_round(state.round.pool, state.round_id)
    opening = order.grab_opening_intent
    payment = order.transactions.get(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS)
    if marked(order):
        verify_posted_refund(order, refund)
        sources = order.funding_terms['sources']
    else:
        verify_full_restoration(order, refund, principal_only=True)
        sources = original_source_rows(order)
    if (opening.payment_id != payment.pk or opening.paid_amount != order.amount
            or order.status_logs.filter(action='CANCEL', from_status=order.Status.PENDING,
                to_status=order.Status.CANCELLED, operator_account_id=buyer, reason=reason,
                created_at__gte=order.refunded_at).count() != 1):
        raise TimedGrabRefundReview()
    return {
        'version': 1, 'probe_id': probe.pk, 'request_key': probe.request_key, 'fingerprint': probe.fingerprint,
        'round_id': state.round_id, 'order_cycle': order.business_cycle, 'payment_id': payment.pk,
        'refund_id': refund.pk, 'credit_id': credit.pk, 'credit_units': credit.coin_units_per_coin,
        'sources': sources,
    }, payment.coin_units_per_coin


def record_wallet_refund(order, state, probe, refund):
    from .staff_grab_funding import marked

    if (not (settings.WALLET_BOOK_WRITE_GATE_ENABLED or marked(order))
            or not probe or not supports_wallet_receipt(order)):
        return
    try:
        if refund is None:
            raise TimedGrabRefundReview()
        marker, _ = _verified_evidence(order, state, probe, refund)
        refund.benefit_effects = {**refund.benefit_effects, MARKER: marker}
        refund.save(update_fields=['benefit_effects'])
        state.ranking_snapshot = {**state.ranking_snapshot, MARKER: refund.pk}
        state.save(update_fields=['ranking_snapshot'])
    except (TimedGrabRefundReview, ValidationError, ValueError) as exc:
        raise SettlementError('原取消登记或老板返款待核对') from exc


def _round_refund_pointer(state):
    return state.ranking_snapshot.get(MARKER) if state and isinstance(state.ranking_snapshot, dict) else None


def _verify_recorded_refund(order, state, probe, refund, pointer):
    evidence, units = _verified_evidence(order, state, probe, refund)
    if (pointer != refund.pk or not isinstance(refund.benefit_effects, dict)
            or refund.benefit_effects.get(MARKER) != evidence):
        raise TimedGrabRefundReview()
    return units


def verify_timed_notice(order, refund, receipt_id):
    """A delayed notice may only report facts still backed by the original receipt."""
    try:
        state = latest_round_state(order.pk, seats=order.required_provider_count)
        pointer = _round_refund_pointer(state)
        if pointer is None and (not isinstance(refund.benefit_effects, dict) or MARKER not in refund.benefit_effects):
            return True
        probe = OrderGrabReceiptProbe.objects.filter(pk=receipt_id, round__pool__order=order).first()
        if not state or not probe:
            return False
        _verify_recorded_refund(order, state, probe, refund, pointer)
    except (TimedGrabRefundReview, ValidationError, ValueError):
        return False
    return True


def recover_wallet_refund(request, order_id, key, reason):
    from .grab_receipt_probe import _effective_state
    from .staff_grab_funding import VERSION_KEY
    from site_messages.models import CustomerCancellationNotice

    if transaction.get_connection().vendor != 'mysql':
        return None
    if (not settings.WALLET_BOOK_WRITE_GATE_ENABLED
            and not Order.objects.filter(pk=order_id, funding_terms__has_key=VERSION_KEY).exists()
            and not OrderRefund.objects.filter(order_id=order_id, benefit_effects__has_key=MARKER).exists()
            and not OrderGrabRound.objects.filter(pool__order_id=order_id).filter(
                Q(single_state__ranking_snapshot__has_key=MARKER) | Q(team_state__ranking_snapshot__has_key=MARKER)).exists()):
        return None
    try:
        with read_wallet_book():
            order = Order.objects.filter(pk=order_id, status=Order.Status.CANCELLED,
                                         customer_account=request.account).first()
            if not order:
                return None
            if not current_owner(request.account, order):
                return error_from_status(404, '订单不存在')
            state = latest_round_state(order_id, seats=order.required_provider_count)
            pointer = _round_refund_pointer(state)
            refunds = list(order.refund_records.select_related('customer_transaction__wallet')[:2])
            scoped = [refund for refund in refunds if isinstance(refund.benefit_effects, dict) and MARKER in refund.benefit_effects]
            if not (scoped or pointer is not None or supports_wallet_receipt(order)):
                return None
            probes = list(OrderGrabReceiptProbe.objects.filter(round__pool__order=order, actor=request.account,
                kind='BOSS_CANCEL', request_key=key)[:2])
            if len(probes) > 1:
                raise TimedGrabRefundReview()
            if not probes:
                if scoped and any(isinstance(refund.benefit_effects[MARKER], dict)
                        and refund.benefit_effects[MARKER].get('request_key') == key for refund in scoped):
                    raise TimedGrabRefundReview()
                return Response({'code': 0, 'msg': '订单已取消', 'data': {'status': 'CANCELLED'}})
            probe = probes[0]
            if probe.payload != {'reason': reason} and not (not reason and probe.payload == {}):
                return error_response(409, 'REQUEST_ID_CONFLICT', '取消请求编号已用于其他说明')
            if _effective_state(probe, None) == 'AFTER':
                return error_response(409, 'GRAB_CANCEL_CLOSED', '订单取消时限已到')
            if not state or len(refunds) != 1:
                raise TimedGrabRefundReview()
            refund = refunds[0]
            if scoped or pointer is not None:
                units = _verify_recorded_refund(order, state, probe, refund, pointer)
            else:
                if not CustomerCancellationNotice.objects.filter(order=order, receipt=probe, refund=refund,
                        review_audit__isnull=True, wallet_transaction_id=refund.customer_transaction_id,
                        account_id=order.customer_account_id, business_cycle=order.business_cycle).exists():
                    raise TimedGrabRefundReview()
                _, units = _verified_evidence(order, state, probe, refund)
            data = {'id': order.pk, 'status': order.status, 'payment_status': order.payment_status,
                'amount': convert_coin_units(order.amount, LEGACY_COIN_UNITS, units),
                'coin_units_per_coin': units, 'client_request_id': key, 'wallet_credit': wallet_credit(refund)}
    except DatabaseError as exc:
        raise WalletBookGateUnavailable() from exc
    except (ValidationError, ValueError) as exc:
        raise TimedGrabRefundReview() from exc
    if not current_owner(request.account, order):
        return error_from_status(404, '订单不存在')
    return Response({'code': 0, 'msg': '订单已取消，已核对原钱包返款', 'data': data})
