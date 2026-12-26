"""Collect the two parties' round counts before early-completion accounting."""
from hashlib import sha256

from django.conf import settings
from django.db.models import OuterRef, Subquery
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from engagement.db_conflict import api_lock_conflict
from stores.context import current_store
from stores.db import transaction
from wallet.models import IdempotencyKey, Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key, normalize_request_id

from .models import EarlyCompletionRoundsConfirmation as Confirmation
from .models import Order, OrderOriginalShareTransfer


SCOPE = 'order.early-completion.rounds'


class EarlyCompletionConflict(APIException):
    status_code = 409


class RoundsConfirmationInput(serializers.Serializer):
    completed_rounds = serializers.IntegerField(min_value=0, max_value=2147483647)
    client_request_id = serializers.CharField(max_length=64)


def _body(data, *, status=200):
    return Response({'code': 0, 'data': data}, status=status, headers={'Cache-Control': 'no-store'})


def _visible_orders(request):
    store = current_store()
    account = request.account
    if not store or account._state.db != store.database_alias:
        raise PermissionDenied('无法核验本店订单身份')
    if account.account_type == Confirmation.Party.BOSS:
        return Order.objects.filter(customer_account_id=account.pk)
    if account.account_type == Confirmation.Party.PROVIDER:
        return Order.objects.filter(provider_account_id=account.pk)
    raise PermissionDenied('提前完成由老板和本单陪玩本人确认')


def _assignment(order):
    assignments = list(order.providers.all()[:2])
    if (len(assignments) != 1 or assignments[0].provider_account_id != order.provider_account_id
            or not assignments[0].provider_business_cycle or assignments[0].released_at is not None):
        raise EarlyCompletionConflict('订单陪玩或所属周期待核对')
    return assignments[0]


def _verify_order(order):
    snapshot = order.gameplay_snapshot
    gameplay_unit = snapshot.get('price_unit') if isinstance(snapshot, dict) else None
    unit = order.price_unit_snapshot or gameplay_unit
    if (unit != '局' or (gameplay_unit and gameplay_unit != unit)
            or order.required_provider_count != 1 or order.escort_mode != Order.EscortMode.SINGLE
            or not order.in_service_at or order.status != Order.Status.IN_SERVICE
            or order.is_gift_snapshot or order.source_order_id or order.settled_at
            or order.payment_status != Order.PaymentStatus.PAID
            or not 0 < order.amount == order.original_amount == order.unit_price_snapshot * order.game_rounds
            or order.boss_discount or order.promo_discount or order.coupon_discount or order.funding_terms is not None
            or order.refund_records.exists() or order.addon_intents.filter(payment__isnull=False).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        raise EarlyCompletionConflict('当前仅支持已付款且正在履约的无优惠单陪局单')
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS)
                    .select_related('wallet').order_by()[:2])
    if len(payments) != 1:
        raise EarlyCompletionConflict('主单付款凭证待核对')
    payment = payments[0]
    if payment.coin_units_per_coin not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
        raise EarlyCompletionConflict('主单付款凭证待核对')
    if (payment.wallet.account_id != order.customer_account_id or payment.wallet.user_id != order.customer_id
            or payment.amount != -convert_coin_units(order.amount, LEGACY_COIN_UNITS, payment.coin_units_per_coin)
            or payment.balance_after != payment.balance_before + payment.amount
            or payment.reversal_of_id or payment.reversals.exists()):
        raise EarlyCompletionConflict('主单付款凭证待核对')
    from .precise_round_completion import basis
    from .settlement import SettlementError

    try:
        basis(order)
    except SettlementError as exc:
        raise EarlyCompletionConflict(str(exc)) from exc


def _confirmation_data(row):
    if row is None:
        return None
    return {'id': row.pk, 'account_id': row.actor_id, 'business_cycle': row.business_cycle,
            'completed_rounds': row.completed_rounds, 'confirmed_at': row.confirmed_at.isoformat()}


def _state(order, assignment):
    facts = order.early_rounds_confirmations.all()
    latest = facts.filter(party=OuterRef('party')).order_by('-pk')
    by_party = {row.party: row for row in facts.filter(pk=Subquery(latest.values('pk')[:1]))}
    boss = by_party.get(Confirmation.Party.BOSS)
    provider = by_party.get(Confirmation.Party.PROVIDER)
    for row, actor_id, cycle in ((boss, order.customer_account_id, order.business_cycle),
                                 (provider, assignment.provider_account_id, assignment.provider_business_cycle)):
        if row and (row.actor_id != actor_id or row.business_cycle != cycle or row.assignment_id != assignment.pk
                    or row.purchased_rounds != order.game_rounds):
            raise EarlyCompletionConflict('原局数确认凭证待核对')
    agreed = None
    if boss and provider:
        state = 'DISAGREEMENT'
        if boss.completed_rounds == provider.completed_rounds:
            state = 'AGREED'
            agreed = boss.completed_rounds
    else:
        state = 'AWAITING_OTHER_PARTY' if boss or provider else 'AWAITING_CONFIRMATIONS'
    return {'order_id': order.pk, 'state': state, 'purchased_rounds': order.game_rounds, 'agreed_rounds': agreed,
            'boss_confirmation': _confirmation_data(boss), 'provider_confirmation': _confirmation_data(provider)}


