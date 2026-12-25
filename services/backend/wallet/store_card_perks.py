"""PC06/PC07 store-card promised perks: owner claim, staff redeem and extension."""
import logging
import re
from datetime import timedelta

from django.utils import timezone

from club_accounts.models import ClubAccount
from common.canonical_json import digest
from console.permissions import get_account_permissions, is_console_account
from site_messages.utils import create_cycle_message
from stores.context import current_database
from stores.db import transaction
from wallet.store_card_models import BossCard, _audit
from wallet.store_card_perk_models import (
    MAX_CLAIM_WINDOW_DAYS, MAX_PERK_QUANTITY, StoreCardPerk, StoreCardPerkEvent,
    normalize_promised_perks,
)

logger = logging.getLogger(__name__)

PERK_FULFILL_PERMISSION = 'engagement:fulfill'
REQUEST_ID_RE = re.compile(r'[A-Za-z0-9_-]{8,64}')


class PerkRuleError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def perk_status(perk, *, now=None):
    now = now or timezone.now()
    if perk.redeemed_quantity >= perk.total_quantity:
        return 'REDEEMED'
    if perk.expires_at <= now:
        return 'EXPIRED'
    if perk.claimed_quantity < perk.total_quantity:
        return 'AVAILABLE'
    return 'CLAIMED'


def serialize_perk(perk, *, now=None):
    return {
        'id': perk.pk,
        'card_id': perk.card_id,
        'key': perk.key,
        'kind': perk.kind,
        'title': perk.title,
        'service_id': perk.service_id,
        'total_quantity': perk.total_quantity,
        'claimed_quantity': perk.claimed_quantity,
        'redeemed_quantity': perk.redeemed_quantity,
        'claim_window_days': perk.claim_window_days,
        'available_at': perk.available_at.isoformat(),
        'notified_at': perk.notified_at.isoformat() if perk.notified_at else None,
        'expires_at': perk.expires_at.isoformat(),
        'status': perk_status(perk, now=now),
        'version': perk.version,
    }


def clean_request_id(value):
    if not isinstance(value, str) or not REQUEST_ID_RE.fullmatch(value):
        raise PerkRuleError(400, 'VALIDATION_ERROR', '请求编号须为 8 至 64 位字母数字或短横线、下划线')
    return value


def clean_quantity(value, *, label='数量'):
    if type(value) is not int or not 1 <= value <= MAX_PERK_QUANTITY:
        raise PerkRuleError(400, 'VALIDATION_ERROR', f'{label}须为有效正整数')
    return value


def clean_expected_version(value):
    if type(value) is not int or not 1 <= value <= 2_147_483_647:
        raise PerkRuleError(400, 'VALIDATION_ERROR', '版本号无效')
    return value


def clean_note(value, *, required=False, maximum=200):
    if not isinstance(value, str) or len(value.strip()) > maximum:
        raise PerkRuleError(400, 'VALIDATION_ERROR', f'说明须为不超过 {maximum} 字的文本')
    text = value.strip()
    if required and len(text) < 2:
        raise PerkRuleError(400, 'VALIDATION_ERROR', '请填写至少 2 字的核实说明')
    return text


def _fingerprint(action, actor_id, card_id, perk_id, quantity, days, note, reason_source='STORE'):
    return digest(
        ['store-card-perk', action, actor_id, card_id, perk_id, quantity, days, note, reason_source],
        ascii_safe=False,
    )


def _snapshot(perk):
    return {
        'version': perk.version,
        'total_quantity': perk.total_quantity,
        'claimed_quantity': perk.claimed_quantity,
        'redeemed_quantity': perk.redeemed_quantity,
        'expires_at': perk.expires_at.isoformat(),
    }


def _schedule_owner_notice(owner_id, owner_cycle, perk_id, *, title, preview):
    def send():
        try:
            message = create_cycle_message(
                recipient_account_id=owner_id,
                recipient_business_cycle=owner_cycle,
                title=title, preview=preview, msg_type='SYSTEM', action_url='',
            )
            if message is None:
                logger.warning('店存卡承诺权益操作通知未送达 perk_id=%s owner_id=%s', perk_id, owner_id)
        except Exception:
            logger.exception('店存卡承诺权益操作通知失败 perk_id=%s', perk_id)

    # stores.db.transaction.on_commit restores store_context and supports robust=True.
    transaction.on_commit(send, robust=True)


