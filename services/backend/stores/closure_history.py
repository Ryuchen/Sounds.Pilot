"""SA02 closed-store read-only history: window, scoped readers and tokens.

All readers return explicit field whitelists.  Owner self-service rows are
filtered by the authenticated account id only; grant records use the grant's
target account id and type.  No reader writes or deletes business ledger rows.
"""
from __future__ import annotations

import hmac
import re
from collections.abc import Mapping
from datetime import timedelta

from django.db import IntegrityError, transaction as control_transaction
from django.db.models import Q

from club_accounts.models import ClubAccount
from club_accounts.tokens import ACCOUNT_TOKEN_KIND, _sms_phone_proof
from common.canonical_json import digest
from rest_framework_simplejwt.tokens import AccessToken

from .closure import ClosureError, _request_id, _sample_clock
from .closure_finalize import SELF_SERVICE_WINDOW_DAYS, self_service_expires_at
from .context import current_database, current_store, store_context
from .models import (
    PlatformAuditEvent, Store, StoreClosureDisposalApproval,
    StoreClosureFinalization, StoreClosureHistoryAccessGrant,
)
from .platform_permissions import platform_may

REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}')
SHA256 = re.compile(r'[0-9a-f]{64}')
DEFAULT_GRANT_HOURS = 24
MAX_GRANT_HOURS = 72
HISTORY_TOKEN_HOURS = 2
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 50

BOSS_TX_TYPES = (
    'TOPUP', 'GIFT', 'PAY', 'REFUND', 'REWARD', 'DEPOSIT', 'ADJUST', 'PASS_PURCHASE',
    'CLOSURE_FREEZE', 'CLOSURE_PAYMENT', 'CLOSURE_RELEASE', 'CLOSURE_TAIL',
)
PROVIDER_TX_TYPES = (
    'INCOME', 'WITHDRAW', 'WITHDRAW_TAIL', 'EARNINGS_FREEZE', 'EARNINGS_RELEASE',
    'PENALTY', 'REWARD', 'DEPOSIT', 'ADJUST',
)
GRANT_KINDS = ('POST_WINDOW_QUERY',)
GRANT_RECORD_KINDS = ('transactions', 'orders', 'cards', 'withdrawals')


def _text(value, label, *, maximum=500):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > maximum:
        raise ClosureError(f'请填写 {maximum} 字以内的{label}')
    return value.strip()


def _integer(value, label, *, minimum=1, maximum=2 ** 63 - 1):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ClosureError(f'{label}无效')
    return value


def _proof(value):
    if not isinstance(value, str) or not SHA256.fullmatch(value.strip().lower()):
        raise ClosureError('proof_sha256 必须为有效的 SHA256')
    return value.strip().lower()


def _fingerprint(store_id, actor_id, operation, values):
    return digest({
        'store_id': store_id, 'actor_id': str(actor_id), 'operation': operation,
        'values': values,
    }, ascii_safe=False)


def _page_params(query_params):
    def positive(name, default, maximum=None):
        raw = query_params.get(name)
        if raw is None or raw == '':
            return default
        if isinstance(raw, str) and raw.isascii() and raw.isdigit():
            value = int(raw)
        else:
            value = 0
        if value < 1 or (maximum is not None and value > maximum):
            raise ClosureError(f'{name} 参数无效')
        return value

    return positive('page', 1), positive('page_size', DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE)


def _page(queryset, params):
    page, page_size = _page_params(params)
    total = queryset.count()
    offset = (page - 1) * page_size
    rows = list(queryset[offset:offset + page_size])
    return rows, {'page': page, 'page_size': page_size, 'total': total}


def _iso(value):
    return value.isoformat() if value is not None else None


def read_closure_window(store, *, now=None):
    finalization = StoreClosureFinalization.objects.filter(store=store).first()
    if finalization is None:
        raise ClosureError('门店尚未完成最终结清停用，无闭店历史查询', 409, 'CLOSURE_NOT_FINALIZED')
    if now is None:
        now = _sample_clock().instant
    expires_at = self_service_expires_at(finalization.finalized_at)
    return finalization, expires_at, now


