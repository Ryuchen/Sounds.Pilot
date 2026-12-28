"""Simplified closure flow: one-step offline refunds, non-cash cleanup and a short blocker list."""
from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext

from django.conf import settings
from django.db import DatabaseError, InterfaceError
from django.db import transaction as control_transaction
from django.utils import timezone
from datetime import datetime, timezone as dt_timezone

from club_accounts.models import ClubAccount
from engagement.models import MemberBenefitGrant, MemberProfile, PointFundingLot
from orders.financial_lock import lock_order_money
from stores.context import store_context
from stores.db import transaction
from wallet.closure_asset_disposal import dispose_account_assets, dispose_benefit_grant

from wallet.closure_asset_models import StoreClosureBenefitGrantDisposal
from wallet.closure_returns import (
    ClosureReturnCase, ClosureReturnError, closure_return_row, prepare_return, record_payment,
    release_return, settle_tail,
)
from wallet.closure_settlement_readiness import _build_funds
from wallet.models import ClosureReturnEvent
from common.errors import DomainError
from wallet.store_card_models import BossCard
from wallet.store_card_refund_case import (
    CardRefundError, StoreCardRefundCase, _normalized_reference,
    prepare_card_refund, record_card_refund_payment, release_card_refund,
)
from wallet.store_card_refund_models import StoreCardRefundEvent

from .closure import ClosureError, _reason, _request_id, read_platform_closure
from .closure_obligations import _READERS, other_rights_concrete, payroll_outstanding
from .models import Store, StoreClosureFinalization

NONCASH_AUTO_CLEARABLE = 'NON_PRINCIPAL_BALANCE'
NONBLOCKING_FUND_CODES = {NONCASH_AUTO_CLEARABLE, 'EMPTY_ACCOUNT_LIST'}


def _request_error(exc):
    if isinstance(exc, ClosureError):
        return exc
    status = getattr(exc, 'status', None) or getattr(exc, 'status_code', None) or 400
    code = getattr(exc, 'code', None) or getattr(exc, 'default_code', None) or 'CLOSURE_REQUEST_INVALID'
    return ClosureError(str(getattr(exc, 'detail', None) or exc), status, code)


def require_open_closure(store):
    state = read_platform_closure(store)['status']
    if state != 'SETTLEMENT_PENDING':
        raise ClosureError('门店须处于停业结清阶段（未最终完成停业）才能办理退款或结清', 409, 'CLOSURE_NOT_IN_CLOSURE')
    return state


def _sub_request_id(base, tag, ident):
    digest_hex = hashlib.sha256(f'{base}|{tag}|{ident}'.encode('utf-8')).hexdigest()
    return f's{tag}{digest_hex[:38]}'[:44]


@contextmanager
def _serialized_control_lock(store):
    # In shared-alias test topologies an outer default transaction wraps the store
    # connection too; gate-enabled read_wallet_book then refuses to run. Skip the outer
    # default transaction there and rely on native wallet row locks and status checks.
    if settings.WALLET_BOOK_WRITE_GATE_ENABLED and store.database_alias == 'default':
        yield
    else:
        with control_transaction.atomic(using='default'):
            Store.objects.select_for_update().filter(pk=store.pk).first()
            yield


@contextmanager
def _store_atomic_for(store):
    # Wallet write-gate _read_prior / read_wallet_book needs store autocommit.
    if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        with store_context(store), nullcontext():
            yield
    else:
        with store_context(store), transaction.atomic():
            yield


def _reference_digest_wallet(external_reference):
    normalized = unicodedata.normalize('NFKC', external_reference).strip()
    return hashlib.sha256(normalized.casefold().encode('utf-8')).hexdigest()


