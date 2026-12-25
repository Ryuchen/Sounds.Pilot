"""Authenticated, same-seat confirmation and principal refund for hourly reservations."""
from hashlib import sha256

from django.conf import settings
from django.db.models import Exists, OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.views import APIView

from club_accounts.permissions import IsClubAccountAuthenticated
from engagement.db_conflict import api_lock_conflict
from stores.context import current_store
from stores.db import transaction
from wallet.models import IdempotencyKey
from wallet.services import (
    DERIVED_KEY_PREFIX, WalletAddressingError, claim_idempotency_key, get_wallet, normalize_request_id,
)
from wallet.settlement_clocks import sample

from . import early_completion_hours as hours
from . import dual_hourly_transfer_confirmation as transferred
from .early_completion_rounds import EarlyCompletionConflict, _body, _participant_cycle
from .financial_lock import lock_existing_order_money
from .models import Order, OrderOriginalShareTransfer, ReservationSeat
from .settlement import SettlementError
from .state_machine import IllegalTransitionError
from common.api_envelope import error_response


CONFIRM_SCOPE = 'order.dual-hours.confirm'


def _locked_seat(request, order_id, seat_number):
    store = current_store()
    actor = request.account
    if not store or actor._state.db != store.database_alias:
        raise PermissionDenied('无法核验本店订单身份')
    if seat_number not in (1, 2):
        raise NotFound('订单或目标席不存在')
    orders = Order.objects.select_for_update()
    if actor.account_type == 'BOSS':
        orders = orders.filter(customer_account=actor)
    elif actor.account_type == 'PROVIDER':
        seats = ReservationSeat.objects.filter(
            reservation__order_id=OuterRef('pk'), number=seat_number)
        transferred_seat = ReservationSeat.objects.filter(
            reservation__order_id=OuterRef('previous_segment__attribution__order_id'), number=seat_number)
        incoming = OrderOriginalShareTransfer.objects.filter(
            previous_segment__attribution__order_id=OuterRef('pk'),
            previous_segment__provider_account_id__in=Subquery(transferred_seat.values('provider_account_id')),
            next_segment__provider_account=actor)
        orders = orders.filter(Q(Exists(seats.filter(provider_account=actor))) | Q(Exists(incoming)))
    else:
        raise PermissionDenied('仅本单老板和目标席陪玩可确认')
    order = get_object_or_404(orders, pk=order_id)
    return order, order.dual_hourly_agreements.filter(seat__number=seat_number).first()


def _is_transferred(order, agreement):
    return agreement is None and OrderOriginalShareTransfer.objects.filter(
        previous_segment__attribution__order=order).exists()


def _request_number(raw):
    key = normalize_request_id(raw)
    if not isinstance(raw, str) or not key or key != raw.strip() or key.startswith(DERIVED_KEY_PREFIX):
        raise ValidationError('请提交有效的提前完成请求编号')
    return key


def _require_enabled():
    if not settings.EARLY_COMPLETION_HOURS_ENABLED or not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        raise NotFound('双陪小时单按席提前完成尚未开放')


def _confirmations(order, basis, agreement):
    rows = {}
    if agreement:
        identities = {'BOSS': (order.customer_account_id, order.business_cycle),
                      'PROVIDER': (basis.provider_account_id, basis.provider_business_cycle)}
        for row in agreement.confirmations.all():
            if identities.get(row.party) != (row.actor_id, row.business_cycle):
                raise SettlementError('该席原确认人或账号周期待核对')
            rows[row.party] = {'id': row.pk, 'confirmed_at': row.confirmed_at.isoformat()}
        if bool(agreement.ready_at) != (set(rows) == {'BOSS', 'PROVIDER'}):
            raise SettlementError('该席双方确认或退款准备凭证待核对')
    return rows


