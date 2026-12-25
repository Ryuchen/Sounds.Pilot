"""Provider gift-order responsibility registered before service, reviewed and charged."""
from django.db import IntegrityError
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied

from club_accounts.models import ClubAccount
from common.canonical_json import digest
from console.permissions import get_account_permissions, is_console_account
from stores.context import current_store
from stores.db import transaction
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, convert_coin_units
from wallet.services import WalletAddressingError, get_wallet

from .financial_lock import lock_order_money
from .gift_liability_models import OrderGiftLiability, OrderGiftLiabilityEvent
from .models import Order

STORE_PERMISSION = 'order:refund'
VIEW_PERMISSIONS = frozenset({'order:view', 'order:refund'})


class GiftLiabilityInvalid(APIException):
    status_code = 400
    default_code = 'GIFT_LIABILITY_INVALID'
    default_detail = '赠单承担登记参数无效'


class GiftLiabilityConflict(APIException):
    status_code = 409
    default_code = 'GIFT_LIABILITY_CONFLICT'
    default_detail = '赠单承担登记冲突'


class GiftLiabilityNotFound(APIException):
    status_code = 404
    default_code = 'GIFT_LIABILITY_NOT_FOUND'
    default_detail = '赠单承担登记不存在'


class GiftLiabilityNotPerformed(GiftLiabilityConflict):
    default_code = 'GIFT_LIABILITY_NOT_PERFORMED'
    default_detail = '责任陪玩尚未实际履约，暂未到扣收时点'


class GiftLiabilityForbidden(PermissionDenied):
    default_code = 'GIFT_LIABILITY_FORBIDDEN'
    default_detail = '当前账号无权处理赠单承担登记'


def _alias():
    return transaction.get_connection().alias


def _require_permission(actor, permissions):
    if actor is None or getattr(actor, 'pk', None) is None:
        raise GiftLiabilityForbidden()
    alias = _alias()
    if actor._state.db is not None and actor._state.db != alias:
        raise GiftLiabilityForbidden('账号不属于当前门店')
    current = ClubAccount.objects.filter(
        pk=actor.pk, account_type=ClubAccount.AccountType.STAFF, business_cycle=actor.business_cycle,
        is_active=True, can_login=True, license_membership_active=True).first()
    if not current or not is_console_account(current):
        raise GiftLiabilityForbidden()
    held = get_account_permissions(current)
    if not set(permissions).intersection(held):
        raise GiftLiabilityForbidden()
    return current


def require_gift_liability_staff(actor):
    return _require_permission(actor, {STORE_PERMISSION})


def require_gift_liability_viewer(actor):
    return _require_permission(actor, VIEW_PERMISSIONS)


def _clean_text(value, field, max_length):
    if not isinstance(value, str):
        raise GiftLiabilityInvalid(f'{field} 须为字符串')
    cleaned = value.strip()
    if not cleaned:
        raise GiftLiabilityInvalid(f'{field} 不能为空')
    if len(cleaned) > max_length:
        raise GiftLiabilityInvalid(f'{field} 长度不能超过 {max_length}')
    return cleaned


def _clean_positive_int(value, field):
    if type(value) is not int or value <= 0:
        raise GiftLiabilityInvalid(f'{field} 须为正整数')
    return value


def _dt(value):
    return value.isoformat() if value else None


def _register_fingerprint(order_id, provider_account_id, amount_hundredths, offline_reference, reason):
    return digest(['GIFT_LIABILITY_REGISTER', order_id, provider_account_id,
                   amount_hundredths, offline_reference, reason])


def _decision_fingerprint(liability_id, decision, reason):
    return digest(['GIFT_LIABILITY_DECISION', liability_id, decision, reason])


def _charge_fingerprint(liability_id, kind, client_request_id, amount_hundredths):
    return digest(['GIFT_LIABILITY_CHARGE', kind, liability_id, client_request_id, amount_hundredths])


def _release_fingerprint(liability_id, reason):
    return digest(['GIFT_LIABILITY_RELEASE', liability_id, reason])


