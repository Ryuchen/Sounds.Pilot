"""PC04 store-card unconsumed principal refund state machine.

A card's remaining restricted principal is frozen through BossCard.Status.FROZEN
while an offline RMB bank refund is prepared. Recording the bank proof closes
the card with zero principal; releasing an unpaid case restores ACTIVE without
changing principal. Growth, VIP and previously delivered perks are never
reversed because this refund only returns unused principal and tail/fee stay
documented on the case and audit trail.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timezone as datetime_timezone

from django.db import IntegrityError
from django.utils import timezone

from club_accounts.models import ClubAccount
from common.errors import DomainError
from console.permissions import get_account_permissions, is_console_account
from orders.models import AfterSale, Order, OrderProvider
from stores.closure import ClosureError, read_platform_closure
from stores.context import current_database, current_store, store_context
from stores.db import transaction
from stores.models import PlatformAccount, PlatformAuditEvent, Store
from stores.platform_permissions import platform_may
from wallet.closure_returns import ClosureReturnError, mask_external_reference
from wallet.money import COIN_HUNDREDTHS_PER_FEN
from wallet.store_card_bank import require_no_bank_reversal_on_card
from wallet.store_card_models import BossCard, _audit
from wallet.store_card_payment import StoreCardOrderPayment, StoreCardOrderReturn, verify_card_balance
from wallet.store_card_refund_models import (
    FEE_POLICIES, MAX_PRINCIPAL_HUNDREDTHS, MAX_REFUND_FEN, StoreCardRefundCase, StoreCardRefundEvent,
)

CLOSURE_PHASES = ('NOTICE_ACTIVE', 'SETTLEMENT_PENDING')
_SHA256 = re.compile(r'[0-9a-f]{64}')
_REQUEST_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,63}')
_ID_MAX = 2 ** 63 - 1
_REQUEST_CONFLICT = 'CARD_REFUND_REQUEST_CONFLICT'


class CardRefundError(DomainError, ValueError):
    status = 400
    code = 'CARD_REFUND_INVALID'


def _request_id(value):
    if not isinstance(value, str) or not _REQUEST_ID.fullmatch(value.strip()):
        raise CardRefundError('client_request_id 无效', 400, 'CARD_REFUND_INVALID')
    return value.strip()


def _integer(value, label, *, minimum=0, maximum=MAX_REFUND_FEN):
    if type(value) is not int or not minimum <= value <= maximum:
        raise CardRefundError(f'{label}无效', 400, 'CARD_REFUND_INVALID')
    return value


def _proof(value):
    if not isinstance(value, str) or not _SHA256.fullmatch(value.strip().lower()):
        raise CardRefundError('proof_sha256 必须为有效的 SHA256', 400, 'CARD_REFUND_INVALID')
    return value.strip().lower()


def _normalized_reference(value):
    try:
        masked = mask_external_reference(value)
    except ClosureReturnError as exc:
        raise CardRefundError(str(exc), 400, 'CARD_REFUND_INVALID') from exc
    normalized = unicodedata.normalize('NFKC', value).strip()
    return normalized, masked, hashlib.sha256(normalized.casefold().encode('utf-8')).hexdigest()


def _optional_agreement(value):
    if value is None:
        return ''
    if not isinstance(value, str) or not value.strip():
        raise CardRefundError('退卡协议编号无效', 400, 'CARD_REFUND_INVALID')
    try:
        return mask_external_reference(value)
    except ClosureReturnError as exc:
        raise CardRefundError(str(exc), 400, 'CARD_REFUND_INVALID') from exc


def calculate_refund_amounts(principal_hundredths, fee_mode='NONE', *, fee_rate_bp=None, fee_fixed_fen=None):
    """Compute integer fen amounts and tail for one frozen card principal."""
    principal = _integer(principal_hundredths, 'principal_hundredths', minimum=1,
                         maximum=MAX_PRINCIPAL_HUNDREDTHS)
    if fee_mode not in FEE_POLICIES:
        raise CardRefundError('退卡费用方式无效', 400, 'CARD_REFUND_INVALID')
    tail = principal % COIN_HUNDREDTHS_PER_FEN
    gross = principal // COIN_HUNDREDTHS_PER_FEN
    if fee_mode == 'NONE':
        if fee_rate_bp is not None or fee_fixed_fen is not None:
            raise CardRefundError('无手续费退卡不接受费率或固定额', 400, 'CARD_REFUND_INVALID')
        fee = 0
        rate = fixed = None
    elif fee_mode == 'PERCENT':
        if fee_fixed_fen is not None:
            raise CardRefundError('比例费用方式不接受固定额', 400, 'CARD_REFUND_INVALID')
        rate = _integer(fee_rate_bp, 'fee_rate_bp', minimum=0, maximum=10000)
        fixed = None
        fee = gross * rate // 10000
    else:
        if fee_rate_bp is not None:
            raise CardRefundError('固定费用方式不接受费率', 400, 'CARD_REFUND_INVALID')
        fixed = _integer(fee_fixed_fen, 'fee_fixed_fen', minimum=0, maximum=MAX_REFUND_FEN)
        rate = None
        fee = fixed
    if not 0 <= fee <= gross:
        raise CardRefundError('退卡手续费不能超过应退人民币金额', 400, 'CARD_REFUND_INVALID')
    return {
        'principal_hundredths': principal,
        'tail_hundredths': tail,
        'gross_refund_fen': gross,
        'fee_mode': fee_mode,
        'fee_rate_bp': rate,
        'fee_fixed_fen': fixed,
        'fee_fen': fee,
        'refund_fen': gross - fee,
        'fee_policy': FEE_POLICIES[fee_mode],
    }


def _actor_kind(actor):
    if isinstance(actor, PlatformAccount):
        return 'PLATFORM'
    if isinstance(actor, ClubAccount):
        return 'STAFF'
    raise CardRefundError('操作身份无效', 403, 'CARD_REFUND_FORBIDDEN')


def _actor_key(actor):
    return f'{_actor_kind(actor)}:{actor.pk}'


def _fingerprint(store_id, actor, kind, values):
    from common.canonical_json import digest

    return digest(
        {'store_id': store_id, 'actor_id': _actor_key(actor), 'operation': kind, 'values': values},
        ascii_safe=False,
    )


def _revalidate_actor(actor, store, *, require_closure_phase):
    kind = _actor_kind(actor)
    if kind == 'PLATFORM':
        current = Store.objects.filter(
            pk=store.pk, slug=store.slug, database_alias=store.database_alias,
        ).first()
        if current is None:
            raise CardRefundError('门店身份已变化', 409, 'STORE_IDENTITY_CONFLICT')
        if not platform_may(actor, 'closure:manage', store_slug=current.slug):
            raise CardRefundError('缺少该门店的闭店管理权限', 403, 'PLATFORM_FORBIDDEN')
        active_store = current
    else:
        active = current_store()
        if active is None or active.pk != store.pk or active.slug != store.slug:
            raise CardRefundError('请从所属门店办理店存卡退卡', 403, 'CARD_REFUND_FORBIDDEN')
        if actor._state.adding or actor._state.db != current_database():
            raise CardRefundError('需要本店退卡办理权限', 403, 'CARD_REFUND_FORBIDDEN')
        current_actor = ClubAccount.objects.filter(
            pk=actor.pk, account_type=ClubAccount.AccountType.STAFF,
        ).first()
        if (current_actor is None or not is_console_account(current_actor)
                or 'order:refund' not in get_account_permissions(current_actor)):
            raise CardRefundError('需要本店退卡办理权限', 403, 'CARD_REFUND_FORBIDDEN')
        active_store = store
    if require_closure_phase:
        try:
            state = read_platform_closure(active_store)['status']
        except ClosureError as exc:
            raise CardRefundError(str(exc), exc.status, exc.code) from exc
        if state not in CLOSURE_PHASES:
            raise CardRefundError(
                '仅门店闭店公示期内或待结清阶段可办理店存卡退卡', 409, 'CLOSURE_PHASE_RESTRICTED',
            )


def _prior(request_id, fingerprint, *, kind, actor, case_id=None, lock=False):
    rows = StoreCardRefundEvent.objects.select_related('case')
    if lock:
        rows = rows.select_for_update()
    prior = rows.filter(client_request_id=request_id).first()
    if prior is None:
        return None
    if (prior.kind != kind or prior.actor_id != str(actor.pk)
            or prior.actor_kind != _actor_kind(actor)
            or (case_id is not None and str(prior.case_id) != str(case_id))):
        raise CardRefundError('请求编号已用于其他退卡内容', 409, _REQUEST_CONFLICT)
    if not _SHA256.fullmatch(prior.request_fingerprint or '') or not hmac.compare_digest(
            prior.request_fingerprint, fingerprint):
        raise CardRefundError('请求编号已用于其他退卡内容', 409, _REQUEST_CONFLICT)
    if not isinstance(prior.response, dict):
        raise CardRefundError('原退卡回执待核对，请保留原请求编号', 503, 'CARD_REFUND_HISTORY_INVALID')
    return {**prior.response, 'replayed': True}


def _lock_card(card_id):
    if type(card_id) is not int or not 0 < card_id <= _ID_MAX:
        raise CardRefundError('店存卡编号无效', 400, 'CARD_REFUND_INVALID')
    card = BossCard.objects.select_for_update().filter(pk=card_id).first()
    if card is None:
        raise CardRefundError('店存卡不存在', 404, 'CARD_REFUND_CARD_NOT_FOUND')
    return card


def _initial_case_card_id(case_id):
    initial = StoreCardRefundCase.objects.filter(pk=case_id).only('card_id').first()
    if initial is None:
        raise CardRefundError('退卡单不存在', 404, 'CARD_REFUND_NOT_FOUND')
    return initial.card_id


def _unsettled_order_blocker(card):
    payments = list(StoreCardOrderPayment.objects.filter(card=card).select_related('order').order_by('pk'))
    for payment in payments:
        order = payment.order
        if order.status in (Order.Status.PENDING, Order.Status.GRABBED, Order.Status.IN_SERVICE):
            return '店存卡关联订单尚未完成，请先结清该订单后再办理退卡'
        if order.status == Order.Status.COMPLETED and order.settled_at is None:
            return '店存卡关联订单收益尚未结清，请先结清后再办理退卡'
        if OrderProvider.objects.filter(order=order, settled_at__isnull=True).exists():
            return '店存卡关联订单陪玩份额尚未结清，请先结清后再办理退卡'
        if AfterSale.objects.filter(order=order, status='OPEN').exists():
            return '店存卡关联订单存在处理中的售后，请结案后再办理退卡'
        refunds = list(order.refund_records.order_by('pk'))
        if refunds:
            if order.payment_status not in (Order.PaymentStatus.REFUNDED, Order.PaymentStatus.PARTIALLY_REFUNDED):
                return '店存卡关联订单存在未完成退款记录，请核对退款后再办理退卡'
            for refund in refunds:
                if (refund.customer_transaction_id is None
                        and not StoreCardOrderReturn.objects.filter(refund=refund).exists()):
                    return '店存卡关联订单存在未完成退款记录，请核对退款后再办理退卡'
        elif order.payment_status in (Order.PaymentStatus.REFUNDED, Order.PaymentStatus.PARTIALLY_REFUNDED):
            return '店存卡关联订单退款状态待核对，暂不能办理退卡'
        if order.status == Order.Status.CANCELLED and order.payment_status != Order.PaymentStatus.REFUNDED:
            return '店存卡关联订单已取消但退款尚未完成，请核对后再办理退卡'
    return None


def _case_row(case):
    return {
        'case_id': str(case.pk),
        'card_id': case.card_id,
        'boss_id': case.boss_id,
        'store_slug': case.store_slug,
        'business_cycle': case.business_cycle,
        'status': case.status,
        'principal_hundredths': case.principal_hundredths,
        'tail_hundredths': case.tail_hundredths,
        'gross_refund_fen': case.gross_refund_fen,
        'fee_mode': case.fee_mode,
        'fee_rate_bp': case.fee_rate_bp,
        'fee_fixed_fen': case.fee_fixed_fen,
        'fee_fen': case.fee_fen,
        'refund_fen': case.refund_fen,
        'fee_policy': case.fee_policy,
        'terms_snapshot': case.terms_snapshot,
        'version': case.version,
        'prepared_by': case.prepared_by,
        'prepared_at': case.prepared_at.isoformat(),
        'refund_paid_fen': case.refund_paid_fen,
        'refund_reference_masked': case.refund_reference_masked,
        'proof_sha256': case.proof_sha256,
        'refund_occurred_at': case.refund_occurred_at.isoformat() if case.refund_occurred_at else None,
        'paid_by': case.paid_by or None,
        'paid_at': case.paid_at.isoformat() if case.paid_at else None,
        'released_by': case.released_by or None,
        'released_at': case.released_at.isoformat() if case.released_at else None,
        'release_reason': case.release_reason or None,
        'created_at': case.created_at.isoformat(),
        'updated_at': case.updated_at.isoformat(),
    }


def owner_refund_row(case):
    return {
        'case_id': str(case.pk),
        'card_id': case.card_id,
        'status': case.status,
        'refund_status': case.status,
        'principal_hundredths': case.principal_hundredths,
        'tail_hundredths': case.tail_hundredths,
        'gross_refund_fen': case.gross_refund_fen,
        'fee_mode': case.fee_mode,
        'fee_fen': case.fee_fen,
        'refund_fen': case.refund_fen,
        'fee_policy': case.fee_policy,
        'refund_paid_fen': case.refund_paid_fen,
        'refund_reference_masked': case.refund_reference_masked,
        'refund_occurred_at': case.refund_occurred_at.isoformat() if case.refund_occurred_at else None,
        'created_at': case.created_at.isoformat(),
        'paid_at': case.paid_at.isoformat() if case.paid_at else None,
    }


def card_refund_case_row(case):
    return _case_row(case)


def card_refund_case_detail(case_id):
    case = StoreCardRefundCase.objects.filter(pk=case_id).first()
    if case is None:
        raise CardRefundError('退卡单不存在', 404, 'CARD_REFUND_NOT_FOUND')
    events = list(case.events.order_by('created_at', 'id'))
    return {**card_refund_case_row(case), 'events': [{
        'event_id': str(event.pk), 'kind': event.kind,
        'client_request_id': event.client_request_id,
        'actor_id': event.actor_id, 'actor_kind': event.actor_kind,
        'from_status': event.from_status, 'to_status': event.to_status,
        'detail': event.detail, 'created_at': event.created_at.isoformat(),
    } for event in events]}


def card_refund_case_list(*, card_id=None, page=1, page_size=20):
    if type(page) is not int or not 1 <= page <= 100000:
        raise CardRefundError('分页参数无效', 400, 'CARD_REFUND_INVALID')
    if type(page_size) is not int or not 1 <= page_size <= 100:
        raise CardRefundError('分页参数无效', 400, 'CARD_REFUND_INVALID')
    rows = StoreCardRefundCase.objects.order_by('-created_at', '-id')
    if card_id is not None:
        rows = rows.filter(card_id=_integer(card_id, 'card_id', minimum=1, maximum=_ID_MAX))
    total = rows.count()
    counts = {'FROZEN': 0, 'PAID': 0, 'RELEASED': 0}
    count_rows = StoreCardRefundCase.objects.values_list('status', flat=True)
    if card_id is not None:
        count_rows = count_rows.filter(card_id=card_id)
    for status in count_rows:
        counts[status] = counts.get(status, 0) + 1
    cases = rows[(page - 1) * page_size:page * page_size]
    return {
        'list': [_case_row(case) for case in cases],
        'total': total,
        'page': page,
        'page_size': page_size,
        'has_more': page * page_size < total,
        'summary': {'counts': counts},
    }


def _platform_audit(actor, store, case, action, event, detail):
    if not isinstance(actor, PlatformAccount):
        return
    PlatformAuditEvent.objects.create(
        account=actor, action=f'store_card_refund.{action}', target_store_slug=store.slug,
        target_type='store_card_refund_event', target_id=str(event.pk),
        detail={
            'case_id': str(case.pk), 'card_id': case.card_id, 'boss_id': case.boss_id,
            'event_id': str(event.pk), 'action': action, 'client_request_id': event.client_request_id,
            'store_slug': store.slug, 'refund_fen': case.refund_fen, 'fee_fen': case.fee_fen,
            'tail_hundredths': case.tail_hundredths, **detail,
        },
    )


def _audit_case(actor, store, case, action, before, after, event, detail):
    _audit(
        actor, 'store_card_refund', case.pk, action=action, before=before, after=after,
        store_slug=store.slug, event_id=str(event.pk), client_request_id=event.client_request_id,
        **detail,
    )
    _platform_audit(actor, store, case, action, event, detail)


def prepare_card_refund(actor, store, data):
    required = {'card_id', 'expected_principal_hundredths', 'client_request_id'}
    optional = {'fee_mode', 'fee_rate_bp', 'fee_fixed_fen', 'agreement_reference'}
    if not isinstance(data, Mapping) or not required.issubset(set(data)) or set(data) - required - optional:
        raise CardRefundError('请严格填写店存卡编号、预期剩余本金、费用和请求编号')
    card_id = _integer(data['card_id'], 'card_id', minimum=1, maximum=_ID_MAX)
    expected = _integer(
        data['expected_principal_hundredths'], 'expected_principal_hundredths',
        minimum=1, maximum=MAX_PRINCIPAL_HUNDREDTHS,
    )
    request_id = _request_id(data['client_request_id'])
    fee_mode = data.get('fee_mode', 'NONE')
    if not isinstance(fee_mode, str) or fee_mode not in FEE_POLICIES:
        raise CardRefundError('退卡费用方式无效', 400, 'CARD_REFUND_INVALID')
    if fee_mode == 'NONE':
        if 'fee_rate_bp' in data or 'fee_fixed_fen' in data:
            raise CardRefundError('无手续费退卡不接受费率或固定额', 400, 'CARD_REFUND_INVALID')
        fee_rate_bp = fee_fixed_fen = None
    elif fee_mode == 'PERCENT':
        if 'fee_fixed_fen' in data or 'fee_rate_bp' not in data:
            raise CardRefundError('比例费用须仅填写 fee_rate_bp', 400, 'CARD_REFUND_INVALID')
        fee_rate_bp = _integer(data['fee_rate_bp'], 'fee_rate_bp', minimum=0, maximum=10000)
        fee_fixed_fen = None
    else:
        if 'fee_rate_bp' in data or 'fee_fixed_fen' not in data:
            raise CardRefundError('固定费用须仅填写 fee_fixed_fen', 400, 'CARD_REFUND_INVALID')
        fee_rate_bp = None
        fee_fixed_fen = _integer(data['fee_fixed_fen'], 'fee_fixed_fen', minimum=0, maximum=MAX_REFUND_FEN)
    agreement_masked = _optional_agreement(data.get('agreement_reference'))
    values = {
        'card_id': card_id, 'expected_principal_hundredths': expected, 'fee_mode': fee_mode,
        'fee_rate_bp': fee_rate_bp, 'fee_fixed_fen': fee_fixed_fen,
        'agreement_reference_masked': agreement_masked,
    }
    fingerprint = _fingerprint(store.pk, actor, 'PREPARED', values)
    try:
        with store_context(store), transaction.atomic():
            card = _lock_card(card_id)
            prior = _prior(request_id, fingerprint, kind='PREPARED', actor=actor, lock=True)
            _revalidate_actor(actor, store, require_closure_phase=True)
            if prior:
                return prior, False, None
            if card.status != BossCard.Status.ACTIVE:
                raise CardRefundError('仅正常使用的店存卡可办理退卡', 409, 'CARD_REFUND_STATE_CONFLICT')
            if StoreCardRefundCase.objects.select_for_update().filter(
                    card=card, active_key='ACTIVE').exists():
                raise CardRefundError('该店存卡已有办理中的退卡单', 409, 'CARD_REFUND_CASE_CONFLICT')
            boss = ClubAccount.objects.filter(
                pk=card.boss_id, account_type=ClubAccount.AccountType.BOSS,
            ).first()
            if boss is None:
                raise CardRefundError('店存卡持卡人不存在或类型已变化', 409, 'CARD_REFUND_BOSS_REVIEW')
            principal = card.principal_hundredths
            if principal <= 0:
                raise CardRefundError('店存卡暂无可退未消费本金', 409, 'CARD_REFUND_EMPTY')
            if principal != expected:
                raise CardRefundError('店存卡剩余本金已变化，请重新核对', 409,
                                      'CARD_REFUND_EXPECTATION_CONFLICT')
            try:
                verify_card_balance(card, boss.business_cycle)
            except ValueError as exc:
                raise CardRefundError(str(exc), 409, 'CARD_REFUND_BALANCE_REVIEW') from exc
            try:
                require_no_bank_reversal_on_card(card.pk)
            except ValueError as exc:
                raise CardRefundError('本卡有银行冲正待财务核对，暂不能办理退卡', 409,
                                      'CARD_REFUND_BANK_REVERSAL_REVIEW') from exc
            blocker = _unsettled_order_blocker(card)
            if blocker:
                raise CardRefundError(blocker, 409, 'CARD_REFUND_ORDER_UNSETTLED')
            amounts = calculate_refund_amounts(
                principal, fee_mode, fee_rate_bp=fee_rate_bp, fee_fixed_fen=fee_fixed_fen,
            )
            terms = card.opening_terms()
            terms_snapshot = {
                'store_slug': store.slug,
                'card_id': card.pk,
                'boss_id': boss.pk,
                'business_cycle': boss.business_cycle,
                'opening_terms': {
                    'tier_id': terms.tier_id, 'tier_version': terms.tier_version,
                    'price_rate': terms.price_rate,
                    'eligible_service_ids': sorted(terms.eligible_service_ids),
                },
                'agreement_reference_masked': agreement_masked,
                **amounts,
                'growth_or_perks_reversed': False,
                'tail_retained_by_store': True,
                'channel': 'OFFLINE_BANK_RMB',
            }
            changed = BossCard.objects.filter(
                pk=card.pk, status=BossCard.Status.ACTIVE, principal_hundredths=principal,
            ).update(status=BossCard.Status.FROZEN)
            if changed != 1:
                raise CardRefundError('店存卡状态发生并发变化，请重新核对', 409,
                                      'CARD_REFUND_CONCURRENCY_CONFLICT')
            now = timezone.now()
            case = StoreCardRefundCase.objects.create(
                card=card, boss=boss, store_slug=store.slug, business_cycle=boss.business_cycle,
                status=StoreCardRefundCase.Status.FROZEN, active_key='ACTIVE', version=1,
                prepared_by=str(actor.pk), prepared_at=now, terms_snapshot=terms_snapshot, **amounts,
            )
            row = _case_row(case)
            response = {**row, 'replayed': False}
            detail = {
                'card_id': card.pk, 'boss_id': boss.pk, 'principal_hundredths': principal,
                'expected_principal_hundredths': expected, **amounts,
                'agreement_reference_masked': agreement_masked,
                'card_status_before': 'ACTIVE', 'card_status_after': 'FROZEN',
            }
            event = StoreCardRefundEvent.objects.create(
                case=case, kind=StoreCardRefundEvent.Kind.PREPARED, client_request_id=request_id,
                request_fingerprint=fingerprint, actor_id=str(actor.pk), actor_kind=_actor_kind(actor),
                from_status='ACTIVE', to_status='FROZEN', detail=detail, response=response,
            )
            _audit_case(
                actor, store, case, 'prepared',
                before={'card_status': 'ACTIVE', 'principal_hundredths': principal},
                after={'card_status': 'FROZEN', 'principal_hundredths': principal,
                       'case_status': 'FROZEN'},
                event=event, detail={
                    'card_id': card.pk, 'principal_hundredths': principal,
                    'fee_policy': case.fee_policy, 'gross_refund_fen': case.gross_refund_fen,
                    'fee_fen': case.fee_fen, 'refund_fen': case.refund_fen,
                    'tail_hundredths': case.tail_hundredths,
                },
            )
            return response, True, event.pk
    except IntegrityError as exc:
        raise CardRefundError('退卡单或请求编号发生竞争，请用原请求编号核对', 409,
                              'CARD_REFUND_CONCURRENCY_CONFLICT') from exc


def record_card_refund_payment(actor, store, case_id, data):
    if not isinstance(data, Mapping) or set(data) != {
        'amount_fen', 'external_reference', 'proof_sha256', 'occurred_at', 'client_request_id',
    }:
        raise CardRefundError('请严格填写实付金额、外部编号、凭证摘要、发生时间和请求编号')
    amount = _integer(data['amount_fen'], 'amount_fen', minimum=0, maximum=MAX_REFUND_FEN)
    normalized_reference, masked, reference_digest = _normalized_reference(data['external_reference'])
    proof = _proof(data['proof_sha256'])
    occurred_at = data['occurred_at']
    if not isinstance(occurred_at, datetime) or timezone.is_naive(occurred_at):
        raise CardRefundError('occurred_at 必须包含时区', 400, 'CARD_REFUND_INVALID')
    occurred_at = occurred_at.astimezone(datetime_timezone.utc)
    request_id = _request_id(data['client_request_id'])
    values = {
        'case_id': str(case_id), 'amount_fen': amount, 'external_reference': normalized_reference,
        'proof_sha256': proof, 'occurred_at': occurred_at.isoformat(),
    }
    fingerprint = _fingerprint(store.pk, actor, 'PAYMENT_RECORDED', values)
    try:
        with store_context(store), transaction.atomic():
            card = _lock_card(_initial_case_card_id(case_id))
            case = StoreCardRefundCase.objects.select_for_update().filter(pk=case_id, card=card).first()
            if case is None:
                raise CardRefundError('退卡单不存在', 404, 'CARD_REFUND_NOT_FOUND')
            prior = _prior(request_id, fingerprint, kind='PAYMENT_RECORDED', actor=actor,
                           case_id=case.pk, lock=True)
            _revalidate_actor(actor, store, require_closure_phase=True)
            if prior:
                return prior, False, None
            if case.status != StoreCardRefundCase.Status.FROZEN:
                raise CardRefundError('仅冻结办理中的退卡单可登记实付', 409, 'CARD_REFUND_STATE_CONFLICT')
            if amount != case.refund_fen:
                raise CardRefundError('实付金额须等于应退人民币金额', 409, 'CARD_REFUND_AMOUNT_CONFLICT')
            if StoreCardRefundCase.objects.filter(
                    refund_reference_sha256=reference_digest).exclude(pk=case.pk).exists():
                raise CardRefundError('此线下实付编号已用于其他退卡单', 409,
                                      'CARD_REFUND_REFERENCE_CONFLICT')
            if (card.status != BossCard.Status.FROZEN
                    or card.principal_hundredths != case.principal_hundredths):
                raise CardRefundError('店存卡冻结本金或状态待核对', 409, 'CARD_REFUND_CARD_STATE_REVIEW')
            try:
                require_no_bank_reversal_on_card(card.pk)
            except ValueError as exc:
                raise CardRefundError('本卡有银行冲正待财务核对，暂不能登记退卡实付', 409,
                                      'CARD_REFUND_BANK_REVERSAL_REVIEW') from exc
            now = timezone.now()
            changed = BossCard.objects.filter(
                pk=card.pk, status=BossCard.Status.FROZEN,
                principal_hundredths=case.principal_hundredths,
            ).update(principal_hundredths=0, status=BossCard.Status.CLOSED)
            if changed != 1:
                raise CardRefundError('店存卡状态发生并发变化，请重新核对', 409,
                                      'CARD_REFUND_CONCURRENCY_CONFLICT')
            changed = StoreCardRefundCase.objects.filter(
                pk=case.pk, status=StoreCardRefundCase.Status.FROZEN, version=case.version,
            ).update(
                status=StoreCardRefundCase.Status.PAID, active_key=None, version=case.version + 1,
                refund_paid_fen=amount, refund_reference_masked=masked,
                refund_reference_sha256=reference_digest, proof_sha256=proof,
                refund_occurred_at=occurred_at, paid_by=str(actor.pk), paid_at=now,
                updated_at=now,
            )
            if changed != 1:
                raise CardRefundError('退卡实付登记发生并发变化，请核对原事件', 409,
                                      'CARD_REFUND_CONCURRENCY_CONFLICT')
            case.refresh_from_db()
            response = {**_case_row(case), 'replayed': False}
            detail = {
                'card_id': card.pk, 'amount_fen': amount, 'refund_fen': case.refund_fen,
                'fee_fen': case.fee_fen, 'tail_hundredths': case.tail_hundredths,
                'principal_hundredths': case.principal_hundredths,
                'refund_reference_masked': masked,
                'refund_reference_sha256': reference_digest,
                'proof_sha256': proof, 'occurred_at': occurred_at.isoformat(),
                'card_status_before': 'FROZEN', 'card_status_after': 'CLOSED',
                'principal_before_hundredths': case.principal_hundredths,
                'principal_after_hundredths': 0,
            }
            event = StoreCardRefundEvent.objects.create(
                case=case, kind=StoreCardRefundEvent.Kind.PAYMENT_RECORDED,
                client_request_id=request_id, request_fingerprint=fingerprint,
                actor_id=str(actor.pk), actor_kind=_actor_kind(actor),
                from_status='FROZEN', to_status='PAID', detail=detail, response=response,
            )
            _audit_case(
                actor, store, case, 'payment_recorded',
                before={'card_status': 'FROZEN', 'principal_hundredths': case.principal_hundredths,
                        'case_status': 'FROZEN'},
                after={'card_status': 'CLOSED', 'principal_hundredths': 0, 'case_status': 'PAID'},
                event=event, detail={
                    'card_id': card.pk, 'amount_fen': amount,
                    'refund_reference_masked': masked, 'refund_reference_sha256': reference_digest,
                    'proof_sha256': proof, 'fee_fen': case.fee_fen,
                    'refund_fen': case.refund_fen, 'tail_hundredths': case.tail_hundredths,
                },
            )
            return response, True, event.pk
    except IntegrityError as exc:
        raise CardRefundError('退卡实付登记发生竞争，请用原请求编号核对', 409,
                              'CARD_REFUND_CONCURRENCY_CONFLICT') from exc


def release_card_refund(actor, store, case_id, data):
    if not isinstance(data, Mapping) or set(data) != {'reason', 'client_request_id'}:
        raise CardRefundError('请严格填写解除原因和请求编号')
    reason = data['reason']
    if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 500:
        raise CardRefundError('请填写 500 字以内的解除原因')
    reason = reason.strip()
    request_id = _request_id(data['client_request_id'])
    fingerprint = _fingerprint(store.pk, actor, 'RELEASED', {'case_id': str(case_id), 'reason': reason})
    try:
        with store_context(store), transaction.atomic():
            card = _lock_card(_initial_case_card_id(case_id))
            case = StoreCardRefundCase.objects.select_for_update().filter(pk=case_id, card=card).first()
            if case is None:
                raise CardRefundError('退卡单不存在', 404, 'CARD_REFUND_NOT_FOUND')
            prior = _prior(request_id, fingerprint, kind='RELEASED', actor=actor, case_id=case.pk, lock=True)
            _revalidate_actor(actor, store, require_closure_phase=False)
            if prior:
                return prior, False, None
            if case.status != StoreCardRefundCase.Status.FROZEN:
                raise CardRefundError('已实付或非冻结退卡单不可解除', 409, 'CARD_REFUND_STATE_CONFLICT')
            if (card.status != BossCard.Status.FROZEN
                    or card.principal_hundredths != case.principal_hundredths):
                raise CardRefundError('店存卡冻结本金或状态待核对', 409, 'CARD_REFUND_CARD_STATE_REVIEW')
            now = timezone.now()
            changed = BossCard.objects.filter(
                pk=card.pk, status=BossCard.Status.FROZEN,
                principal_hundredths=case.principal_hundredths,
            ).update(status=BossCard.Status.ACTIVE)
            if changed != 1:
                raise CardRefundError('店存卡状态发生并发变化，请重新核对', 409,
                                      'CARD_REFUND_CONCURRENCY_CONFLICT')
            changed = StoreCardRefundCase.objects.filter(
                pk=case.pk, status=StoreCardRefundCase.Status.FROZEN, version=case.version,
            ).update(
                status=StoreCardRefundCase.Status.RELEASED, active_key=None, version=case.version + 1,
                released_by=str(actor.pk), released_at=now, release_reason=reason, updated_at=now,
            )
            if changed != 1:
                raise CardRefundError('解除冻结发生并发变化，请核对原事件', 409,
                                      'CARD_REFUND_CONCURRENCY_CONFLICT')
            case.refresh_from_db()
            response = {**_case_row(case), 'replayed': False}
            event = StoreCardRefundEvent.objects.create(
                case=case, kind=StoreCardRefundEvent.Kind.RELEASED,
                client_request_id=request_id, request_fingerprint=fingerprint,
                actor_id=str(actor.pk), actor_kind=_actor_kind(actor),
                from_status='FROZEN', to_status='RELEASED',
                detail={
                    'reason': reason, 'card_id': card.pk,
                    'principal_hundredths': case.principal_hundredths,
                    'card_status_before': 'FROZEN', 'card_status_after': 'ACTIVE',
                },
                response=response,
            )
            _audit_case(
                actor, store, case, 'released',
                before={'card_status': 'FROZEN', 'principal_hundredths': case.principal_hundredths,
                        'case_status': 'FROZEN'},
                after={'card_status': 'ACTIVE', 'principal_hundredths': case.principal_hundredths,
                       'case_status': 'RELEASED'},
                event=event, detail={
                    'card_id': card.pk, 'reason': reason,
                    'principal_hundredths': case.principal_hundredths,
                },
            )
            return response, True, event.pk
    except IntegrityError as exc:
        raise CardRefundError('解除冻结发生竞争，请用原请求编号核对', 409,
                              'CARD_REFUND_CONCURRENCY_CONFLICT') from exc


def owned_card_refund_rows(owner, card_id):
    if type(card_id) is not int or not 0 < card_id <= _ID_MAX:
        raise BossCard.DoesNotExist('店存卡不存在')
    card = BossCard.objects.filter(pk=card_id, boss_id=owner.pk).first()
    if card is None:
        raise BossCard.DoesNotExist('店存卡不存在')
    cases = StoreCardRefundCase.objects.filter(card=card).order_by('created_at', 'id')
    return [owner_refund_row(case) for case in cases]
