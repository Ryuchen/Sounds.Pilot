"""Handle the buyer's timed cancellation of a single or team grab order."""
from django.conf import settings
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError

from stores.db import transaction

from common.api_envelope import error_response, error_from_status
from .grab_customer_review import default_timed_cancel_key, request_cancellation
from .grab_receipt_probe import GrabRequestConflict, record_intent
from .grab_round_facts import GrabRoundReviewRequired
from .settlement import SettlementError


def _cancelled():
    message = '订单已取消' if settings.WALLET_BOOK_WRITE_GATE_ENABLED else '订单已取消，资金及权益已按规则退回'
    return Response({'code': 0, 'msg': message, 'data': {'status': 'CANCELLED'}})


def _cutover_result(order_id, account_id, result, key, state):
    from .models import OrderRefund
    from .points_service_payment import display_has_points
    from .points_service_refund import (GRAB_CANCEL_KEYS, TEAM_GRAB_CUTOVER_KEY, points_cutover_refund_ids,
                                        verify_refund_history_locked)

    refunds = list(OrderRefund.objects.filter(order_id=order_id, order__customer_account_id=account_id)
                   .select_related('order')[:2])
    team_return = isinstance(state.ranking_snapshot, dict) and TEAM_GRAB_CUTOVER_KEY in state.ranking_snapshot
    review = {'code': 409, 'errorCode': 'REFUND_RECEIPT_REVIEW', 'msg': '取消退款或积分凭据待核对'}
    if not refunds or not display_has_points(refunds[0].order):
        return Response(review, status=409) if team_return else None
    refs = points_cutover_refund_ids(refunds)
    if not refs:
        return Response(review, status=409) if team_return else None
    if len(refunds) == 1 and refunds[0].order.status_logs.filter(action='AUTO_CANCEL', from_status='PENDING',
            to_status='CANCELLED', operator_account_id__isnull=True).exists():
        if team_return or refunds[0].client_request_id:
            return Response(review, status=409)
        return Response({'code': 0, 'msg': '订单已取消', 'data': {'status': 'CANCELLED'}})
    if len(refunds) != 1 or not result or result.state != 'BEFORE' or refunds[0].client_request_id != key:
        return error_response(409, 'REFUND_RECEIPT_REVIEW', '请按原取消请求编号核对退款')
    refund = refunds[0]
    try:
        with transaction.atomic():
            posted = verify_refund_history_locked(refund.pk)
            basis = posted.refund.benefit_effects.get(GRAB_CANCEL_KEYS.get(refund.order.required_provider_count))
            if not isinstance(basis, dict) or basis.get('cancel_probe_id') != result.receipt_id:
                raise ValidationError('原取消登记和返款不一致')
            credit = posted.coin_transaction
    except ValidationError:
        return Response(review, status=409)
    return Response({'code': 0, 'msg': '订单已取消，款项及原抵扣积分已退回', 'data': {
        'status': 'CANCELLED', 'client_request_id': key, 'points_return_hundredths': posted.points_hundredths,
        'wallet_credit': {'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
                          'transaction_id': credit.pk}}})


def cancel(request, order_id, *, state, enabled, resolve, team):
    if request.account.account_type != 'BOSS':
        return error_from_status(404, '订单不存在')
    if state is None:
        return request_cancellation(request, order_id, request_key=request.data.get('client_request_id'))
    if state.round.pool.order.customer_account_id != request.account.pk:
        return error_from_status(404, '订单不存在')
    request_key = request.data.get('client_request_id')
    if team and not request_key:
        request_key = None
    key = request_key
    if key is None:
        key = default_timed_cancel_key(order_id, request.account.pk, team=team)
    if not isinstance(key, str) or not key.strip() or len(key) > 64:
        return error_from_status(400, '取消请求编号无效')
    reason = request.data.get('reason') or ''
    if not isinstance(reason, str):
        return error_from_status(400, '取消原因无效')
    reason = reason.strip()[:255]
    from .grab_customer_wallet_refund import recover_wallet_refund
    replay = recover_wallet_refund(request, order_id, key, reason)
    if replay is not None:
        return replay
    if not enabled and state.status != 'CANCELLED':
        return error_from_status(503, '订单取消暂需客服核对，请联系客服')

    active = state.status in ('OPEN', 'PARKED')
    try:
        result = record_intent(state.round_id, request.account.pk, 'BOSS_CANCEL', key,
                               {'reason': reason}, single_flow=not team, team_flow=team,
                               replay_only=not active)
    except GrabRequestConflict as exc:
        return error_response(409, 'REQUEST_ID_CONFLICT', str(exc))
    except GrabRoundReviewRequired:
        return request_cancellation(request, order_id, request_key=request_key)
    except ValueError as exc:
        return error_from_status(400, str(exc))

    if result and result.state == 'AFTER':
        return error_response(409, 'GRAB_CANCEL_CLOSED', '订单取消时限已到')
    if state.status == 'CANCELLED':
        replayed = _cutover_result(order_id, request.account.pk, result, key, state)
        if replayed is not None:
            return replayed
        review = request_cancellation(request, order_id, request_key=request_key, replay_only=True)
        if review is not None:
            return review
        if result is not None and result.state == 'REVIEW':
            return error_response(409, 'GRAB_CANCEL_RECEIPT_REVIEW', '原取消登记结果待核对')
        return _cancelled()
    if result and not result.current_round:
        return error_from_status(409, '取消登记属于旧轮，请查看原订单结果')
    if state.status == 'REVIEW' or (active and (result is None or result.state != 'BEFORE')):
        return request_cancellation(request, order_id, request_key=request_key)
    if not active:
        return error_from_status(409, '订单已分配或正在核对，请查看订单状态')
    try:
        outcome = resolve(order_id)
    except SettlementError:
        return error_response(409, 'REFUND_LEDGER_INCOMPLETE', '取消退款凭据待核对')
    if outcome in ('WALLET_BOOK_WRITE_PAUSED', 'WALLET_BOOK_GATE_UNAVAILABLE'):
        return error_response(503, outcome, '钱包退款待处理，请稍后按原取消编号重试')
    if outcome == 'WAIT_ROUND_REVIEW':
        return request_cancellation(request, order_id, request_key=request_key)
    if outcome != 'CANCELLED':
        return error_from_status(409, '取消请求已登记，请查看订单状态')
    replay = recover_wallet_refund(request, order_id, key, reason)
    if replay is not None:
        return replay
    verified = _cutover_result(order_id, request.account.pk, result, key, state)
    if verified is not None:
        return verified
    return _cancelled()