def _audit(actor, row, action, *, client_request_id='', method='SYSTEM', **detail):
    from console.models import AdminAuditLog
    store = current_store()
    AdminAuditLog.objects.create(
        operator_account=actor, operator_name=(actor.nickname or actor.username)[:150],
        method=method, path='', resource='order-gift-liability', object_id=str(row.pk), status_code=200,
        request_body={
            'store_slug': store.slug if store else '',
            'action': action,
            'client_request_id': client_request_id,
            **detail,
        },
    )


def _record_event(liability, *, kind, actor, client_request_id, fingerprint, detail=None):
    return OrderGiftLiabilityEvent.objects.create(
        liability=liability, kind=kind, actor=actor, actor_business_cycle=actor.business_cycle,
        client_request_id=client_request_id, request_fingerprint=fingerprint, detail=detail or {})


def _save_decision(row, update_fields):
    try:
        with transaction.atomic():
            row.save(update_fields=update_fields)
    except IntegrityError as exc:
        raise GiftLiabilityConflict('操作编号已用于其他赠单审批') from exc


def _active_provider(provider_account_id, *, business_cycle=None):
    query = ClubAccount.objects.filter(
        pk=provider_account_id, account_type=ClubAccount.AccountType.PROVIDER,
        is_active=True, can_login=True, license_membership_active=True)
    if business_cycle is not None:
        query = query.filter(business_cycle=business_cycle)
    return query.first()


@transaction.atomic
def register_gift_liability(*, actor, order_id, provider_account_id, amount_hundredths,
                            offline_reference, reason, client_request_id):
    """Register a provider's gift-order responsibility before service starts."""
    require_gift_liability_staff(actor)
    order_id = _clean_positive_int(order_id, 'order_id')
    provider_account_id = _clean_positive_int(provider_account_id, 'provider_account_id')
    amount_hundredths = _clean_positive_int(amount_hundredths, 'amount_hundredths')
    offline_reference = _clean_text(offline_reference, 'offline_reference', 160)
    reason = _clean_text(reason, 'reason', 255)
    client_request_id = _clean_text(client_request_id, 'client_request_id', 64)

    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order:
        raise GiftLiabilityNotFound('订单不存在')
    current = require_gift_liability_staff(actor)
    fingerprint = _register_fingerprint(order.pk, provider_account_id, amount_hundredths,
                                        offline_reference, reason)
    saved = OrderGiftLiability.objects.filter(order=order, client_request_id=client_request_id).first()
    if saved:
        if (saved.request_fingerprint, saved.requested_by_id, saved.requester_business_cycle) != (
                fingerprint, current.pk, current.business_cycle):
            raise GiftLiabilityConflict('操作编号已用于其他赠单承担登记')
        return saved
    if (order.is_gift_snapshot or order.in_service_at is not None
            or order.status not in (Order.Status.PENDING, Order.Status.GRABBED)
            or order.payment_status == Order.PaymentStatus.REFUNDED):
        raise GiftLiabilityConflict('赠单须在履约前登记责任人和承担额')
    provider = _active_provider(provider_account_id)
    if not provider:
        raise GiftLiabilityConflict('责任陪玩账号无效或不能接单')
    if OrderGiftLiability.objects.filter(
            order=order, status__in=[OrderGiftLiability.Status.PENDING,
                                     OrderGiftLiability.Status.APPROVED]).exists():
        raise GiftLiabilityConflict('该订单已有未结清的赠单承担登记')
    row = OrderGiftLiability.objects.create(
        order=order, provider_account=provider, provider_business_cycle=provider.business_cycle,
        amount_hundredths=amount_hundredths, offline_reference=offline_reference, reason=reason,
        request_fingerprint=fingerprint, requested_by=current,
        requester_business_cycle=current.business_cycle, client_request_id=client_request_id,
        status=OrderGiftLiability.Status.PENDING)
    _record_event(row, kind=OrderGiftLiabilityEvent.Kind.REGISTERED, actor=current,
                  client_request_id=client_request_id, fingerprint=fingerprint,
                  detail={'amount_hundredths': amount_hundredths, 'provider_account_id': provider.pk,
                          'offline_reference': offline_reference, 'reason': reason})
    _audit(current, row, 'register', client_request_id=client_request_id,
           amount_hundredths=amount_hundredths, provider_account_id=provider.pk)
    return row