def create_opening_perks_for_card(card, *, now, operator_id, operator_cycle):
    """Create perk quotas inside opening transaction; settle notice/window after commit."""
    perks_snapshot = normalize_promised_perks(card.opening_perks or [])
    if not perks_snapshot:
        return []
    if StoreCardPerk.objects.filter(card_id=card.pk).exists():
        return list(StoreCardPerk.objects.filter(card_id=card.pk).order_by('pk'))
    rows = []
    for item in perks_snapshot:
        rows.append(StoreCardPerk.objects.create(
            card_id=card.pk, key=item['key'], kind=item['kind'], title=item['title'],
            service_id=item['service_id'], total_quantity=item['quantity'],
            claim_window_days=item['claim_window_days'], available_at=now, notified_at=None,
            expires_at=now + timedelta(days=item['claim_window_days']),
        ))
    owner_id = card.boss_id
    card_pk = card.pk
    preview = f'您的店存卡包含 {len(perks_snapshot)} 项卡面承诺权益，请在有效期内申请使用。'

    def deliver_opening_notice():
        try:
            with transaction.atomic():
                # Lock order stays account -> perk; owner lock already held by this tx for create_cycle_message.
                owner = ClubAccount.objects.select_for_update().filter(pk=owner_id).first()
                if owner is None or not owner.is_active or not owner.license_membership_active:
                    logger.warning('店存卡承诺权益开卡通知未送达：持卡人不在店 card_id=%s', card_pk)
                    return
                locked_rows = list(StoreCardPerk.objects.select_for_update().filter(
                    card_id=card_pk, notified_at__isnull=True,
                ).order_by('pk'))
                if not locked_rows:
                    return
                message = create_cycle_message(
                    recipient_account_id=owner.pk,
                    recipient_business_cycle=owner.business_cycle,
                    title='店存卡承诺权益已可领取',
                    preview=preview, msg_type='SYSTEM', action_url='',
                )
                if message is None:
                    logger.warning('店存卡承诺权益开卡通知写入未成功 card_id=%s', card_pk)
                    return
                notified_at = message.created_at
                for row in locked_rows:
                    shift = notified_at - row.available_at
                    row.notified_at = notified_at
                    if shift > timedelta(0):
                        row.expires_at = row.expires_at + shift
                    row.save(update_fields=['notified_at', 'expires_at', 'updated_at'])
                    StoreCardPerkEvent.objects.create(
                        perk_id=row.pk, action=StoreCardPerkEvent.Action.NOTIFY, quantity=0, days=0,
                        client_request_id=f'opening-notify:{row.pk}',
                        request_fingerprint=digest(['store-card-perk-notify', row.pk, notified_at.isoformat()],
                                                   ascii_safe=False),
                        actor_id=operator_id, actor_cycle=operator_cycle,
                        note='开卡承诺权益通知送达并起算申请期限',
                        snapshot={'notified_at': notified_at.isoformat(), 'after': _snapshot(row)},
                    )
        except Exception:
            # Business opening is already committed: never surface an error to the cashier after commit.
            logger.exception('店存卡承诺权益开卡通知提交后处理失败 card_id=%s', card_pk)

    # stores.db.transaction.on_commit restores store_context and supports robust=True.
    transaction.on_commit(deliver_opening_notice, robust=True)
    return rows


def _lock_card_and_perk(card_id, perk_id, *, boss_id=None):
    cards = BossCard.objects.select_for_update().filter(pk=card_id)
    if boss_id is not None:
        cards = cards.filter(boss_id=boss_id)
    card = cards.first()
    if card is None:
        raise PerkRuleError(404, 'NOT_FOUND', '店存卡不存在')
    perk = StoreCardPerk.objects.select_for_update().filter(pk=perk_id, card_id=card.pk).first()
    if perk is None:
        raise PerkRuleError(404, 'NOT_FOUND', '店存卡承诺权益不存在')
    return card, perk


def _existing_event(perk, action, client_request_id, fingerprint, actor_id):
    event = StoreCardPerkEvent.objects.filter(
        perk_id=perk.pk, action=action, client_request_id=client_request_id,
    ).first()
    if event is None:
        return None
    if event.request_fingerprint != fingerprint or event.actor_id != actor_id:
        raise PerkRuleError(409, 'REQUEST_ID_CONFLICT', '请求编号已用于其他承诺权益操作')
    return event