def assert_self_service_window(finalization, now):
    expires_at = self_service_expires_at(finalization.finalized_at)
    if now >= expires_at:
        raise ClosureError('闭店历史本人自助查询期限已届满，请向平台申请核验后查阅', 410,
                           'CLOSURE_HISTORY_WINDOW_EXPIRED')
    return expires_at


def issue_closure_history_token(account, expires_at, *, auth_method='password_sms',
                                otp_credential=None):
    """Issue an access token restricted to /api/closure-history/ reads."""
    store = current_store()
    if (store is None or account._state.db != current_database()
            or account.account_type not in (
                ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER,
            )
            or not account.license_membership_active):
        raise ClosureError('业务账户不属于当前门店', 401, 'CLOSURE_HISTORY_AUTH_FAILED')
    now = _sample_clock().instant
    token_expires_at = min(now + timedelta(hours=HISTORY_TOKEN_HOURS), expires_at)
    if token_expires_at <= now:
        raise ClosureError('闭店历史本人自助查询期限已届满', 410, 'CLOSURE_HISTORY_WINDOW_EXPIRED')
    if auth_method == 'password_sms':
        if not account.is_phone_verified or not account.phone:
            raise ClosureError('请完成账号密码与短信验证', 401, 'CLOSURE_HISTORY_AUTH_FAILED')
    elif auth_method == 'password_otp':
        if otp_credential is None:
            raise ClosureError('请完成验证器动态验证码验证', 401, 'CLOSURE_HISTORY_AUTH_FAILED')
    else:
        raise ClosureError('登录方式无效', 401, 'CLOSURE_HISTORY_AUTH_FAILED')
    token = AccessToken()
    token['token_kind'] = ACCOUNT_TOKEN_KIND
    token['account_id'] = account.pk
    token['account_type'] = account.account_type
    token['business_cycle'] = account.business_cycle
    if account.account_type == ClubAccount.AccountType.BOSS:
        token['boss_session_generation'] = account.boss_session_generation
    token['store_slug'] = store.slug
    token['auth_method'] = auth_method
    if auth_method == 'password_sms':
        token['sms_phone_proof'] = _sms_phone_proof(account.phone)
    else:
        token['otp_verified'] = True
        token['otp_version'] = str(otp_credential.version)
    token['closure_history_only'] = True
    token['exp'] = int(token_expires_at.timestamp())
    return str(token), token_expires_at


def _wallet_tx_types(account_type):
    if account_type == ClubAccount.AccountType.BOSS:
        return BOSS_TX_TYPES
    if account_type == ClubAccount.AccountType.PROVIDER:
        return PROVIDER_TX_TYPES
    return ()


def _tx_row(tx):
    return {
        'id': tx.pk,
        'tx_type': tx.tx_type,
        'amount': tx.amount,
        'coin_units_per_coin': tx.coin_units_per_coin,
        'balance_before': tx.balance_before,
        'balance_after': tx.balance_after,
        'status': tx.status,
        'created_at': tx.created_at.isoformat(),
    }


def read_transactions(account_id, account_type, params):
    from wallet.models import Transaction, Wallet

    types = _wallet_tx_types(account_type)
    if not types:
        return [], {'page': 1, 'page_size': DEFAULT_PAGE_SIZE, 'total': 0}
    wallet = Wallet.objects.filter(account_id=account_id).only('pk').first()
    if wallet is None:
        page, page_size = _page_params(params)
        return [], {'page': page, 'page_size': page_size, 'total': 0}
    rows = Transaction.objects.filter(
        wallet_id=wallet.pk, tx_type__in=types,
    ).order_by('-created_at', '-pk')
    rows, meta = _page(rows, params)
    return [_tx_row(row) for row in rows], meta


def _owner_order_row(order):
    return {
        'order_no': order.order_no,
        'status': order.status,
        'payment_status': order.payment_status,
        'amount': order.amount,
        'service_name_snapshot': order.service_name_snapshot,
        'created_at': order.created_at.isoformat(),
        'completed_at': _iso(order.completed_at),
    }


def _provider_order_row(assignment):
    order = assignment.order
    return {
        'order_no': order.order_no,
        'status': order.status,
        'payment_status': order.payment_status,
        'service_name_snapshot': order.service_name_snapshot,
        'provider_name_snapshot': assignment.provider_name_snapshot,
        'settlement_base': assignment.settlement_base,
        'provider_income': assignment.provider_income,
        'settled_at': _iso(assignment.settled_at),
        'created_at': order.created_at.isoformat(),
        'completed_at': _iso(order.completed_at),
    }