def _review_replay(row, current, *, decision, reason, client_request_id):
    if current.pk == row.requested_by_id:
        raise GiftLiabilityForbidden('发起人不能审批本人登记的赠单承担')
    decision_fp = _decision_fingerprint(row.pk, decision, reason)
    if (row.reviewer_id == current.pk and row.decision_request_id == client_request_id
            and row.decision_reason == reason):
        if decision == 'APPROVE':
            expected_kind = (OrderGiftLiabilityEvent.Kind.APPROVED
                             if row.status == OrderGiftLiability.Status.APPROVED
                             else OrderGiftLiabilityEvent.Kind.RELEASED
                             if row.status == OrderGiftLiability.Status.RELEASED else None)
        else:
            expected_kind = (OrderGiftLiabilityEvent.Kind.REJECTED
                             if row.status == OrderGiftLiability.Status.REJECTED else None)
        if expected_kind and row.events.filter(
                kind=expected_kind, client_request_id=client_request_id,
                request_fingerprint=decision_fp, actor_id=current.pk).exists():
            return row
    raise GiftLiabilityConflict('该赠单承担登记已处理，请查看审批记录')


@transaction.atomic
def review_gift_liability(*, actor, liability_id, decision, reason, client_request_id):
    """Approve or reject a pending gift liability; reviewers cannot approve their own registration."""
    require_gift_liability_staff(actor)
    if decision not in ('APPROVE', 'REJECT'):
        raise GiftLiabilityInvalid('决策只能是 APPROVE 或 REJECT')
    reason = _clean_text(reason, 'reason', 255)
    client_request_id = _clean_text(client_request_id, 'client_request_id', 64)
    liability_id = _clean_positive_int(liability_id, 'liability_id')
    order_id = OrderGiftLiability.objects.filter(pk=liability_id).values_list('order_id', flat=True).first()
    if not order_id:
        raise GiftLiabilityNotFound('赠单承担登记不存在')
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    row = OrderGiftLiability.objects.select_for_update().filter(pk=liability_id, order=order).first()
    if not row:
        raise GiftLiabilityNotFound('赠单承担登记不存在')
    current = require_gift_liability_staff(actor)
    if current.pk == row.requested_by_id:
        raise GiftLiabilityForbidden('发起人不能审批本人登记的赠单承担')
    if row.status != OrderGiftLiability.Status.PENDING:
        return _review_replay(row, current, decision=decision, reason=reason,
                              client_request_id=client_request_id)
    if OrderGiftLiability.objects.filter(
            reviewer=current, decision_request_id=client_request_id).exclude(pk=row.pk).exists():
        raise GiftLiabilityConflict('操作编号已用于其他赠单审批')
    now = timezone.now()
    decision_fp = _decision_fingerprint(row.pk, decision, reason)
    if decision == 'REJECT':
        row.status = OrderGiftLiability.Status.REJECTED
        row.reviewer = current
        row.reviewer_business_cycle = current.business_cycle
        row.decision_request_id = client_request_id
        row.decision_reason = reason
        row.decided_at = now
        _save_decision(row, ['status', 'reviewer', 'reviewer_business_cycle', 'decision_request_id',
                             'decision_reason', 'decided_at'])
        _record_event(row, kind=OrderGiftLiabilityEvent.Kind.REJECTED, actor=current,
                      client_request_id=client_request_id, fingerprint=decision_fp,
                      detail={'decision': 'REJECT', 'reason': reason, 'amount_hundredths': row.amount_hundredths})
        _audit(current, row, 'reject', client_request_id=client_request_id, reason=reason)
        return row
    if order.status == Order.Status.CANCELLED and not _has_performed(order, row.provider_account_id):
        release_reason = '订单已取消/超时，未接单不扣人'
        row.status = OrderGiftLiability.Status.RELEASED
        row.reviewer = current
        row.reviewer_business_cycle = current.business_cycle
        row.decision_request_id = client_request_id
        row.decision_reason = reason
        row.decided_at = now
        row.release_reason = release_reason
        row.released_at = now
        _save_decision(row, ['status', 'reviewer', 'reviewer_business_cycle', 'decision_request_id',
                             'decision_reason', 'decided_at', 'release_reason', 'released_at'])
        _record_event(row, kind=OrderGiftLiabilityEvent.Kind.RELEASED, actor=current,
                      client_request_id=client_request_id, fingerprint=decision_fp,
                      detail={'decision': 'APPROVE', 'release_reason': release_reason,
                              'order_status': order.status, 'amount_hundredths': row.amount_hundredths})
        _audit(current, row, 'auto_release', client_request_id=client_request_id, reason=release_reason,
               order_status=order.status)
        return row
    if not _active_provider(row.provider_account_id, business_cycle=row.provider_business_cycle):
        raise GiftLiabilityConflict('责任陪玩或业务周期已变化，须重新登记')
    row.status = OrderGiftLiability.Status.APPROVED
    row.reviewer = current
    row.reviewer_business_cycle = current.business_cycle
    row.decision_request_id = client_request_id
    row.decision_reason = reason
    row.decided_at = now
    _save_decision(row, ['status', 'reviewer', 'reviewer_business_cycle', 'decision_request_id',
                         'decision_reason', 'decided_at'])
    _record_event(row, kind=OrderGiftLiabilityEvent.Kind.APPROVED, actor=current,
                  client_request_id=client_request_id, fingerprint=decision_fp,
                  detail={'decision': 'APPROVE', 'reason': reason, 'amount_hundredths': row.amount_hundredths})
    _audit(current, row, 'approve', client_request_id=client_request_id, reason=reason,
           amount_hundredths=row.amount_hundredths)
    return row