def claim_store_card_perk(*, account, card_id, perk_id, quantity, expected_version, client_request_id, note='', token_business_cycle):
    quantity = clean_quantity(quantity)
    expected_version = clean_expected_version(expected_version)
    client_request_id = clean_request_id(client_request_id)
    note = clean_note(note)
    with transaction.atomic():
        # Lock order matches issuance: account -> card -> perk.
        actor = ClubAccount.objects.select_for_update().filter(pk=account.pk).first()
        if actor is None or not actor.is_active:
            raise PerkRuleError(409, 'STORE_CARD_PERK_ACCOUNT_CHANGED', '老板账号状态已变化，请重新登录')
        card, perk = _lock_card_and_perk(card_id, perk_id, boss_id=actor.pk)
        fingerprint = _fingerprint('CLAIM', actor.pk, card.pk, perk_id, quantity, 0, note)
        existing = _existing_event(perk, StoreCardPerkEvent.Action.CLAIM, client_request_id, fingerprint, actor.pk)
        if existing is not None:
            return perk, existing, True
        if not actor.can_login or actor.business_cycle != token_business_cycle:
            raise PerkRuleError(409, 'STORE_CARD_PERK_ACCOUNT_CHANGED', '老板账号周期已变化，请重新登录')
        now = timezone.now()
        if card.status != BossCard.Status.ACTIVE:
            raise PerkRuleError(400, 'STORE_CARD_PERK_UNAVAILABLE', '店存卡当前状态不能申请承诺权益')
        if perk.expires_at <= now:
            raise PerkRuleError(400, 'STORE_CARD_PERK_EXPIRED', '该承诺权益已过申请期限，可联系门店按原因顺延')
        if perk.version != expected_version:
            raise PerkRuleError(409, 'STORE_CARD_PERK_VERSION_CONFLICT', '承诺权益状态已变化，请刷新后重试')
        if quantity > perk.total_quantity - perk.claimed_quantity:
            raise PerkRuleError(400, 'STORE_CARD_PERK_QUANTITY_INVALID', '申请数量超过剩余可申请份额')
        before = _snapshot(perk)
        perk.claimed_quantity += quantity
        perk.version += 1
        perk.save(update_fields=['claimed_quantity', 'version', 'updated_at'])
        event = StoreCardPerkEvent.objects.create(
            perk_id=perk.pk, action=StoreCardPerkEvent.Action.CLAIM, quantity=quantity, days=0,
            client_request_id=client_request_id, request_fingerprint=fingerprint,
            actor_id=actor.pk, actor_cycle=actor.business_cycle, note=note,
            snapshot={'before': before, 'after': _snapshot(perk)},
        )
    return perk, event, False


def _require_staff(staff_account):
    # Locked before any card row, matching bank staff lock order (account -> card).
    actor = ClubAccount.objects.select_for_update().filter(pk=staff_account.pk).first()
    if (actor is None or actor._state.db != current_database() or not is_console_account(actor)
            or PERK_FULFILL_PERMISSION not in get_account_permissions(actor)):
        raise PerkRuleError(403, 'FORBIDDEN', '需要店存卡承诺权益交付权限')
    return actor


def redeem_store_card_perk(*, staff_account, perk_id, quantity, expected_version, client_request_id, note):
    quantity = clean_quantity(quantity)
    expected_version = clean_expected_version(expected_version)
    client_request_id = clean_request_id(client_request_id)
    note = clean_note(note, required=True, maximum=200)
    with transaction.atomic():
        card_id = StoreCardPerk.objects.filter(pk=perk_id).values_list('card_id', flat=True).first()
        if card_id is None:
            raise PerkRuleError(404, 'NOT_FOUND', '店存卡承诺权益不存在')
        actor = _require_staff(staff_account)
        card, perk = _lock_card_and_perk(card_id, perk_id)
        fingerprint = _fingerprint('REDEEM', actor.pk, card.pk, perk_id, quantity, 0, note)
        existing = _existing_event(perk, StoreCardPerkEvent.Action.REDEEM, client_request_id, fingerprint, actor.pk)
        if existing is not None:
            return perk, existing, True
        if perk.version != expected_version:
            raise PerkRuleError(409, 'STORE_CARD_PERK_VERSION_CONFLICT', '承诺权益状态已变化，请刷新后重试')
        pending_claimed = perk.claimed_quantity - perk.redeemed_quantity
        if quantity > pending_claimed:
            raise PerkRuleError(400, 'STORE_CARD_PERK_QUANTITY_INVALID', '核销数量不能超过已申请未核销份额')
        before = _snapshot(perk)
        perk.redeemed_quantity += quantity
        perk.version += 1
        perk.save(update_fields=['redeemed_quantity', 'version', 'updated_at'])
        event = StoreCardPerkEvent.objects.create(
            perk_id=perk.pk, action=StoreCardPerkEvent.Action.REDEEM, quantity=quantity, days=0,
            client_request_id=client_request_id, request_fingerprint=fingerprint,
            actor_id=actor.pk, actor_cycle=actor.business_cycle, note=note,
            snapshot={'before': before, 'after': _snapshot(perk)},
        )
        _audit(actor, 'store-card-perk', perk.pk, action='redeem', before=before, after=_snapshot(perk),
               quantity=quantity, note=note, card_id=card.pk, event_id=event.pk)
        owner_id, title, preview = (
            card.boss_id,
            '店存卡承诺权益已核销',
            f'「{perk.title}」已核销 {quantity} 份，累计已核销 {perk.redeemed_quantity} 份。',
        )
        owner_cycle = ClubAccount.objects.filter(pk=owner_id).values_list('business_cycle', flat=True).first()
        _schedule_owner_notice(owner_id, owner_cycle, perk.pk, title=title, preview=preview)
    return perk, event, False