def _assert_wallet_replay(prior_event, actor, data, account_id):
    expected_kind = prior_event.kind
    if expected_kind not in (ClosureReturnEvent.Kind.PAYMENT_RECORDED, ClosureReturnEvent.Kind.TAIL_SETTLED):
        raise ClosureError('请求编号已用于其他退款步骤', 409, 'REQUEST_ID_CONFLICT')
    if (prior_event.platform_actor_id != actor.pk or prior_event.case.account_id != account_id):
        raise ClosureError('请求编号已用于其他老板或经办人不同', 409, 'REQUEST_ID_CONFLICT')
    if data.get('business_cycle') is not None and prior_event.case.business_cycle != data['business_cycle']:
        raise ClosureError('请求编号对应的业务周期不同', 409, 'REQUEST_ID_CONFLICT')
    detail = prior_event.detail if isinstance(prior_event.detail, dict) else {}
    if expected_kind == ClosureReturnEvent.Kind.TAIL_SETTLED:
        if data.get('amount_fen') not in (None, 0):
            raise ClosureError('零实付尾差结清金额必须为零', 409, 'REQUEST_ID_CONFLICT')
        return
    external_reference = data.get('external_reference')
    if not isinstance(external_reference, str) or not external_reference.strip():
        raise ClosureError('重放该退款请求须带原外部凭证号', 409, 'REQUEST_ID_CONFLICT')
    if prior_event.case.external_reference_sha256 != _reference_digest_wallet(external_reference):
        raise ClosureError('请求编号对应的凭证号不同', 409, 'REQUEST_ID_CONFLICT')
    if data.get('amount_fen') is not None and prior_event.case.paid_fen != data['amount_fen']:
        raise ClosureError('请求编号对应的金额不同', 409, 'REQUEST_ID_CONFLICT')
    if data.get('proof_sha256') is not None and detail.get('proof_sha256') != data['proof_sha256']:
        raise ClosureError('请求编号对应的凭证摘要不一致', 409, 'REQUEST_ID_CONFLICT')
    if isinstance(data.get('occurred_at'), datetime) and detail.get('occurred_at') != data['occurred_at'].astimezone(dt_timezone.utc).isoformat():
        raise ClosureError('请求编号对应的实付时间不一致', 409, 'REQUEST_ID_CONFLICT')


def _assert_card_replay(prior_event, actor, data, card_id):
    if prior_event.kind != StoreCardRefundEvent.Kind.PAYMENT_RECORDED:
        raise ClosureError('请求编号已用于其他退卡步骤', 409, 'CARD_REFUND_REQUEST_CONFLICT')
    if str(prior_event.actor_id) != str(actor.pk) or prior_event.case.card_id != card_id:
        raise ClosureError('请求编号对应的卡或操作人不同', 409, 'CARD_REFUND_REQUEST_CONFLICT')
    external_reference = data.get('external_reference')
    if not isinstance(external_reference, str) or not external_reference.strip():
        raise ClosureError('重放该退卡请求须带原外部凭证号', 409, 'CARD_REFUND_REQUEST_CONFLICT')
    case = prior_event.case
    detail = prior_event.detail if isinstance(prior_event.detail, dict) else {}
    if case.refund_reference_sha256 != _normalized_reference(external_reference)[2]:
        raise ClosureError('请求编号对应的退卡凭证不同', 409, 'CARD_REFUND_REQUEST_CONFLICT')
    if data.get('amount_fen') is not None and case.refund_fen != data['amount_fen']:
        raise ClosureError('请求编号对应的退卡金额不同', 409, 'CARD_REFUND_REQUEST_CONFLICT')
    if data.get('proof_sha256') is not None and detail.get('proof_sha256') != data['proof_sha256']:
        raise ClosureError('请求编号对应的凭证摘要不一致', 409, 'CARD_REFUND_REQUEST_CONFLICT')
    for key in ('fee_mode', 'fee_rate_bp', 'fee_fixed_fen'):
        if key in data and data[key] is not None and getattr(case, key) != data[key]:
            raise ClosureError('请求编号对应的退卡费用参数不同', 409, 'CARD_REFUND_REQUEST_CONFLICT')


def _check_cross_reference_used(store, ref_digest):
    if ClosureReturnCase.objects.filter(external_reference_sha256=ref_digest).exists():
        raise ClosureError('此线下凭证号已在本店老板本金退款中使用', 409, 'CLOSURE_RETURN_REFERENCE_CONFLICT')
    if StoreCardRefundCase.objects.filter(refund_reference_sha256=ref_digest).exists():
        raise ClosureError('此线下凭证号已在本店退卡中使用', 409, 'CARD_REFUND_REFERENCE_CONFLICT')