def _participant_cycle(order, assignment, account, *, lock=False):
    cycle = order.business_cycle if account.account_type == Confirmation.Party.BOSS else assignment.provider_business_cycle
    current = ClubAccount.objects.filter(pk=account.pk, account_type=account.account_type,
        is_active=True, can_login=True, license_membership_active=True, business_cycle=cycle)
    if lock:
        current = current.select_for_update()
    if account.business_cycle != cycle or current.values_list('pk', flat=True).first() is None:
        raise PermissionDenied('订单属于此前账号周期，请联系门店核对')
    return cycle


def detail_summary(order, account=None):
    snapshot = order.gameplay_snapshot
    unit = snapshot.get('price_unit') if isinstance(snapshot, dict) else None
    if not (isinstance(unit, str) and unit.strip()):
        unit = order.price_unit_snapshot
    if not (isinstance(unit, str) and unit.strip()) or unit.strip() != '局':
        return None
    if account is not None and (account.account_type, account.pk) not in (
            (Confirmation.Party.BOSS, order.customer_account_id),
            (Confirmation.Party.PROVIDER, order.provider_account_id)):
        return None
    from .settlement import SettlementError
    try:
        assignment = _assignment(order)
        if account is not None and account.account_type in (Confirmation.Party.BOSS, Confirmation.Party.PROVIDER):
            _participant_cycle(order, assignment, account)
        from .precise_round_completion import agreed_precise_rounds, posted_return
        applied = posted_return(order)
        if applied:
            return applied[1]
        if order.status == Order.Status.COMPLETED and agreed_precise_rounds(order):
            return None
        if not order.early_rounds_confirmations.exists():
            if not settings.EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED:
                return None
            _verify_order(order)
        return _state(order, assignment)
    except (PermissionDenied, EarlyCompletionConflict, ValidationError, SettlementError):
        return None


class EarlyCompletionRoundsView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, order_id):
        order = get_object_or_404(_visible_orders(request), pk=order_id)
        assignment = _assignment(order)
        _participant_cycle(order, assignment, request.account)
        from .precise_round_completion import agreed_precise_rounds, posted_return
        from .settlement import SettlementError

        try:
            applied = posted_return(order)
        except SettlementError as exc:
            raise EarlyCompletionConflict(str(exc)) from exc
        if applied:
            return _body(applied[1])
        if order.status == Order.Status.COMPLETED and agreed_precise_rounds(order):
            raise EarlyCompletionConflict('原局单结单缺少提前完成执行凭证')
        if not order.early_rounds_confirmations.exists():
            self._require_enabled()
            _verify_order(order)
        return _body(_state(order, assignment))

    @api_lock_conflict
    @transaction.atomic
    def post(self, request, order_id):
        order = get_object_or_404(_visible_orders(request).select_for_update(), pk=order_id)
        account = request.account
        serializer = RoundsConfirmationInput(data=request.data)
        if (not isinstance(request.data, dict) or set(request.data) != set(serializer.fields)
                or type(request.data['completed_rounds']) is not int):
            raise ValidationError('请提交已打完的整局数及请求编号')
        serializer.is_valid(raise_exception=True)
        completed = serializer.validated_data['completed_rounds']
        key = normalize_request_id(serializer.validated_data['client_request_id'])
        if key.startswith(DERIVED_KEY_PREFIX):
            raise ValidationError('请求编号不可使用服务端保留前缀')
        assignment = _assignment(order)
        cycle = _participant_cycle(order, assignment, account, lock=True)
        fingerprint = sha256(f'{order.pk}:{assignment.pk}:{cycle}:{account.account_type}:{completed}'.encode()).hexdigest()
        receipt = IdempotencyKey.objects.filter(account=account, request_id=key).first()
        if receipt:
            if (receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint
                    or not isinstance(receipt.response, dict) or receipt.response.get('order_id') != order.pk):
                raise EarlyCompletionConflict('请求编号已用于其他局数确认或业务')
            return _body(receipt.response, status=201)

        self._require_enabled()
        _verify_order(order)
        if completed >= order.game_rounds:
            raise ValidationError('提前完成局数不在此付款支持的范围内')
        if _state(order, assignment)['state'] == 'AGREED':
            raise EarlyCompletionConflict('双方已确认同一局数，请查看原确认记录')
        if not claim_idempotency_key(account=account, request_id=key, scope=SCOPE):
            raise EarlyCompletionConflict('请求编号已用于其他业务')
        Confirmation.objects.create(order=order, assignment=assignment, actor=account, party=account.account_type,
            business_cycle=cycle, purchased_rounds=order.game_rounds, completed_rounds=completed)
        data = _state(order, assignment)
        IdempotencyKey.objects.filter(account=account, request_id=key, scope=SCOPE).update(
            request_fingerprint=fingerprint, response=data,
        )
        return _body(data, status=201)

    @staticmethod
    def _require_enabled():
        if not settings.EARLY_COMPLETION_ROUNDS_CONFIRMATION_ENABLED:
            raise NotFound('提前完成局数确认尚未开放')