def extend_store_card_perk(*, staff_account, perk_id, days, reason_source, reason, expected_version, client_request_id):
    if type(days) is not int or not 1 <= days <= MAX_CLAIM_WINDOW_DAYS:
        raise PerkRuleError(400, 'VALIDATION_ERROR', f'顺延天数须为 1 至 {MAX_CLAIM_WINDOW_DAYS} 的整数')
    if reason_source not in ('STORE', 'PLATFORM'):
        raise PerkRuleError(400, 'VALIDATION_ERROR', '顺延原因须为门店原因或平台原因')
    reason = clean_note(reason, required=True, maximum=200)
    expected_version = clean_expected_version(expected_version)
    client_request_id = clean_request_id(client_request_id)
    with transaction.atomic():
        card_id = StoreCardPerk.objects.filter(pk=perk_id).values_list('card_id', flat=True).first()
        if card_id is None:
            raise PerkRuleError(404, 'NOT_FOUND', '店存卡承诺权益不存在')
        actor = _require_staff(staff_account)
        card, perk = _lock_card_and_perk(card_id, perk_id)
        fingerprint = _fingerprint('EXTEND', actor.pk, card.pk, perk_id, 0, days, reason, reason_source)
        existing = _existing_event(perk, StoreCardPerkEvent.Action.EXTEND, client_request_id, fingerprint, actor.pk)
        if existing is not None:
            return perk, existing, True
        if perk.version != expected_version:
            raise PerkRuleError(409, 'STORE_CARD_PERK_VERSION_CONFLICT', '承诺权益状态已变化，请刷新后重试')
        if perk.redeemed_quantity >= perk.total_quantity:
            raise PerkRuleError(400, 'STORE_CARD_PERK_ALREADY_REDEEMED', '该承诺权益已全部核销，无需顺延')
        before = _snapshot(perk)
        now = timezone.now()
        perk.expires_at = max(perk.expires_at, now) + timedelta(days=days)
        perk.version += 1
        perk.save(update_fields=['expires_at', 'version', 'updated_at'])
        event = StoreCardPerkEvent.objects.create(
            perk_id=perk.pk, action=StoreCardPerkEvent.Action.EXTEND, quantity=0, days=days,
            reason_source=reason_source, client_request_id=client_request_id, request_fingerprint=fingerprint,
            actor_id=actor.pk, actor_cycle=actor.business_cycle, note=reason,
            snapshot={'before': before, 'after': _snapshot(perk)},
        )
        _audit(actor, 'store-card-perk', perk.pk, action='extend', before=before, after=_snapshot(perk),
               days=days, reason_source=reason_source, reason=reason, card_id=card.pk, event_id=event.pk)
        owner_id, title, preview = (
            card.boss_id,
            '店存卡承诺权益期限已顺延',
            f'「{perk.title}」申请期限已顺延 {days} 天，新的截止日期已更新。',
        )
        owner_cycle = ClubAccount.objects.filter(pk=owner_id).values_list('business_cycle', flat=True).first()
        _schedule_owner_notice(owner_id, owner_cycle, perk.pk, title=title, preview=preview)
    return perk, event, False