def _has_performed(order, provider_account_id):
    return bool(
        order.in_service_at is not None
        and order.status in (Order.Status.GRABBED, Order.Status.IN_SERVICE, Order.Status.COMPLETED,
                             Order.Status.CANCELLED)
        and order.work_stints.filter(account_id=provider_account_id, started_at__isnull=False).exists())


def _release_unperformed(row, order, current, *, client_request_id, reason, detail):
    now = timezone.now()
    fingerprint = _charge_fingerprint(row.pk, OrderGiftLiabilityEvent.Kind.RELEASED,
                                      client_request_id, row.amount_hundredths)
    previous = row.status
    row.status = OrderGiftLiability.Status.RELEASED
    row.release_reason = reason
    row.released_at = now
    row.save(update_fields=['status', 'release_reason', 'released_at'])
    _record_event(row, kind=OrderGiftLiabilityEvent.Kind.RELEASED, actor=current,
                  client_request_id=client_request_id, fingerprint=fingerprint,
                  detail={'release_reason': reason, 'previous_status': previous,
                          'order_status': order.status, **detail})
    _audit(current, row, 'auto_release', client_request_id=client_request_id, reason=reason,
           order_status=order.status)
    return {'liability': row, 'replayed': False, 'charged': False, 'shortfall': None}