def confirm_wallet_refund_offline(actor, store, data):
    if not isinstance(data, Mapping):
        raise ClosureError('请求格式无效')
    allowed = {'account_id', 'business_cycle', 'amount_fen', 'external_reference', 'proof_sha256',
               'occurred_at', 'client_request_id'}
    required = {'account_id', 'client_request_id'}
    if set(data) - allowed or not required.issubset(data):
        raise ClosureError('请填写老板账号和请求编号')
    request_id = _request_id(data['client_request_id'])
    account_id = data['account_id']
    if type(account_id) is not int or account_id <= 0:
        raise ClosureError('老板账号编号无效')
    if data.get('amount_fen') is not None and (type(data['amount_fen']) is not int or data['amount_fen'] < 0):
        raise ClosureError('实付金额须为非负整数分')
    if data.get('occurred_at') is not None and (
            not isinstance(data['occurred_at'], datetime) or timezone.is_naive(data['occurred_at'])):
        raise ClosureError('occurred_at 必须为带时区的时间', 400)

    # Control Store row lock serializes one-step refunds with withdraw and finalize.
    with _serialized_control_lock(store):
        require_open_closure(store)
        we_created_freeze = False
        created_case_id = None
        try:
            with store_context(store):
                prior_event = ClosureReturnEvent.objects.filter(client_request_id=request_id).select_related('case').first()
            if prior_event is not None:
                _assert_wallet_replay(prior_event, actor, data, account_id)
                case_id = prior_event.case_id
                with store_context(store):
                    ids = list(prior_event.case.events.filter(
                        kind__in=(ClosureReturnEvent.Kind.PREPARED, prior_event.kind),
                    ).values_list('pk', flat=True))
                return {**prior_event.response, 'replayed': True}, False, ids

            with _store_atomic_for(store):
                with store_context(store):
                    account = ClubAccount.objects.filter(
                        pk=account_id, account_type=ClubAccount.AccountType.BOSS,
                    ).first()
                    if account is None:
                        raise ClosureError('老板账号不存在', 404, 'BOSS_ACCOUNT_NOT_FOUND')
                    case = ClosureReturnCase.objects.filter(
                        account=account, status=ClosureReturnCase.Status.FROZEN,
                    ).order_by('-id').first()
                prepare_event_id = None
                if case is None:
                    with store_context(store):
                        row = closure_return_row(account)
                    cycle = data.get('business_cycle', row['business_cycle'])
                    if type(cycle) is not int or cycle != row['business_cycle']:
                        raise ClosureError('老板业务周期已变化，请刷新后重试', 409, 'BUSINESS_CYCLE_CONFLICT')
                    prep_data = {
                        'account_id': account_id,
                        'business_cycle': cycle,
                        'expected_wallet_units': row['wallet_units'],
                        'expected_principal_units': row['principal_units'],
                        'client_request_id': _sub_request_id(request_id, 'p', account_id),
                    }
                    if 'coin_units_per_coin' in row:
                        prep_data['coin_units_per_coin'] = row['coin_units_per_coin']
                    try:
                        prepared, _created, prepare_event_id = prepare_return(actor, store, prep_data)
                    except ClosureReturnError as exc:
                        raise _request_error(exc) from exc
                    case_id = prepared['case_id']
                    default_fen = prepared.get('refund_fen')
                    we_created_freeze = True
                    created_case_id = case_id
                else:
                    case_id = case.pk
                    default_fen = case.principal_refund_fen

                is_tail_only = default_fen == 0
                if data.get('amount_fen') is not None and (data['amount_fen'] == 0) != is_tail_only:
                    raise ClosureError('实付金额与应退金额不一致', 409, 'CLOSURE_RETURN_AMOUNT_CONFLICT')
                external_reference = data.get('external_reference')
                if not is_tail_only and (not isinstance(external_reference, str) or not external_reference.strip()):
                    raise ClosureError('请填写线下打款外部凭证号')
                if not is_tail_only:
                    ref_digest = _reference_digest_wallet(external_reference)
                    with store_context(store):
                        _check_cross_reference_used(store, ref_digest)
                    pay_data = {
                        'amount_fen': data.get('amount_fen', default_fen),
                        'external_reference': external_reference,
                        'proof_sha256': _proof_or_default(external_reference, data.get('proof_sha256')),
                        'occurred_at': data.get('occurred_at') or timezone.now(),
                        'client_request_id': request_id,
                    }
                    try:
                        result, created, pay_event_id = record_payment(actor, store, case_id, pay_data)
                    except ClosureReturnError as exc:
                        raise _request_error(exc) from exc
                else:
                    try:
                        result, created, pay_event_id = settle_tail(actor, store, case_id, {'client_request_id': request_id})
                    except ClosureReturnError as exc:
                        raise _request_error(exc) from exc
            event_ids = [eid for eid in (prepare_event_id, pay_event_id) if eid is not None]
            return result, created, event_ids
        except Exception:
            if we_created_freeze and settings.WALLET_BOOK_WRITE_GATE_ENABLED and created_case_id:
                with store_context(store):
                    still_frozen = ClosureReturnCase.objects.filter(
                        pk=created_case_id, status=ClosureReturnCase.Status.FROZEN,
                    ).exists()
                if still_frozen:
                    try:
                        release_return(actor, store, created_case_id, {
                            'reason': '一步退款未完成，自动撤销本次冻结',
                            'client_request_id': _sub_request_id(request_id, 'rb', account_id),
                        })
                    except ClosureReturnError:
                        pass
            raise


