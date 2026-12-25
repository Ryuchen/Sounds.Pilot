"""SA02 closure disposal of non-principal assets and store-wide closeout attestations.

Gift and compensation balances are liquidated against their real funding lots
and wallet balance, with standard ledger rows. Member points reuse the same
``change_points`` component as boss retirement. A confirmation only proves the
store-wide category was empty at that moment; the scanners always re-read the
current books and re-block when anything new appears.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata
import uuid
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone as datetime_timezone

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from django.utils import timezone

from club_accounts.models import ClubAccount
from common.canonical_json import digest
from common.errors import DomainError
from engagement.models import MemberBenefitGrant, MemberProfile, PointFundingLot, PointLedger
from engagement.services import change_points
from stores.closure import ClosureError, _sample_clock, read_platform_closure
from stores.context import store_context
from stores.db import transaction
from stores.models import PlatformAuditEvent, Store
from stores.platform_permissions import platform_may

from .book_write_gate import WalletBookGateUnavailable, WalletBookWritePaused, admit_wallet_write
from .closure_asset_models import (
    StoreClosureAssetDisposal, StoreClosureBenefitGrantDisposal,
    StoreClosurePayrollConfirmation, StoreClosureRightsConfirmation,
    benefit_grant_fingerprint,
)
from .closure_returns import ClosureReturnError, mask_external_reference
from .models import (
    ClosureReturnCase, StoreCardRefundCase, Transaction, Wallet,
)
from .money import LEGACY_COIN_UNITS, coin_cash_parts, convert_coin_units

MAX_UNITS = 2147483647
MAX_FEN = 2 ** 63 - 1
REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}')
SHA256 = re.compile(r'[0-9a-f]{64}')
CASH_ONLY_FIELDS = ('amount_fen', 'external_reference', 'proof_sha256', 'occurred_at')
DISPOSE_FIELDS = {
    'account_id', 'business_cycle', 'gift_action', 'points_action', 'compensation_mode',
    'amount_fen', 'external_reference', 'proof_sha256', 'occurred_at', 'reason', 'client_request_id',
}


class ClosureAssetError(DomainError, ValueError):
    status = 400
    code = 'CLOSURE_ASSET_INVALID'


def _request_id(value):
    if not isinstance(value, str) or not REQUEST_ID.fullmatch(value.strip()):
        raise ClosureAssetError('client_request_id 无效')
    return value.strip()


def _integer(value, label, *, positive=False, maximum=MAX_UNITS):
    minimum = 1 if positive else 0
    if type(value) is not int or not minimum <= value <= maximum:
        raise ClosureAssetError(f'{label}无效')
    return value


def _reason(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 500:
        raise ClosureAssetError('请填写 500 字以内的原因')
    return value.strip()


def _proof(value):
    if not isinstance(value, str) or not SHA256.fullmatch(value.strip().lower()):
        raise ClosureAssetError('proof_sha256 必须为有效的 SHA256')
    return value.strip().lower()


def _fingerprint(store_id, actor_id, operation, values):
    return digest(
        {'store_id': store_id, 'actor_id': str(actor_id), 'operation': operation, 'values': values},
        ascii_safe=False,
    )


def _control_error(exc):
    return ClosureAssetError(str(exc), exc.status, exc.code)


def _revalidate_control(actor, store):
    current = Store.objects.filter(pk=store.pk, slug=store.slug, database_alias=store.database_alias).first()
    if current is None:
        raise ClosureAssetError('门店身份已变化', 409, 'STORE_IDENTITY_CONFLICT')
    if not platform_may(actor, 'closure:manage', store_slug=current.slug):
        raise ClosureAssetError('缺少该门店的闭店管理权限', 403, 'PLATFORM_FORBIDDEN')
    try:
        status = read_platform_closure(current)['status']
    except ClosureError as exc:
        raise _control_error(exc) from exc
    if status != 'SETTLEMENT_PENDING':
        raise ClosureAssetError('门店尚未进入待结清状态', 409, 'CLOSURE_NOT_SETTLEMENT_PENDING')


def _points_state(account):
    profile = MemberProfile.objects.filter(account=account).only('points_balance').first()
    if profile is None:
        return None
    latest = PointLedger.objects.filter(account=account).order_by('-id').only('balance_after').first()
    if latest is None:
        return 0 if profile.points_balance == 0 else None
    return profile.points_balance if latest.balance_after == profile.points_balance else None


def _confirmation_summary(row, kind):
    derived_proof_ref = f'closure-{kind}-proof:{row.pk}'
    return {
        'id': str(row.pk), 'client_request_id': row.client_request_id,
        'platform_actor_id': str(row.platform_actor_id),
        'confirmed_at': row.confirmed_at.isoformat(), 'reason': row.reason,
        'proof_sha256': row.proof_sha256, 'proof_ref': row.proof_ref or derived_proof_ref,
        'clock_source': row.clock_source, 'clock_identity': row.clock_identity,
        'created_at': row.created_at.isoformat(),
    }


def _grant_disposal_summary(row):
    return {
        'id': str(row.pk), 'grant_id': row.grant_id, 'account_id': row.account_id,
        'business_cycle': row.business_cycle, 'action': row.action,
        'grant_snapshot_sha256': row.grant_snapshot_sha256, 'proof_sha256': row.proof_sha256,
        'reason': row.reason, 'platform_actor_id': str(row.platform_actor_id),
        'client_request_id': row.client_request_id, 'created_at': row.created_at.isoformat(),
    }


def asset_disposal_overview(store, *, account_id=None):
    accounts = ClubAccount.objects.filter(account_type=ClubAccount.AccountType.BOSS).order_by('id')
    if account_id is not None:
        accounts = accounts.filter(pk=account_id)
    rows = []
    for account in accounts:
        wallet = Wallet.objects.filter(account=account).first()
        lots = list(PointFundingLot.objects.filter(account=account).order_by('id'))
        points = _points_state(account)
        units = wallet.coin_units_per_coin if wallet is not None else LEGACY_COIN_UNITS
        principal = gift = compensation = None
        matched = wallet is not None and not any(lot.coin_units_per_coin > units for lot in lots)
        if matched:
            try:
                total = 0
                gift_total = 0
                compensation_total = 0
                for lot in lots:
                    amount = convert_coin_units(lot.remaining, lot.coin_units_per_coin, units)
                    total += amount
                    if lot.kind == PointFundingLot.Kind.GIFT:
                        gift_total += amount
                    elif lot.kind == PointFundingLot.Kind.COMPENSATION:
                        compensation_total += amount
                    elif lot.kind == PointFundingLot.Kind.RECHARGE:
                        if lot.gift_remaining is None:
                            raise ValueError
                        gift_amount = convert_coin_units(lot.gift_remaining, lot.coin_units_per_coin, units)
                        gift_total += gift_amount
                matched = total == wallet.balance
                if matched:
                    gift = gift_total
                    compensation = compensation_total
                    principal = total - gift_total - compensation_total
            except ValueError:
                matched = False
        latest = StoreClosureAssetDisposal.objects.filter(
            account=account, business_cycle=account.business_cycle,
        ).order_by('-created_at', '-id').first()
        rows.append({
            'account_id': account.pk, 'business_cycle': account.business_cycle,
            'account_label': account.nickname or account.username,
            'wallet_units': wallet.balance if wallet is not None else None,
            'frozen_units': wallet.frozen_amount if wallet is not None else None,
            'coin_units_per_coin': units,
            'principal_units': principal, 'gift_units': gift,
            'compensation_units': compensation, 'points_hundredths': points,
            'wallet_lot_matched': matched,
            'needs_disposal': bool(
                (gift or 0) > 0 or (compensation or 0) > 0 or (points or 0) != 0
            ),
            'latest_disposal_id': str(latest.pk) if latest is not None else None,
        })
    payroll = StoreClosurePayrollConfirmation.objects.order_by('-confirmed_at', '-id').first()
    rights = StoreClosureRightsConfirmation.objects.order_by('-confirmed_at', '-id').first()
    return {
        'store_slug': store.slug,
        'guidance': '先处置赠送、赔付与积分，再办理充值本金返还；结清确认按当前账本实时复核。',
        'accounts': rows,
        'payroll_confirmation': (
            _confirmation_summary(payroll, 'payroll') if payroll is not None else None
        ),
        'rights_confirmation': (
            _confirmation_summary(rights, 'rights') if rights is not None else None
        ),
    }


def _load_prior(request_id, fingerprint, *, actor, lock=False):
    rows = StoreClosureAssetDisposal.objects
    if lock:
        rows = rows.select_for_update()
    prior = rows.filter(client_request_id=request_id).first()
    if prior is None:
        return None
    if (prior.platform_actor_id != actor.pk
            or not hmac.compare_digest(prior.request_fingerprint, fingerprint)):
        raise ClosureAssetError('请求编号已用于其他非本金处置内容', 409, 'REQUEST_ID_CONFLICT')
    if not isinstance(prior.response, dict) or not prior.response:
        raise ClosureAssetError('原处置回执待核对，请保留原请求编号', 503, 'CLOSURE_ASSET_HISTORY_INVALID')
    return {**prior.response, 'replayed': True}


@contextmanager
def _asset_mutation(actor, store, request_id, fingerprint):
    with store_context(store):
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            _revalidate_control(actor, store)
            prior = _load_prior(request_id, fingerprint, actor=actor)
            if prior is not None:
                _revalidate_control(actor, store)
                yield prior
                return
        with transaction.atomic():
            try:
                admit_wallet_write()
            except WalletBookWritePaused as exc:
                pending = exc
            except WalletBookGateUnavailable as exc:
                raise ClosureAssetError(str(exc.detail), exc.status_code, exc.default_code) from exc
            else:
                _revalidate_control(actor, store)
                yield _load_prior(request_id, fingerprint, actor=actor, lock=True)
                return
        _revalidate_control(actor, store)
        prior = _load_prior(request_id, fingerprint, actor=actor)
        if prior is None:
            raise ClosureAssetError(str(pending.detail), pending.status_code, pending.default_code)
        _revalidate_control(actor, store)
        yield prior


def _lock_wallet_account(account_id, cycle):
    wallet = Wallet.objects.select_for_update().filter(account_id=account_id).first()
    if wallet is None:
        raise ClosureAssetError('老板钱包不存在或归属不一致', 409, 'CLOSURE_ASSET_WALLET_REVIEW')
    account = ClubAccount.objects.select_for_update().filter(
        pk=account_id, account_type=ClubAccount.AccountType.BOSS,
    ).first()
    if account is None:
        raise ClosureAssetError('老板账号不存在', 404, 'CLOSURE_ASSET_ACCOUNT_NOT_FOUND')
    if type(cycle) is not int or cycle <= 0 or account.business_cycle != cycle:
        raise ClosureAssetError('老板账号业务周期已变化，请重新清点', 409, 'CLOSURE_ASSET_CYCLE_CONFLICT')
    return wallet, account


def _validate_dispose_body(data):
    if not isinstance(data, Mapping) or set(data) - DISPOSE_FIELDS:
        raise ClosureAssetError('请求包含未支持字段')
    required = {'account_id', 'business_cycle', 'reason', 'client_request_id'}
    if not required.issubset(set(data)):
        raise ClosureAssetError('请填写账号、周期、原因和请求编号')
    account_id = _integer(data['account_id'], 'account_id', positive=True)
    cycle = _integer(data['business_cycle'], 'business_cycle', positive=True)
    request_id = _request_id(data['client_request_id'])
    reason = _reason(data['reason'])
    gift_action = data.get('gift_action', 'WRITE_OFF')
    if gift_action not in ('WRITE_OFF', 'NONE'):
        raise ClosureAssetError('gift_action 无效')
    points_action = data.get('points_action', 'CLEAR')
    if points_action not in ('CLEAR', 'NONE'):
        raise ClosureAssetError('points_action 无效')
    mode = data.get('compensation_mode')
    if mode is None and 'compensation_mode' in data and data['compensation_mode'] is not None:
        raise ClosureAssetError('compensation_mode 无效')
    if mode is not None and mode not in ('CASH', 'WRITE_OFF', 'NONE'):
        raise ClosureAssetError('compensation_mode 无效')
    values = {
        'account_id': account_id, 'business_cycle': cycle,
        'gift_action': gift_action, 'points_action': points_action,
        'compensation_mode': mode or 'UNSET', 'reason': reason,
    }
    provided = {field: data.get(field) for field in CASH_ONLY_FIELDS if data.get(field) is not None}
    if mode == 'CASH':
        if set(provided) != set(CASH_ONLY_FIELDS):
            raise ClosureAssetError('现金赔付须填写实付金额、外部编号、凭证摘要和发生时间')
        amount_fen = _integer(provided['amount_fen'], 'amount_fen', positive=True, maximum=MAX_FEN)
        try:
            masked = mask_external_reference(provided['external_reference'])
        except ClosureReturnError as exc:
            raise ClosureAssetError(str(exc)) from exc
        normalized = unicodedata.normalize('NFKC', provided['external_reference']).strip()
        reference_digest = hashlib.sha256(normalized.casefold().encode('utf-8')).hexdigest()
        proof = _proof(provided['proof_sha256'])
        occurred_at = provided['occurred_at']
        if not isinstance(occurred_at, datetime) or timezone.is_naive(occurred_at):
            raise ClosureAssetError('occurred_at 必须包含时区')
        occurred_at = occurred_at.astimezone(datetime_timezone.utc)
        cash = {
            'amount_fen': amount_fen, 'external_reference_masked': masked,
            'external_reference_sha256': reference_digest, 'proof_sha256': proof,
            'occurred_at': occurred_at,
        }
        values.update({
            'amount_fen': amount_fen, 'external_reference': normalized,
            'proof_sha256': proof, 'occurred_at': occurred_at.isoformat(),
        })
    else:
        if provided:
            raise ClosureAssetError('仅现金赔付模式可填写实付凭证字段')
        cash = None
    return {
        'account_id': account_id, 'cycle': cycle, 'request_id': request_id,
        'reason': reason, 'gift_action': gift_action, 'points_action': points_action,
        'compensation_mode': mode, 'cash': cash, 'values': values,
    }


def _wallet_lots(wallet, lots):
    units = wallet.coin_units_per_coin
    if any(lot.coin_units_per_coin > units for lot in lots):
        raise ClosureAssetError('钱包批次单位不一致，请先核对', 409, 'CLOSURE_ASSET_WALLET_MISMATCH')
    total = 0
    for lot in lots:
        try:
            total += convert_coin_units(lot.remaining, lot.coin_units_per_coin, units)
        except ValueError as exc:
            raise ClosureAssetError('钱包批次金额单位不一致，请先核对', 409,
                                    'CLOSURE_ASSET_WALLET_MISMATCH') from exc
    if total != wallet.balance:
        raise ClosureAssetError('钱包余额与批次余额不一致，请先核对', 409, 'CLOSURE_ASSET_WALLET_MISMATCH')
    return units


def _lot_snapshot(lot):
    return {
        'id': lot.pk, 'kind': lot.kind, 'remaining': lot.remaining,
        'gift_remaining': lot.gift_remaining, 'coin_units_per_coin': lot.coin_units_per_coin,
    }


def dispose_account_assets(actor, store, data):
    parsed = _validate_dispose_body(data)
    request_id = parsed['request_id']
    fingerprint = _fingerprint(store.pk, actor.pk, 'ASSET_DISPOSED', parsed['values'])
    try:
        with _asset_mutation(actor, store, request_id, fingerprint) as replay:
            if replay is not None:
                return replay, False
            wallet, account = _lock_wallet_account(parsed['account_id'], parsed['cycle'])
            units = wallet.coin_units_per_coin
            lots = list(PointFundingLot.objects.select_for_update().filter(
                account=account, remaining__gt=0,
            ).order_by('id'))
            profile = MemberProfile.objects.select_for_update().filter(account=account).first()
            if profile is None or _points_state(account) is None:
                raise ClosureAssetError('会员积分记录不可核对，不能完成处置', 409,
                                        'CLOSURE_ASSET_POINTS_UNAVAILABLE')
            units = _wallet_lots(wallet, lots)
            totals = {'PREPAID': 0, 'GIFT': 0, 'COMPENSATION': 0}
            for lot in lots:
                amount = convert_coin_units(lot.remaining, lot.coin_units_per_coin, units)
                if lot.kind == PointFundingLot.Kind.GIFT:
                    totals['GIFT'] += amount
                elif lot.kind == PointFundingLot.Kind.COMPENSATION:
                    totals['COMPENSATION'] += amount
                elif lot.kind == PointFundingLot.Kind.RECHARGE:
                    if lot.gift_remaining is None:
                        if parsed['gift_action'] == 'WRITE_OFF':
                            raise ClosureAssetError('充值混合批次赠送金额未知，不能作废赠送', 409,
                                                    'CLOSURE_ASSET_RECHARGE_SPLIT_UNKNOWN')
                        continue
                    if not 0 <= lot.gift_remaining <= lot.remaining:
                        raise ClosureAssetError('充值混合批次赠送金额异常', 409,
                                                'CLOSURE_ASSET_WALLET_MISMATCH')
                    gift_amount = convert_coin_units(lot.gift_remaining, lot.coin_units_per_coin, units)
                    totals['GIFT'] += gift_amount
                    totals['PREPAID'] += amount - gift_amount
                else:
                    totals['PREPAID'] += amount
            planned = {}
            gift_units = 0
            if parsed['gift_action'] == 'WRITE_OFF':
                for lot in lots:
                    if lot.kind == PointFundingLot.Kind.GIFT:
                        write_off = lot.remaining
                        new_remaining, new_gift = 0, lot.gift_remaining
                    elif lot.kind == PointFundingLot.Kind.RECHARGE and (lot.gift_remaining or 0) > 0:
                        write_off = lot.gift_remaining
                        new_remaining, new_gift = lot.remaining - write_off, 0
                    else:
                        continue
                    gift_units += convert_coin_units(write_off, lot.coin_units_per_coin, units)
                    planned[lot.pk] = (lot, new_remaining, new_gift)
            compensation_units = 0
            compensation_fen = 0
            compensation_tail = 0
            mode = parsed['compensation_mode']
            compensation_lots = [lot for lot in lots if lot.kind == PointFundingLot.Kind.COMPENSATION]
            if mode is None:
                if totals['COMPENSATION'] > 0:
                    raise ClosureAssetError('存在赔付余额，请选择现金结清或确认核销', 409,
                                            'CLOSURE_ASSET_COMPENSATION_MODE_REQUIRED')
                mode = 'NONE'
            if mode == 'CASH' and not compensation_lots:
                raise ClosureAssetError('账户当前没有可现金结清的赔付余额', 409,
                                        'CLOSURE_ASSET_COMPENSATION_EMPTY')
            if mode in ('CASH', 'WRITE_OFF') and compensation_lots:
                compensation_units = sum(
                    convert_coin_units(lot.remaining, lot.coin_units_per_coin, units)
                    for lot in compensation_lots
                )
                computed_fen, compensation_tail = coin_cash_parts(compensation_units, units)
                if mode == 'CASH':
                    cash = parsed['cash']
                    if cash['amount_fen'] != computed_fen:
                        raise ClosureAssetError('赔付实付金额须等于应退人民币分数', 409,
                                                'CLOSURE_ASSET_COMPENSATION_AMOUNT_CONFLICT')
                    reference_digest = cash['external_reference_sha256']
                    if (StoreClosureAssetDisposal.objects.filter(
                            external_reference_sha256=reference_digest).exists()
                            or ClosureReturnCase.objects.filter(
                                external_reference_sha256=reference_digest).exists()
                            or StoreCardRefundCase.objects.filter(
                                refund_reference_sha256=reference_digest).exists()):
                        raise ClosureAssetError('此线下实付编号已用于本店其他结清凭证', 409,
                                                'CLOSURE_ASSET_REFERENCE_CONFLICT')
                    compensation_fen = cash['amount_fen']
                else:
                    compensation_fen = 0
                for lot in compensation_lots:
                    planned[lot.pk] = (lot, 0, lot.gift_remaining)
            if parsed['points_action'] == 'CLEAR':
                points_before = profile.points_balance
            else:
                points_before = profile.points_balance
            balance_before = wallet.balance
            frozen_before = wallet.frozen_amount
            if gift_units + compensation_units > balance_before:
                raise ClosureAssetError('处置金额超过可用钱包余额', 409, 'CLOSURE_ASSET_WALLET_MISMATCH')
            balance_after = balance_before - gift_units - compensation_units
            snapshot_before = {
                'wallet_units': balance_before, 'frozen_units': frozen_before,
                'coin_units_per_coin': units, 'points': points_before,
                'lots': [_lot_snapshot(lot) for lot in lots],
            }
            for lot, new_remaining, new_gift in planned.values():
                changed = PointFundingLot.objects.filter(
                    pk=lot.pk, remaining=lot.remaining, gift_remaining=lot.gift_remaining,
                ).update(remaining=new_remaining, gift_remaining=new_gift)
                if changed != 1:
                    raise ClosureAssetError('资产批次发生并发变化，请重新核对', 409,
                                            'CLOSURE_ASSET_CONCURRENCY_CONFLICT')
            gift_transaction = compensation_transaction = None
            running = balance_before
            if gift_units > 0:
                gift_transaction = Transaction.objects.create(
                    wallet=wallet, tx_type=Transaction.TxType.ADJUST, amount=-gift_units,
                    coin_units_per_coin=units, balance_before=running,
                    balance_after=running - gift_units, status=Transaction.Status.SUCCESS,
                    remark='闭店赠送余额作废核销（不返赠送）：CLOSURE_GIFT_WRITE_OFF',
                )
                running -= gift_units
            if compensation_units > 0:
                remark = (
                    '闭店赔付余额线下现金实付结清：CLOSURE_COMPENSATION_CASH'
                    if mode == 'CASH' else
                    '闭店赔付余额按原约定确认核销：CLOSURE_COMPENSATION_WRITE_OFF'
                )
                compensation_transaction = Transaction.objects.create(
                    wallet=wallet, tx_type=Transaction.TxType.ADJUST, amount=-compensation_units,
                    coin_units_per_coin=units, balance_before=running,
                    balance_after=running - compensation_units, status=Transaction.Status.SUCCESS,
                    remark=remark,
                    external_tx_id=(
                        parsed['cash']['external_reference_sha256'] if mode == 'CASH' else ''
                    ),
                )
                running -= compensation_units
            if running != balance_after:
                raise ClosureAssetError('处置金额配平失败', 409, 'CLOSURE_ASSET_WALLET_MISMATCH')
            changed = Wallet.objects.filter(
                pk=wallet.pk, balance=balance_before, frozen_amount=frozen_before,
                coin_units_per_coin=units,
            ).update(balance=balance_after, updated_at=timezone.now())
            if changed != 1:
                raise ClosureAssetError('钱包发生并发变化，请按原请求核对', 409,
                                        'CLOSURE_ASSET_WALLET_CONFLICT')
            point_ledger = None
            if parsed['points_action'] == 'CLEAR' and points_before != 0:
                event_key = f'closure-asset:{account.pk}:{parsed["cycle"]}:{request_id}:points'
                try:
                    point_ledger = change_points(
                        profile, -points_before, event_key, 'CLOSURE_ASSET_DISPOSAL',
                        '闭店非本金资产处置清空会员积分', allow_debt=True,
                    )
                except DjangoValidationError as exc:
                    raise ClosureAssetError('积分清空失败', 409, 'CLOSURE_ASSET_POINTS_CONFLICT') from exc
                profile.refresh_from_db()
            points_after = profile.points_balance
            snapshot_after = {
                'wallet_units': balance_after, 'frozen_units': frozen_before,
                'coin_units_per_coin': units, 'points': points_after,
                'lots': [
                    {
                        'id': lot.pk, 'kind': lot.kind,
                        'remaining': planned[lot.pk][1] if lot.pk in planned else lot.remaining,
                        'gift_remaining': planned[lot.pk][2] if lot.pk in planned else lot.gift_remaining,
                        'coin_units_per_coin': lot.coin_units_per_coin,
                    }
                    for lot in lots
                ],
            }
            cash = parsed['cash'] or {}
            response = {
                'id': str(uuid.uuid4()), 'account_id': account.pk,
                'business_cycle': parsed['cycle'], 'gift_action': parsed['gift_action'],
                'points_action': parsed['points_action'], 'compensation_mode': mode,
                'gift_units': gift_units, 'compensation_units': compensation_units,
                'compensation_fen': compensation_fen,
                'compensation_tail_hundredths': compensation_tail,
                'points_before': points_before, 'points_after': points_after,
                'wallet_before_units': balance_before, 'wallet_after_units': balance_after,
                'frozen_units': frozen_before, 'coin_units_per_coin': units,
                'gift_transaction_id': gift_transaction.pk if gift_transaction else None,
                'compensation_transaction_id': (
                    compensation_transaction.pk if compensation_transaction else None
                ),
                'point_ledger_id': point_ledger.pk if point_ledger else None,
                'external_reference_masked': cash.get('external_reference_masked', ''),
                'external_reference_sha256': cash.get('external_reference_sha256', ''),
                'proof_sha256': cash.get('proof_sha256', ''),
                'offline_occurred_at': (
                    cash['occurred_at'].isoformat() if cash.get('occurred_at') else None
                ),
                'reason': parsed['reason'], 'platform_actor_id': str(actor.pk),
                'client_request_id': request_id, 'replayed': False,
            }
            disposal_id = uuid.UUID(response['id'])
            now = timezone.now()
            response['created_at'] = now.isoformat()
            disposal = StoreClosureAssetDisposal.objects.create(
                id=disposal_id, account=account, business_cycle=parsed['cycle'],
                client_request_id=request_id, request_fingerprint=fingerprint,
                platform_actor_id=actor.pk, gift_action=parsed['gift_action'],
                points_action=parsed['points_action'], compensation_mode=mode,
                coin_units_per_coin=units, gift_units=gift_units,
                compensation_units=compensation_units, compensation_fen=compensation_fen,
                compensation_tail_hundredths=compensation_tail,
                external_reference_masked=cash.get('external_reference_masked', ''),
                external_reference_sha256=cash.get('external_reference_sha256'),
                proof_sha256=cash.get('proof_sha256', ''),
                offline_occurred_at=cash.get('occurred_at'),
                points_before=points_before, points_after=points_after,
                wallet_before_units=balance_before, wallet_after_units=balance_after,
                frozen_units=frozen_before, gift_transaction=gift_transaction,
                compensation_transaction=compensation_transaction, point_ledger=point_ledger,
                reason=parsed['reason'], snapshot_before=snapshot_before,
                snapshot_after=snapshot_after, response=response, created_at=now,
            )
            PlatformAuditEvent.objects.create(
                account=actor, action='closure_asset.disposed',
                target_store_slug=store.slug, target_type='closure_asset_disposal',
                target_id=str(disposal.pk),
                detail={
                    'account_id': account.pk, 'business_cycle': parsed['cycle'],
                    'gift_action': parsed['gift_action'], 'points_action': parsed['points_action'],
                    'compensation_mode': mode, 'gift_units': gift_units,
                    'compensation_units': compensation_units,
                    'compensation_fen': compensation_fen,
                    'compensation_tail_hundredths': compensation_tail,
                    'points_before': points_before, 'points_after': points_after,
                    'wallet_before_units': balance_before, 'wallet_after_units': balance_after,
                    'client_request_id': request_id,
                    'external_reference_masked': cash.get('external_reference_masked', ''),
                    'external_reference_sha256': cash.get('external_reference_sha256'),
                    'proof_sha256': cash.get('proof_sha256', ''),
                    'reason': parsed['reason'],
                },
            )
            return response, True
    except IntegrityError as exc:
        raise ClosureAssetError('资产处置或请求编号发生竞争，请用原请求编号核对', 409,
                                'CLOSURE_ASSET_CONCURRENCY_CONFLICT') from exc


def _extract_confirmation(data):
    if not isinstance(data, Mapping) or set(data) != {'reason', 'proof_sha256', 'client_request_id'}:
        raise ClosureAssetError('请严格填写原因、凭证摘要和请求编号')
    reason = _reason(data['reason'])
    proof = _proof(data['proof_sha256'])
    request_id = _request_id(data['client_request_id'])
    return reason, proof, request_id


def _confirm_store_wide(actor, store, data, *, model, operation, blocker_reader, label):
    reason, proof, request_id = _extract_confirmation(data)
    fingerprint = _fingerprint(store.pk, actor.pk, operation, {
        'reason': reason, 'proof_sha256': proof,
    })
    with store_context(store):
        _revalidate_control(actor, store)
        try:
            return _write_confirmation(
                actor, store, model=model, blocker_reader=blocker_reader,
                label=label, reason=reason, proof=proof, request_id=request_id, fingerprint=fingerprint,
            )
        except IntegrityError as exc:
            raise ClosureAssetError('确认或请求编号发生竞争，请用原请求编号核对', 409,
                                    'CLOSURE_ASSET_CONCURRENCY_CONFLICT') from exc


def _write_confirmation(actor, store, *, model, blocker_reader, label, reason, proof,
                        request_id, fingerprint):
    with transaction.atomic():
        prior = model.objects.select_for_update().filter(client_request_id=request_id).first()
        if prior is not None:
            if (prior.platform_actor_id != actor.pk
                    or not hmac.compare_digest(prior.request_fingerprint, fingerprint)):
                raise ClosureAssetError('请求编号已用于其他确认内容', 409, 'REQUEST_ID_CONFLICT')
            return {**_confirmation_summary(prior, label), 'replayed': True}, False
        facts, blockers = blocker_reader(store)
        if blockers:
            raise ClosureAssetError(
                f'仍有未清{label}事项或缺少结清凭证，不能确认结清', 409,
                f'CLOSURE_{label.upper()}_NOT_SETTLED',
            )
        try:
            clock = _sample_clock()
        except ClosureError as exc:
            raise _control_error(exc) from exc
        row_id = uuid.uuid4()
        snapshot = {
            'facts_sha256': digest(facts, ascii_safe=False),
            'checked_at': clock.instant.isoformat(),
            'fact_count': len(facts),
        }
        if label == 'payroll':
            from stores.closure_obligations import payroll_activity_fingerprints

            snapshot['activity_fingerprints'] = payroll_activity_fingerprints(store)
        row = model.objects.create(
            id=row_id, client_request_id=request_id, request_fingerprint=fingerprint,
            platform_actor_id=actor.pk, confirmed_at=clock.instant,
            clock_source=clock.source, clock_identity=clock.identity,
            proof_sha256=proof, proof_ref=f'closure-{label}-proof:{row_id}',
            reason=reason, snapshot_before=snapshot,
            snapshot_after={
                'facts_sha256': snapshot['facts_sha256'],
                'checked_at': clock.instant.isoformat(),
                'fact_count': snapshot['fact_count'],
                'confirmed': True,
                **(
                    {'activity_fingerprints': snapshot['activity_fingerprints']}
                    if label == 'payroll' else {}
                ),
            },
        )
        PlatformAuditEvent.objects.create(
            account=actor,
            action=(
                'closure_asset.payroll_confirmed' if label == 'payroll'
                else 'closure_asset.rights_confirmed'
            ),
            target_store_slug=store.slug,
            target_type=f'closure_{label}_confirmation', target_id=str(row.pk),
            detail={
                'confirmed_at': clock.instant.isoformat(), 'reason': reason,
                'proof_sha256': proof, 'proof_ref': row.proof_ref,
                'client_request_id': request_id, 'facts_sha256': snapshot['facts_sha256'],
            },
        )
        return {**_confirmation_summary(row, label), 'replayed': False}, True


def confirm_payroll(actor, store, data):
    from stores.closure_obligations import payroll_outstanding

    return _confirm_store_wide(
        actor, store, data, model=StoreClosurePayrollConfirmation,
        operation='PAYROLL_CONFIRMED', blocker_reader=payroll_outstanding, label='payroll',
    )


def confirm_rights(actor, store, data):
    from stores.closure_obligations import other_rights_concrete

    def reader(store):
        facts, blockers, _failed = other_rights_concrete(store)
        return facts, blockers

    return _confirm_store_wide(
        actor, store, data, model=StoreClosureRightsConfirmation,
        operation='RIGHTS_CONFIRMED', blocker_reader=reader, label='rights',
    )


def dispose_benefit_grant(actor, store, data):
    fields = {'grant_id', 'reason', 'proof_sha256', 'client_request_id'}
    if not isinstance(data, Mapping) or set(data) != fields:
        raise ClosureAssetError('请严格填写权益编号、原因、凭证摘要和请求编号')
    grant_id = _integer(data['grant_id'], 'grant_id', positive=True)
    reason = _reason(data['reason'])
    proof = _proof(data['proof_sha256'])
    request_id = _request_id(data['client_request_id'])
    fingerprint = _fingerprint(store.pk, actor.pk, 'BENEFIT_GRANT_DISPOSED', {
        'grant_id': grant_id, 'reason': reason, 'proof_sha256': proof,
    })
    try:
        with store_context(store):
            _revalidate_control(actor, store)
            with transaction.atomic():
                prior = StoreClosureBenefitGrantDisposal.objects.select_for_update().filter(
                    client_request_id=request_id,
                ).first()
                if prior is not None:
                    if (prior.platform_actor_id != actor.pk
                            or not hmac.compare_digest(prior.request_fingerprint, fingerprint)):
                        raise ClosureAssetError('请求编号已用于其他权益处置内容', 409, 'REQUEST_ID_CONFLICT')
                    return {**_grant_disposal_summary(prior), 'replayed': True}, False
                grant = MemberBenefitGrant.objects.select_for_update().filter(pk=grant_id).first()
                if grant is None:
                    raise ClosureAssetError('权益发放记录不存在', 404, 'CLOSURE_RIGHTS_GRANT_NOT_FOUND')
                existing = StoreClosureBenefitGrantDisposal.objects.filter(grant=grant).first()
                if existing is not None:
                    raise ClosureAssetError('该权益已登记处置，不可重复核销', 409,
                                            'CLOSURE_RIGHTS_GRANT_ALREADY_DISPOSED')
                account = ClubAccount.objects.select_for_update().filter(
                    pk=grant.account_id, account_type=ClubAccount.AccountType.BOSS,
                ).first()
                if account is None:
                    raise ClosureAssetError('权益所属账号不存在', 409, 'CLOSURE_RIGHTS_GRANT_REVIEW')
                grant_digest = benefit_grant_fingerprint(grant)
                snapshot = {
                    'grant_id': grant.pk, 'account_id': grant.account_id,
                    'kind': grant.kind, 'quantity': grant.quantity,
                    'claimed_at': grant.claimed_at.isoformat(),
                }
                row = StoreClosureBenefitGrantDisposal.objects.create(
                    grant=grant, account=account, business_cycle=account.business_cycle,
                    client_request_id=request_id, request_fingerprint=fingerprint,
                    platform_actor_id=actor.pk, action='WRITE_OFF',
                    grant_snapshot_sha256=grant_digest, proof_sha256=proof,
                    reason=reason, snapshot_before=snapshot,
                )
                PlatformAuditEvent.objects.create(
                    account=actor, action='closure_asset.benefit_grant_disposed',
                    target_store_slug=store.slug, target_type='closure_benefit_grant_disposal',
                    target_id=str(row.pk),
                    detail={
                        'grant_id': grant.pk, 'account_id': grant.account_id,
                        'grant_snapshot_sha256': grant_digest, 'proof_sha256': proof,
                        'reason': reason, 'client_request_id': request_id,
                    },
                )
                return {**_grant_disposal_summary(row), 'replayed': False}, True
    except IntegrityError as exc:
        raise ClosureAssetError('权益处置或请求编号发生竞争，请用原请求编号核对', 409,
                                'CLOSURE_ASSET_CONCURRENCY_CONFLICT') from exc