@transaction.atomic
def charge_gift_liability(*, actor, liability_id, client_request_id):
    """Charge an approved gift liability only after the responsible provider actually performed."""
    require_gift_liability_staff(actor)
    client_request_id = _clean_text(client_request_id, 'client_request_id', 64)
    liability_id = _clean_positive_int(liability_id, 'liability_id')
    order_id = OrderGiftLiability.objects.filter(pk=liability_id).values_list('order_id', flat=True).first()
    if not order_id:
        raise GiftLiabilityNotFound('赠单承担登记不存在')
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    lock_order_money()
    row = OrderGiftLiability.objects.select_for_update().filter(pk=liability_id, order=order).first()
    if not row:
        raise GiftLiabilityNotFound('赠单承担登记不存在')
    current = require_gift_liability_staff(actor)
    if row.status == OrderGiftLiability.Status.CHARGED:
        return {'liability': row, 'replayed': True, 'charged': True, 'shortfall': None}
    if row.status == OrderGiftLiability.Status.RELEASED:
        raise GiftLiabilityConflict('该赠单承担登记已释放，不再扣收')
    if row.status == OrderGiftLiability.Status.PENDING:
        raise GiftLiabilityConflict('赠单承担登记尚未审批，不能扣收')
    if row.status == OrderGiftLiability.Status.REJECTED:
        raise GiftLiabilityConflict('赠单承担登记已驳回，不能扣收')
    if not _active_provider(row.provider_account_id, business_cycle=row.provider_business_cycle):
        raise GiftLiabilityConflict('责任陪玩或业务周期已变化，须核对后重新登记')
    if not _has_performed(order, row.provider_account_id):
        if order.status == Order.Status.CANCELLED:
            return _release_unperformed(row, order, current, client_request_id=client_request_id,
                                         reason='未接单/超时取消不扣人', detail={})
        if order.status in (Order.Status.PENDING, Order.Status.GRABBED, Order.Status.IN_SERVICE):
            raise GiftLiabilityNotPerformed()
        return _release_unperformed(row, order, current, client_request_id=client_request_id,
                                     reason='责任陪玩未实际履约，不扣人', detail={})
    try:
        wallet = get_wallet(account_id=row.provider_account_id, for_update=True,
                            create=False, bind_missing=False)
    except WalletAddressingError as exc:
        raise GiftLiabilityConflict('责任陪玩钱包归属待核对') from exc
    if not wallet or wallet.account_id != row.provider_account_id or not wallet.is_active:
        raise GiftLiabilityConflict('责任陪玩钱包无效或不属于本店该账号')
    try:
        amount_in_wallet_units = convert_coin_units(
            row.amount_hundredths, COIN_HUNDREDTHS, wallet.coin_units_per_coin)
    except ValueError as exc:
        raise GiftLiabilityConflict('责任陪玩钱包无法精确扣收该笔承担额') from exc
    if wallet.balance < amount_in_wallet_units:
        shortfall_fp = _charge_fingerprint(row.pk, OrderGiftLiabilityEvent.Kind.SHORTFALL,
                                           client_request_id, row.amount_hundredths)
        event = row.events.filter(kind=OrderGiftLiabilityEvent.Kind.SHORTFALL,
                                  client_request_id=client_request_id).first()
        if not event:
            event = _record_event(
                row, kind=OrderGiftLiabilityEvent.Kind.SHORTFALL, actor=current,
                client_request_id=client_request_id, fingerprint=shortfall_fp,
                detail={'amount_hundredths': row.amount_hundredths,
                        'required': amount_in_wallet_units, 'available': wallet.balance,
                        'coin_units_per_coin': wallet.coin_units_per_coin})
            _audit(current, row, 'shortfall', client_request_id=client_request_id,
                   required=amount_in_wallet_units, available=wallet.balance)
        return {'liability': row, 'replayed': False, 'charged': False,
                'shortfall': {'required': amount_in_wallet_units, 'available': wallet.balance,
                              'amount_hundredths': row.amount_hundredths,
                              'coin_units_per_coin': wallet.coin_units_per_coin,
                              'event_id': event.pk}}
    before = wallet.balance
    wallet.balance -= amount_in_wallet_units
    wallet.save(update_fields=['balance'])
    tx = Transaction.objects.create(
        wallet=wallet, order=order, tx_type=Transaction.TxType.ADJUST, amount=-amount_in_wallet_units,
        coin_units_per_coin=wallet.coin_units_per_coin, balance_before=before, balance_after=wallet.balance,
        status=Transaction.Status.SUCCESS, operator_account=current, remark='赠单承担扣收')
    now = timezone.now()
    row.status = OrderGiftLiability.Status.CHARGED
    row.charge_transaction = tx
    row.charged_at = now
    row.save(update_fields=['status', 'charge_transaction', 'charged_at'])
    charge_fp = _charge_fingerprint(row.pk, OrderGiftLiabilityEvent.Kind.CHARGED,
                                    client_request_id, row.amount_hundredths)
    _record_event(row, kind=OrderGiftLiabilityEvent.Kind.CHARGED, actor=current,
                  client_request_id=client_request_id, fingerprint=charge_fp,
                  detail={'amount_hundredths': row.amount_hundredths,
                          'wallet_units': amount_in_wallet_units, 'transaction_id': tx.pk,
                          'balance_before': before, 'balance_after': wallet.balance,
                          'coin_units_per_coin': wallet.coin_units_per_coin})
    _audit(current, row, 'charge', client_request_id=client_request_id,
           amount_hundredths=row.amount_hundredths, transaction_id=tx.pk,
           operator_business_cycle=row.reviewer_business_cycle)
    from wallet.notifier import notify_wallet_update
    transaction.on_commit(lambda: notify_wallet_update(wallet))
    return {'liability': row, 'replayed': False, 'charged': True, 'shortfall': None}