def _proof_or_default(external_reference, proof):
    if proof is not None:
        return proof
    normalized = str(external_reference or '').strip()
    return hashlib.sha256(normalized.casefold().encode('utf-8')).hexdigest()


def confirm_card_refund_offline(actor, store, data):
    if not isinstance(data, Mapping):
        raise ClosureError('请求格式无效')
    allowed = {
        'card_id', 'amount_fen', 'external_reference', 'proof_sha256', 'occurred_at',
        'client_request_id', 'fee_mode', 'fee_rate_bp', 'fee_fixed_fen', 'agreement_reference',
    }
    required = {'card_id', 'external_reference', 'client_request_id'}
    if set(data) - allowed or not required.issubset(data):
        raise ClosureError('请填写店存卡编号、外部凭证号和请求编号')
    request_id = _request_id(data['client_request_id'])
    external_reference = data['external_reference']
    if not isinstance(external_reference, str) or not external_reference.strip():
        raise ClosureError('外部凭证号不能为空')
    if data.get('occurred_at') is not None and (
            not isinstance(data['occurred_at'], datetime) or timezone.is_naive(data['occurred_at'])):
        raise ClosureError('occurred_at 必须为带时区的时间', 400)
    proof = _proof_or_default(external_reference, data.get('proof_sha256'))
    occurred_at = data.get('occurred_at') or timezone.now()
    card_id = data['card_id']
    if type(card_id) is not int or card_id <= 0:
        raise ClosureError('店存卡编号无效')
    with control_transaction.atomic(using='default'):
        Store.objects.select_for_update().filter(pk=store.pk).first()
        require_open_closure(store)
        with store_context(store), transaction.atomic():
            prior_event = StoreCardRefundEvent.objects.filter(client_request_id=request_id).select_related('case').first()
            if prior_event is not None:
                _assert_card_replay(prior_event, actor, data, card_id)
                return {**prior_event.response, 'replayed': True}, False
            ref_digest = _normalized_reference(external_reference)[2]
            _check_cross_reference_used(store, ref_digest)
            lock_order_money()
            card = BossCard.objects.select_for_update().filter(pk=card_id).first()
            if card is None:
                raise ClosureError('店存卡不存在', 404, 'CARD_REFUND_CARD_NOT_FOUND')
            open_case = StoreCardRefundCase.objects.select_for_update().filter(
                card=card, status=StoreCardRefundCase.Status.FROZEN,
            ).order_by('-id').first()
            if open_case is None:
                prep_data = {
                    'card_id': card_id,
                    'expected_principal_hundredths': card.principal_hundredths,
                    'client_request_id': _sub_request_id(request_id, 'cp', card_id),
                }
                for key in ('fee_mode', 'fee_rate_bp', 'fee_fixed_fen', 'agreement_reference'):
                    if key in data and data[key] is not None:
                        prep_data[key] = data[key]
                try:
                    prepared, _created, _eid = prepare_card_refund(actor, store, prep_data)
                except CardRefundError as exc:
                    raise _request_error(exc) from exc
                case_id = prepared['case_id']
                default_fen = prepared.get('refund_fen')
            else:
                case_id = open_case.pk
                default_fen = open_case.refund_fen
            pay_data = {
                'amount_fen': data.get('amount_fen', default_fen),
                'external_reference': external_reference,
                'proof_sha256': proof,
                'occurred_at': occurred_at,
                'client_request_id': request_id,
            }
            try:
                result, created, _event_id = record_card_refund_payment(actor, store, case_id, pay_data)
            except CardRefundError as exc:
                raise _request_error(exc) from exc
    return result, created