def read_orders(account_id, account_type, params):
    from orders.models import Order, OrderProvider

    if account_type == ClubAccount.AccountType.BOSS:
        rows = Order.objects.filter(customer_account_id=account_id).order_by('-created_at', '-pk')
        rows, meta = _page(rows, params)
        return [_owner_order_row(row) for row in rows], meta
    if account_type == ClubAccount.AccountType.PROVIDER:
        rows = OrderProvider.objects.filter(
            provider_account_id=account_id,
        ).select_related('order').order_by('-order__created_at', '-pk')
        rows, meta = _page(rows, params)
        return [_provider_order_row(row) for row in rows], meta
    return [], {'page': 1, 'page_size': DEFAULT_PAGE_SIZE, 'total': 0}


def read_cards(account_id, account_type, params):
    from django.db.models import Prefetch
    from wallet.models import BossCard, StoreCardReceipt, StoreCardRefundCase

    if account_type != ClubAccount.AccountType.BOSS:
        raise ClosureError('仅老板本人可查询店存卡历史', 403, 'CLOSURE_HISTORY_ROLE_FORBIDDEN')
    rows = BossCard.objects.filter(boss_id=account_id).prefetch_related(
        Prefetch('receipts', queryset=StoreCardReceipt.objects.order_by('pk')),
        Prefetch('refund_cases', queryset=StoreCardRefundCase.objects.order_by('pk')),
    ).order_by('pk')
    rows, meta = _page(rows, params)
    cards = []
    for card in rows:
        receipts = card.receipts.all()
        cases = card.refund_cases.all()
        cards.append({
            'card_id': card.pk,
            'status': card.status,
            'principal_hundredths': card.principal_hundredths,
            'principal_coins': card.principal_hundredths // 100,
            'tier_id': card.product_id,
            'opening_version': card.opening_version,
            'opening_price_rate': card.opening_price_rate,
            'eligible_service_ids': card.opening_service_ids,
            'opening_perks': card.opening_perks,
            'receipts': [
                {'kind': row.kind, 'paid_fen': row.paid_fen,
                 'recorded_at': row.recorded_at.isoformat()}
                for row in receipts
            ],
            'refund_cases': [
                {
                    'case_id': str(row.pk), 'status': row.status,
                    'principal_hundredths': row.principal_hundredths,
                    'refund_fen': row.refund_fen, 'fee_fen': row.fee_fen,
                    'refund_paid_fen': row.refund_paid_fen,
                    'refund_occurred_at': _iso(row.refund_occurred_at),
                    'paid_at': _iso(row.paid_at),
                }
                for row in cases
            ],
        })
    return cards, meta


def read_withdrawals(account_id, account_type, params):
    from wallet.models import WithdrawRequest

    rows = WithdrawRequest.objects.filter(account_id=account_id).order_by('-created_at', '-pk')
    rows, meta = _page(rows, params)
    return [
        {
            'id': row.pk,
            'amount': row.amount,
            'tax_amount': row.tax_amount,
            'actual_amount': row.actual_amount,
            'coin_units_per_coin': row.coin_units_per_coin,
            'status': row.status,
            'payee_method': row.payee_method,
            'created_at': row.created_at.isoformat(),
            'payout_recorded_at': _iso(row.payout_recorded_at),
            'paid_at': _iso(row.paid_at),
        }
        for row in rows
    ], meta


def staff_store_orders(account_id, params):
    from orders.models import Order

    rows = Order.objects.all()
    if account_id is not None:
        rows = rows.filter(
            Q(customer_account_id=account_id) | Q(providers__provider_account_id=account_id),
        ).distinct()
    rows = rows.prefetch_related('providers').order_by('-created_at', '-pk')
    rows, meta = _page(rows, params)
    items = []
    for order in rows:
        items.append({
            'order_no': order.order_no,
            'status': order.status,
            'payment_status': order.payment_status,
            'amount': order.amount,
            'service_name_snapshot': order.service_name_snapshot,
            'created_at': order.created_at.isoformat(),
            'completed_at': _iso(order.completed_at),
            'providers': [
                {
                    'provider_account_id': assignment.provider_account_id,
                    'provider_name_snapshot': assignment.provider_name_snapshot,
                    'settled_at': _iso(assignment.settled_at),
                }
                for assignment in order.providers.all()
            ],
        })
    return items, meta