def _state(order, basis, agreement, confirmations):
    if agreement and agreement.refund_id:
        state = 'APPLIED'
    elif len(confirmations) == 2:
        state = 'READY'
    elif order.status != Order.Status.IN_SERVICE:
        state = 'CLOSED'
    elif confirmations:
        state = 'AWAITING_OTHER_PARTY'
    else:
        state = 'AWAITING_CONFIRMATIONS'
    return _state_data(order, basis, agreement, confirmations, state)


def _state_data(order, basis, agreement, confirmations, state):
    return {
        'order_id': order.pk, 'seat_number': basis.seat_number, 'state': state,
        'purchased_seconds': basis.purchased_seconds,
        'actual_seconds': agreement.actual_seconds if agreement else None,
        'threshold_seconds': agreement.threshold_seconds if agreement else None,
        'threshold_version': agreement.threshold_version if agreement else None,
        'boss_confirmation': confirmations.get('BOSS'), 'provider_confirmation': confirmations.get('PROVIDER'),
        'ready_refund_amount': agreement.ready_amount if state == 'READY' else None,
        'coin_units_per_coin': basis.coin_units_per_coin,
    }


def _refund_data(order_id, seat_number, refund):
    return {'order_id': order_id, 'seat_number': seat_number, 'state': 'APPLIED', 'refund_id': refund.pk,
            'refund_amount': refund.amount, 'coin_units_per_coin': refund.customer_transaction.coin_units_per_coin,
            'refunded_at': refund.created_at.isoformat()}


def _replay_confirmation(order, basis, agreement, actor, receipt, key, fingerprint):
    if receipt.request_id != key or receipt.scope != CONFIRM_SCOPE or receipt.request_fingerprint != fingerprint:
        raise EarlyCompletionConflict('请求编号已用于其他操作、席位或实际时长')
    rows = _confirmations(order, basis, agreement)
    saved = receipt.response
    if not isinstance(saved, dict) or actor.account_type not in rows:
        raise SettlementError('该席原请求编号对应的确认凭证待核对')
    state = saved.get('state')
    if state == 'AWAITING_OTHER_PARTY':
        rows = {actor.account_type: rows[actor.account_type]}
    elif state != 'READY' or len(rows) != 2:
        raise SettlementError('该席原请求编号对应的处理阶段待核对')
    if saved != _state_data(order, basis, agreement, rows, state):
        raise SettlementError('该席原请求编号对应的确认凭证待核对')
    return _body(saved, status=201)