def release_wallet_refund(actor, store, case_id, data):
    require_open_closure(store)
    try:
        with store_context(store):
            return release_return(actor, store, case_id, data)
    except ClosureReturnError as exc:
        raise _request_error(exc) from exc


def release_card_refund_case(actor, store, case_id, data):
    require_open_closure(store)
    try:
        with store_context(store):
            return release_card_refund(actor, store, case_id, data)
    except CardRefundError as exc:
        raise _request_error(exc) from exc


def _noncash_sets():
    gift_comp = set(PointFundingLot.objects.filter(
        kind__in=[PointFundingLot.Kind.GIFT, PointFundingLot.Kind.COMPENSATION], remaining__gt=0,
    ).values_list('account_id', flat=True))
    gift_comp |= set(PointFundingLot.objects.filter(
        kind=PointFundingLot.Kind.RECHARGE, remaining__gt=0, gift_remaining__gt=0,
    ).values_list('account_id', flat=True))
    points_ids = set(MemberProfile.objects.filter(points_balance__gt=0).values_list('account_id', flat=True))
    return gift_comp, points_ids


def noncash_overview(store):
    with store_context(store):
        gift_comp, points_ids = _noncash_sets()
        undisposed_grants = MemberBenefitGrant.objects.exclude(
            pk__in=StoreClosureBenefitGrantDisposal.objects.values('grant_id'),
        ).count()
        return {
            'accounts_with_gift_or_compensation': len(gift_comp),
            'accounts_with_points': len(points_ids),
            'undisposed_grants': undisposed_grants,
            'pending_accounts': len(gift_comp | points_ids),
        }


def auto_clear_noncash(actor, store, reason, request_id_base):
    with control_transaction.atomic(using='default'), store_context(store), transaction.atomic():
        overview = noncash_overview(store)
        gift_comp, points_ids = _noncash_sets()
        account_ids = sorted(gift_comp | points_ids)
        cycles = dict(ClubAccount.objects.filter(pk__in=account_ids).values_list('pk', 'business_cycle'))
        short_reason = _reason(reason)[:500]
        try:
            for account_id in account_ids:
                cycle = cycles.get(account_id)
                if cycle is None:
                    continue
                dispose_data = {
                    'account_id': account_id, 'business_cycle': cycle,
                    'reason': short_reason,
                    'client_request_id': _sub_request_id(request_id_base, 'nc', account_id),
                    'gift_action': 'WRITE_OFF',
                    'points_action': 'CLEAR' if account_id in points_ids else 'NONE',
                    'compensation_mode': 'WRITE_OFF' if account_id in gift_comp else 'NONE',
                }
                dispose_account_assets(actor, store, dispose_data)
            grant_ids = list(MemberBenefitGrant.objects.exclude(
                pk__in=StoreClosureBenefitGrantDisposal.objects.values('grant_id'),
            ).order_by('pk').values_list('pk', flat=True))
            for grant_id in grant_ids:
                proof = hashlib.sha256(f'closure-grant-writeoff:{store.pk}:{grant_id}'.encode('utf-8')).hexdigest()
                dispose_benefit_grant(actor, store, {
                    'grant_id': grant_id, 'reason': short_reason, 'proof_sha256': proof,
                    'client_request_id': _sub_request_id(request_id_base, 'ng', grant_id),
                })
        except DomainError as exc:
            raise _request_error(exc) from exc
    return {
        'accounts_cleared': overview['pending_accounts'],
        'grants_written_off': overview['undisposed_grants'],
    }