def staff_store_transactions(account_id, params):
    from wallet.models import Transaction, Wallet

    rows = Transaction.objects.all()
    if account_id is not None:
        wallet = Wallet.objects.filter(account_id=account_id).only('pk').first()
        if wallet is None:
            page, page_size = _page_params(params)
            return [], {'page': page, 'page_size': page_size, 'total': 0}
        rows = rows.filter(wallet_id=wallet.pk)
    rows = rows.order_by('-created_at', '-pk')
    rows, meta = _page(rows, params)
    return [_tx_row(row) for row in rows], meta


def grant_summary(grant, *, replayed=None):
    data = {
        'id': str(grant.pk),
        'grant_kind': grant.grant_kind,
        'target_account_id': grant.target_account_id,
        'target_account_type': grant.target_account_type,
        'reason': grant.reason,
        'identity_verified_note': grant.identity_verified_note,
        'expires_at': grant.expires_at.isoformat(),
        'created_by': {
            'id': str(grant.created_by_id),
            'username': grant.created_by.username,
            'nickname': grant.created_by.nickname,
        },
        'client_request_id': grant.client_request_id,
        'created_at': grant.created_at.isoformat(),
    }
    if replayed is not None:
        data['replayed'] = replayed
    return data


def create_grant(actor, store, data):
    required = {'target_account_id', 'reason', 'identity_verified_note', 'client_request_id'}
    allowed = required | {'expires_in_hours'}
    if not isinstance(data, Mapping) or not required.issubset(data) or set(data) - allowed:
        raise ClosureError('请填写目标账号、原因、身份核验说明和请求编号')
    target_account_id = _integer(data['target_account_id'], 'target_account_id')
    reason = _text(data['reason'], '授权原因', maximum=500)
    identity_note = _text(data['identity_verified_note'], '身份核验说明', maximum=500)
    request_id = _request_id(data['client_request_id'])
    hours = data.get('expires_in_hours', DEFAULT_GRANT_HOURS)
    hours = _integer(hours, 'expires_in_hours', minimum=1, maximum=MAX_GRANT_HOURS)
    fingerprint = _fingerprint(store.pk, actor.pk, 'GRANT_CREATED', {
        'target_account_id': target_account_id, 'reason': reason,
        'identity_verified_note': identity_note, 'expires_in_hours': hours,
    })
    try:
        with control_transaction.atomic(using='default'):
            live_store = Store.objects.select_for_update().filter(pk=store.pk).first()
            if live_store is None:
                raise ClosureError('门店不存在', 404, 'STORE_NOT_FOUND')
            if not platform_may(actor, 'closure:manage', store_slug=live_store.slug):
                raise ClosureError('缺少该门店的闭店平台权限', 403, 'PLATFORM_FORBIDDEN')
            existing = StoreClosureHistoryAccessGrant.objects.select_for_update().filter(
                client_request_id=request_id,
            ).first()
            if existing is not None:
                if (existing.store_id != live_store.pk or existing.created_by_id != actor.pk
                        or not hmac.compare_digest(existing.request_fingerprint, fingerprint)):
                    raise ClosureError('请求编号已用于其他闭店历史授权内容', 409, 'REQUEST_ID_CONFLICT')
                return grant_summary(existing, replayed=True), False
            finalization = StoreClosureFinalization.objects.filter(store=live_store).first()
            if finalization is None:
                raise ClosureError('门店尚未完成最终结清停用，不能授权查阅', 409, 'CLOSURE_NOT_FINALIZED')
            with store_context(live_store):
                target = ClubAccount.objects.filter(
                    pk=target_account_id,
                    account_type__in=(ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER),
                ).only('pk', 'account_type').first()
            if target is None:
                raise ClosureError('目标账号在本店不存在或不是老板/陪玩', 404,
                                   'CLOSURE_HISTORY_TARGET_NOT_FOUND')
            clock = _sample_clock()
            expires_at = clock.instant + timedelta(hours=hours)
            grant = StoreClosureHistoryAccessGrant.objects.create(
                store=live_store, grant_kind='POST_WINDOW_QUERY',
                target_account_id=target.pk, target_account_type=target.account_type,
                reason=reason, identity_verified_note=identity_note, expires_at=expires_at,
                created_by=actor, client_request_id=request_id,
                request_fingerprint=fingerprint,
            )
            PlatformAuditEvent.objects.create(
                account=actor, action='closure_history.grant_created',
                target_store_slug=live_store.slug,
                target_type='closure_history_grant', target_id=str(grant.pk),
                detail={
                    'target_account_id': target.pk,
                    'target_account_type': target.account_type,
                    'reason': reason, 'identity_verified_note': identity_note,
                    'expires_at': expires_at.isoformat(),
                    'client_request_id': request_id,
                    'clock_source': clock.source, 'clock_identity': clock.identity,
                },
            )
            return grant_summary(grant, replayed=False), True
    except IntegrityError as exc:
        raise ClosureError('闭店历史授权发生并发冲突，请用原请求编号核对', 409,
                           'CLOSURE_HISTORY_CONCURRENCY_CONFLICT') from exc