@transaction.atomic
def release_gift_liability(*, actor, liability_id, release_reason, client_request_id):
    """Release a pending or approved gift liability without charging the provider."""
    require_gift_liability_staff(actor)
    release_reason = _clean_text(release_reason, 'release_reason', 255)
    client_request_id = _clean_text(client_request_id, 'client_request_id', 64)
    liability_id = _clean_positive_int(liability_id, 'liability_id')
    order_id = OrderGiftLiability.objects.filter(pk=liability_id).values_list('order_id', flat=True).first()
    if not order_id:
        raise GiftLiabilityNotFound('赠单承担登记不存在')
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    row = OrderGiftLiability.objects.select_for_update().filter(pk=liability_id, order=order).first()
    if not row:
        raise GiftLiabilityNotFound('赠单承担登记不存在')
    current = require_gift_liability_staff(actor)
    if row.status == OrderGiftLiability.Status.RELEASED:
        fingerprint = _release_fingerprint(row.pk, release_reason)
        if row.events.filter(kind=OrderGiftLiabilityEvent.Kind.RELEASED,
                             client_request_id=client_request_id,
                             request_fingerprint=fingerprint, actor_id=current.pk).exists():
            return row
        raise GiftLiabilityConflict('该赠单承担登记已释放')
    if row.status == OrderGiftLiability.Status.CHARGED:
        raise GiftLiabilityConflict('赠单承担已扣收，只能按补偿或退款前向处理')
    if row.status == OrderGiftLiability.Status.REJECTED:
        raise GiftLiabilityConflict('该赠单承担登记已驳回，不能释放')
    previous = row.status
    now = timezone.now()
    row.status = OrderGiftLiability.Status.RELEASED
    row.release_reason = release_reason
    row.released_at = now
    row.save(update_fields=['status', 'release_reason', 'released_at'])
    _record_event(row, kind=OrderGiftLiabilityEvent.Kind.RELEASED, actor=current,
                  client_request_id=client_request_id,
                  fingerprint=_release_fingerprint(row.pk, release_reason),
                  detail={'release_reason': release_reason, 'previous_status': previous,
                          'order_status': order.status})
    _audit(current, row, 'release', client_request_id=client_request_id, reason=release_reason,
           previous_status=previous)
    return row


def serialize_event(event):
    return {
        'id': event.pk,
        'kind': event.kind,
        'actor_id': event.actor_id,
        'actor_business_cycle': event.actor_business_cycle,
        'client_request_id': event.client_request_id,
        'request_fingerprint': event.request_fingerprint,
        'detail': event.detail,
        'created_at': _dt(event.created_at),
    }


def serialize_liability(row):
    return {
        'id': row.pk,
        'order_id': row.order_id,
        'provider_account_id': row.provider_account_id,
        'provider_business_cycle': row.provider_business_cycle,
        'amount_hundredths': row.amount_hundredths,
        'offline_reference': row.offline_reference,
        'reason': row.reason,
        'request_fingerprint': row.request_fingerprint,
        'requested_by_id': row.requested_by_id,
        'requester_business_cycle': row.requester_business_cycle,
        'client_request_id': row.client_request_id,
        'status': row.status,
        'reviewer_id': row.reviewer_id,
        'reviewer_business_cycle': row.reviewer_business_cycle,
        'decision_request_id': row.decision_request_id,
        'decision_reason': row.decision_reason,
        'decided_at': _dt(row.decided_at),
        'charge_transaction_id': row.charge_transaction_id,
        'charged_at': _dt(row.charged_at),
        'release_reason': row.release_reason,
        'released_at': _dt(row.released_at),
        'created_at': _dt(row.created_at),
    }


def serialize_detail(row):
    events = list(row.events.order_by('-created_at', '-pk'))
    shortfalls = [event for event in events if event.kind == OrderGiftLiabilityEvent.Kind.SHORTFALL]
    latest_shortfall = shortfalls[0] if shortfalls else None
    data = serialize_liability(row)
    data.update(
        events=[serialize_event(event) for event in events],
        pending_shortfall=bool(row.status == OrderGiftLiability.Status.APPROVED and latest_shortfall),
        latest_shortfall=serialize_event(latest_shortfall) if latest_shortfall else None,
    )
    return data