_BUSINESS_CATEGORY_MAP = [
    ('ORDERS_RESERVATIONS', '未结订单或未结预约', ('ORDERS', 'RESERVATIONS')),
    ('AFTERSALES_REPORTS', '未结售后、报单审核或赠送审批', ('AFTERSALES', 'REPORTS', 'GIFT_APPROVALS')),
    ('INCOME_WITHDRAWALS', '陪玩收益未释放、提现或押金缺口未结', ('INCOME_HOLDS', 'WITHDRAWALS', 'DEPOSIT_DEFICITS', 'RECOVERY_PERMITS')),
    ('REWARDS', '待交付奖励或续单奖励未结清', ('REWARD_CLAIMS',)),
]


def simple_settlement_check(store):
    finalization = StoreClosureFinalization.objects.filter(store=store).first()
    if finalization is not None:
        return {
            'status': 'FINALIZED', 'can_finalize': False,
            'finalized_at': finalization.finalized_at.isoformat(),
            'items': [], 'total_blockers': 0, 'blockers': [],
            'noncash': noncash_overview(store),
        }
    # All tenant-DB reads below must run inside store_context to select the right physical DB.
    with store_context(store):
        # _build_funds is pure SELECTs; using it directly avoids read_wallet_book autocommit
        # restriction so the check works both inside finalize store transaction and standalone.
        with transaction.atomic():
            funds_data = _build_funds(store)
        funds_blockers = list(funds_data.get('blockers') or [])
        if funds_data.get('complete') is False and not funds_blockers:
            funds_blockers.append({'code': 'FUNDS_REVIEW_REQUIRED'})
        gift_comp_ids, _points_ids = _noncash_sets()
        funds_real = [
            b for b in funds_blockers
            if b.get('code') not in NONBLOCKING_FUND_CODES
            and not (b.get('code') == 'PAID_WITH_NEW_BALANCE' and b.get('account_id') in gift_comp_ids)
        ]
        groups = [{'code': 'PRINCIPAL_REFUNDS', 'label': '老板本金未退完或返还冻结单未结清',
                   'blockers': funds_real}]
        buckets = {code: [] for code, _label, _cats in _BUSINESS_CATEGORY_MAP}
        for code, _label, cats in _BUSINESS_CATEGORY_MAP:
            for cat in cats:
                try:
                    count, _records, blockers, _state = _READERS[cat](store)
                except (DatabaseError, InterfaceError):
                    buckets[code].append({'code': f'{cat}_READ_FAILED', 'resource': cat.lower()})
                    continue
                buckets[code].extend(blockers)
                if count is None:
                    buckets[code].append({'code': f'{cat}_READ_INCOMPLETE', 'resource': cat.lower()})
        _payroll_facts, payroll_blockers = payroll_outstanding(store)
        _other_facts, other_blockers, other_failed = other_rights_concrete(store)
        card_blockers = []
        external_blockers = []
        for b in other_blockers:
            code = b.get('code', '')
            if code == 'MEMBER_BENEFIT_GRANT_UNSETTLED':
                continue
            if code == 'STORE_CARD_REFUND_PENDING':
                card_blockers.append(b)
            else:
                external_blockers.append(b)
        if other_failed:
            external_blockers.append({'code': 'OTHER_RIGHTS_READ_FAILED', 'resource': 'other_rights'})
        groups.extend({'code': code, 'label': label, 'blockers': buckets[code]} for code, label, _cats in _BUSINESS_CATEGORY_MAP)
        groups.append({'code': 'PAYROLL', 'label': '工资未确认、提成扣回未清或离职结清未完成', 'blockers': payroll_blockers})
        groups.append({'code': 'STORE_CARDS', 'label': '店存卡本金未退完或退卡单未结', 'blockers': card_blockers})
        groups.append({'code': 'EXTERNAL_FUNDS', 'label': '微信充值、保证金或通行证退款缺口未核对结清', 'blockers': external_blockers})
        noncash = noncash_overview(store)

    items, total_blockers, all_blockers = [], 0, []
    for group in groups:
        blockers = group['blockers']
        codes = sorted({str(b.get('code', 'BLOCKER')) for b in blockers})
        items.append({'code': group['code'], 'label': group['label'], 'count': len(blockers),
                      'blocking_codes': codes[:8]})
        total_blockers += len(blockers)
        all_blockers.extend(blockers)
    return {
        'status': 'CLEAR' if total_blockers == 0 else 'BLOCKED',
        'can_finalize': total_blockers == 0,
        'items': items,
        'total_blockers': total_blockers,
        'blockers': all_blockers[:50],
        'noncash': noncash,
    }