def list_grants(store, params):
    rows = StoreClosureHistoryAccessGrant.objects.filter(store=store).select_related(
        'created_by',
    ).order_by('-created_at', '-id')
    rows, meta = _page(rows, params)
    return [grant_summary(row) for row in rows], meta


def read_granted_records(grant, kind, params):
    now = _sample_clock().instant
    if now >= grant.expires_at:
        raise ClosureError('闭店历史查阅授权已过期，请重新申请核验', 403,
                           'CLOSURE_HISTORY_GRANT_EXPIRED')
    account_type = grant.target_account_type
    account_id = grant.target_account_id
    kinds = (kind,) if kind is not None else GRANT_RECORD_KINDS
    if kind is not None and kind not in GRANT_RECORD_KINDS:
        raise ClosureError('查询类别无效')
    data = {}
    for name in kinds:
        if name == 'transactions':
            items, meta = read_transactions(account_id, account_type, params)
        elif name == 'orders':
            items, meta = read_orders(account_id, account_type, params)
        elif name == 'cards':
            if account_type != ClubAccount.AccountType.BOSS:
                if kind is not None:
                    raise ClosureError('该账号不是老板，无店存卡历史', 403,
                                       'CLOSURE_HISTORY_ROLE_FORBIDDEN')
                data[name] = {'page': 1, 'page_size': DEFAULT_PAGE_SIZE, 'total': 0, 'items': []}
                continue
            items, meta = read_cards(account_id, account_type, params)
        else:
            items, meta = read_withdrawals(account_id, account_type, params)
        data[name] = {**meta, 'items': items}
    return data


def disposal_summary(approval, *, replayed=None):
    data = {
        'id': str(approval.pk),
        'reason': approval.reason,
        'approval_note': approval.approval_note,
        'proof_sha256': approval.proof_sha256,
        'no_open_disputes_confirmed': approval.no_open_disputes_confirmed,
        'retention_check_note': approval.retention_check_note,
        'finalized_at': approval.finalized_at.isoformat(),
        'approved_at': approval.approved_at.isoformat(),
        'created_by': {
            'id': str(approval.created_by_id),
            'username': approval.created_by.username,
            'nickname': approval.created_by.nickname,
        },
        'client_request_id': approval.client_request_id,
        'created_at': approval.created_at.isoformat(),
    }
    if replayed is not None:
        data['replayed'] = replayed
    return data