class DualHourlyConfirmationView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    @api_lock_conflict
    @transaction.atomic
    def get(self, request, order_id, seat_number):
        try:
            order, agreement = _locked_seat(request, order_id, seat_number)
            if _is_transferred(order, agreement):
                if not hasattr(order, 'transferred_hourly_agreement'):
                    _require_enabled()
                return transferred.confirmation(order, seat_number, request.account)
            if agreement is None:
                _require_enabled()
            bases = hours._dual_hourly_bases(order)
            basis = bases[seat_number]
            _participant_cycle(order, basis, request.account)
            if agreement and agreement.refund_id:
                hours.verify_dual_hourly_refund(order, agreement.refund)
                result = _state(order, basis, agreement, _confirmations(order, basis, agreement))
                return _body({**result, **_refund_data(order.pk, seat_number, agreement.refund)})
            if order.status == Order.Status.IN_SERVICE or not agreement or agreement.ready_at:
                hours.verify_dual_hourly_confirmation_scope(
                    order, bases, seat_number, at=sample().at, agreement=agreement)
            return _body(_state(order, basis, agreement, _confirmations(order, basis, agreement)))
        except SettlementError as exc:
            raise EarlyCompletionConflict(str(exc)) from exc

    @api_lock_conflict
    @transaction.atomic
    def post(self, request, order_id, seat_number):
        serializer = hours.HoursConfirmationInput(data=request.data)
        if (not isinstance(request.data, dict)
                or set(request.data) != {'actual_seconds', 'client_request_id'}
                or type(request.data['actual_seconds']) is not int):
            raise ValidationError('请提交实际服务的整数秒数及请求编号')
        serializer.is_valid(raise_exception=True)
        actual = serializer.validated_data['actual_seconds']
        key = _request_number(request.data['client_request_id'])
        actor = request.account
        try:
            order, agreement = _locked_seat(request, order_id, seat_number)
            if _is_transferred(order, agreement):
                return transferred.confirmation(order, seat_number, actor, key=key, actual=actual)
            receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
            if receipt is None:
                _require_enabled()
            bases = hours._dual_hourly_bases(order)
            basis = bases[seat_number]
            cycle = _participant_cycle(order, basis, actor)
            fingerprint = sha256(f'{order.pk}:{seat_number}:{cycle}:{actor.account_type}:{actual}'.encode()).hexdigest()
            if receipt:
                return _replay_confirmation(order, basis, agreement, actor, receipt, key, fingerprint)
            if agreement and agreement.actual_seconds != actual:
                raise EarlyCompletionConflict('请核对本席双方确认的实际服务时长')
            if agreement and agreement.confirmations.filter(party=actor.account_type).exists():
                raise EarlyCompletionConflict('本次时长已确认，请使用原请求编号')
            # Keep the existing order → money mutex → customer wallet → account lock order.
            lock_existing_order_money()
            wallet = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id,
                                for_update=True, create=False, bind_missing=False)
            if not wallet or not wallet.is_active:
                raise SettlementError('原付款钱包待核对')
            _participant_cycle(order, basis, actor, lock=True)
            if basis.shared_coupon:
                bases = hours._dual_hourly_bases(order, lock=True)
                basis = bases[seat_number]
            confirmed_at = sample(fresh=True).at
            rules = hours.verify_dual_hourly_confirmation_scope(
                order, bases, seat_number, at=confirmed_at, actual_seconds=actual, agreement=agreement, lock=True)
            if not claim_idempotency_key(account=actor, request_id=key, scope=CONFIRM_SCOPE):
                raise EarlyCompletionConflict('请求编号已用于其他操作或席位')
            confirmation = hours._record_dual_hourly_confirmation(
                order, basis, actor, cycle, actual, confirmed_at, rules=rules)
            agreement = confirmation.agreement
            if agreement.confirmations.count() == 2:
                agreement = hours.prepare_dual_hourly_seat_refund(order.pk, seat_number)
            result = _state(order, basis, agreement, _confirmations(order, basis, agreement))
            saved = IdempotencyKey.objects.filter(account=actor, request_id=key, scope=CONFIRM_SCOPE).update(
                request_fingerprint=fingerprint, response=result)
            if saved != 1:
                raise SettlementError('该席时长确认回执待核对')
            return _body(result, status=201)
        except WalletAddressingError as exc:
            raise EarlyCompletionConflict('原付款钱包待核对') from exc
        except transferred.NewConfirmationDurationOutOfRange as exc:
            transaction.set_rollback(True)
            return error_response(
                       409,
                       'EARLY_COMPLETION_DURATION_OUT_OF_RANGE',
                       str(exc),
                       data={'client_request_id': key},
                   )
        except SettlementError as exc:
            raise EarlyCompletionConflict(str(exc)) from exc


class DualHourlyRefundView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    @api_lock_conflict
    def post(self, request, order_id, seat_number):
        if not isinstance(request.data, dict) or set(request.data) != {'client_request_id'}:
            raise ValidationError('只需提交提前完成请求编号')
        key = _request_number(request.data['client_request_id'])
        try:
            refund = hours.apply_dual_hourly_seat_refund(
                order_id, seat_number, actor=request.account, client_request_id=key)
        except WalletAddressingError as exc:
            raise EarlyCompletionConflict('原付款钱包待核对') from exc
        except (SettlementError, IllegalTransitionError) as exc:
            raise EarlyCompletionConflict(str(exc)) from exc
        return _body(_refund_data(order_id, seat_number, refund))