def release_open_freezes_for_withdraw(actor, store, reason, request_id_base):
    # Each release runs its own store transaction (wallet release needs store autocommit
    # for gate-enabled prior verification). Caller holds control Store row lock.
    short_reason = f'撤销停业自动解冻：{reason}'[:500]
    with store_context(store):
        wallet_case_ids = list(ClosureReturnCase.objects.filter(
            status=ClosureReturnCase.Status.FROZEN,
        ).order_by('pk').values_list('pk', flat=True))
        card_case_ids = list(StoreCardRefundCase.objects.filter(
            status=StoreCardRefundCase.Status.FROZEN,
        ).order_by('pk').values_list('pk', flat=True))
    released_wallet = 0
    released_card = 0
    for index, case_id in enumerate(wallet_case_ids):
        try:
            release_return(actor, store, case_id, {
                'reason': short_reason,
                'client_request_id': _sub_request_id(request_id_base, 'wr', (index, str(case_id))),
            })
            released_wallet += 1
        except ClosureReturnError as exc:
            raise _request_error(exc) from exc
    for index, case_id in enumerate(card_case_ids):
        try:
            release_card_refund(actor, store, case_id, {
                'reason': short_reason,
                'client_request_id': _sub_request_id(request_id_base, 'cr', (index, str(case_id))),
            })
            released_card += 1
        except CardRefundError as exc:
            raise _request_error(exc) from exc
    return {'wallet_cases_released': released_wallet, 'card_cases_released': released_card}


def closure_cards_page(store, *, page=1, page_size=20):
    state = read_platform_closure(store)['status']
    if state not in ('NOTICE_ACTIVE', 'SETTLEMENT_PENDING', 'FINALIZED'):
        raise ClosureError('门店尚未进入停业阶段', 409, 'CLOSURE_NOT_IN_CLOSURE')
    with store_context(store):
        cards = list(BossCard.objects.select_related('product', 'boss').order_by('id'))
        cases = list(StoreCardRefundCase.objects.order_by('card_id', '-created_at', '-id'))
        open_by_card, latest_by_card = {}, {}
        for case in cases:
            latest_by_card.setdefault(case.card_id, case)
            if case.status == StoreCardRefundCase.Status.FROZEN:
                open_by_card[case.card_id] = case
        total = len(cards)
        refund_rows = []
        remaining_principal_hundredths = 0
        for card in cards:
            open_case = open_by_card.get(card.pk)
            latest_case = latest_by_card.get(card.pk)
            principal = card.principal_hundredths
            if card.status != BossCard.Status.CLOSED:
                remaining_principal_hundredths += principal
            if card.status == BossCard.Status.CLOSED and principal == 0:
                row_status = 'CLOSED_REFUNDED'
            elif open_case is not None:
                row_status = 'FROZEN'
            elif principal > 0:
                row_status = 'READY_TO_REFUND'
            else:
                row_status = card.status
            refund_fen = (
                open_case.refund_fen if open_case is not None
                else latest_case.refund_fen if latest_case is not None and latest_case.status == StoreCardRefundCase.Status.PAID
                else principal // 10
            )
            refund_rows.append({
                'card_id': card.pk, 'boss_id': card.boss_id,
                'boss_label': card.boss.nickname or card.boss.username if card.boss else '',
                'product_name': card.product.name if card.product else '',
                'card_status': card.status, 'principal_hundredths': principal,
                'refund_fen': refund_fen, 'status': row_status,
                'case_id': str(open_case.pk) if open_case is not None else (
                    str(latest_case.pk) if latest_case is not None else None
                ),
            })
        rows = refund_rows[(page - 1) * page_size:page * page_size]
        return {
            'list': rows, 'total': total, 'page': page, 'page_size': page_size,
            'has_more': page * page_size < total,
            'summary': {
                'cards_total': total,
                'cards_with_principal': sum(1 for r in refund_rows if r['principal_hundredths'] > 0),
                'remaining_principal_hundredths': remaining_principal_hundredths,
                'remaining_refund_fen': sum(r['refund_fen'] for r in refund_rows if r['status'] != 'CLOSED_REFUNDED'),
            },
        }