def create_disposal_approval(actor, store, data):
    fields = {
        'reason', 'approval_note', 'retention_check_note', 'proof_sha256',
        'no_open_disputes_confirmed', 'client_request_id',
    }
    if not isinstance(data, Mapping) or set(data) != fields:
        raise ClosureError('请严格填写到期处置审批原因、说明、保留义务核对、凭证和请求编号')
    reason = _text(data['reason'], '审批原因', maximum=500)
    approval_note = _text(data['approval_note'], '审批说明', maximum=1000)
    retention_note = _text(data['retention_check_note'], '保留义务核对说明', maximum=1000)
    proof = _proof(data['proof_sha256'])
    if data['no_open_disputes_confirmed'] is not True:
        raise ClosureError('须先核对并确认不存在未结争议', 409,
                           'CLOSURE_DISPOSAL_DISPUTES_UNCONFIRMED')
    request_id = _request_id(data['client_request_id'])
    fingerprint = _fingerprint(store.pk, actor.pk, 'DISPOSAL_APPROVED', {
        'reason': reason, 'approval_note': approval_note,
        'retention_check_note': retention_note, 'proof_sha256': proof,
    })
    try:
        with control_transaction.atomic(using='default'):
            live_store = Store.objects.select_for_update().filter(pk=store.pk).first()
            if live_store is None:
                raise ClosureError('门店不存在', 404, 'STORE_NOT_FOUND')
            if not platform_may(actor, 'closure:manage', store_slug=live_store.slug):
                raise ClosureError('缺少该门店的闭店平台权限', 403, 'PLATFORM_FORBIDDEN')
            existing = StoreClosureDisposalApproval.objects.select_for_update().filter(
                client_request_id=request_id,
            ).first()
            if existing is not None:
                if (existing.store_id != live_store.pk or existing.created_by_id != actor.pk
                        or not hmac.compare_digest(existing.request_fingerprint, fingerprint)):
                    raise ClosureError('请求编号已用于其他到期处置审批内容', 409, 'REQUEST_ID_CONFLICT')
                return disposal_summary(existing, replayed=True), False
            finalization = StoreClosureFinalization.objects.filter(store=live_store).first()
            if finalization is None:
                raise ClosureError('门店尚未完成最终结清停用', 409, 'CLOSURE_NOT_FINALIZED')
            prior = StoreClosureDisposalApproval.objects.filter(store=live_store).first()
            if prior is not None:
                raise ClosureError('本店已有到期处置审批记录', 409,
                                   'CLOSURE_DISPOSAL_ALREADY_APPROVED')
            clock = _sample_clock()
            window_start = finalization.finalized_at + timedelta(days=SELF_SERVICE_WINDOW_DAYS)
            if clock.instant < window_start:
                raise ClosureError('本人自助查询 90 天期限尚未届满，不能提前审批到期处置', 409,
                                   'CLOSURE_HISTORY_WINDOW_ACTIVE')
            approval = StoreClosureDisposalApproval.objects.create(
                store=live_store, reason=reason, approval_note=approval_note,
                proof_sha256=proof, no_open_disputes_confirmed=True,
                retention_check_note=retention_note,
                finalized_at=finalization.finalized_at, approved_at=clock.instant,
                created_by=actor, client_request_id=request_id,
                request_fingerprint=fingerprint,
            )
            # Evidence only: this approval never deletes business ledgers or vouchers.
            PlatformAuditEvent.objects.create(
                account=actor, action='closure_history.disposal_approved',
                target_store_slug=live_store.slug,
                target_type='closure_disposal_approval', target_id=str(approval.pk),
                detail={
                    'reason': reason, 'approval_note': approval_note,
                    'retention_check_note': retention_note, 'proof_sha256': proof,
                    'no_open_disputes_confirmed': True,
                    'finalized_at': finalization.finalized_at.isoformat(),
                    'approved_at': clock.instant.isoformat(),
                    'client_request_id': request_id,
                    'clock_source': clock.source, 'clock_identity': clock.identity,
                    'business_data_deleted': False,
                },
            )
            return disposal_summary(approval, replayed=False), True
    except IntegrityError as exc:
        raise ClosureError('到期处置审批发生并发冲突，请用原请求编号核对', 409,
                           'CLOSURE_DISPOSAL_CONCURRENCY_CONFLICT') from exc


def list_disposal_approvals(store, params):
    rows = StoreClosureDisposalApproval.objects.filter(store=store).select_related(
        'created_by',
    ).order_by('-approved_at', '-id')
    rows, meta = _page(rows, params)
    return [disposal_summary(row) for row in rows], meta


def overview(store):
    finalization, expires_at, now = read_closure_window(store)
    return {
        'store_slug': store.slug,
        'finalized_at': finalization.finalized_at.isoformat(),
        'self_service_expires_at': expires_at.isoformat(),
        'now': now.isoformat(),
        'within_self_service_window': now < expires_at,
        'snapshot_sha256': finalization.snapshot_sha256,
    }
