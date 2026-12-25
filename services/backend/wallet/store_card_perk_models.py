"""Store card promised-perk terms, snapshots and immutable audit events (PC06, PC07)."""
import re

from django.core.exceptions import ValidationError
from django.db import models


PERK_KINDS = ('GIFT', 'RESERVATION', 'COMPANION')
PERK_KIND_CHOICES = [('GIFT', '赠礼'), ('RESERVATION', '预约名额'), ('COMPANION', '赠陪')]
DEFAULT_CLAIM_WINDOW_DAYS = 180
MAX_CLAIM_WINDOW_DAYS = 3650
MAX_PERK_ITEMS = 20
MAX_PERK_QUANTITY = 999

_KEY_RE = re.compile(r'[a-z0-9][a-z0-9_-]{0,31}')
_REQUIRED_KEYS = frozenset({'key', 'kind', 'title', 'quantity'})
_ALLOWED_KEYS = _REQUIRED_KEYS | {'claim_window_days', 'service_id'}


def normalize_promised_perks(value):
    """Validate and canonicalize store-configured card-face promised perks."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_PERK_ITEMS:
        raise ValueError(f'卡面承诺权益须为不超过 {MAX_PERK_ITEMS} 项的数组')
    normalized = []
    keys = set()
    for item in value:
        if not isinstance(item, dict) or not _REQUIRED_KEYS.issubset(item) or not set(item).issubset(_ALLOWED_KEYS):
            raise ValueError('承诺权益项字段不完整或包含未知字段')
        key = item['key']
        if not isinstance(key, str) or not _KEY_RE.fullmatch(key) or key in keys:
            raise ValueError('承诺权益标识须为小写字母数字组成的唯一短编码')
        keys.add(key)
        kind = item['kind']
        if kind not in PERK_KINDS:
            raise ValueError('承诺权益类型须为赠礼、预约名额或赠陪')
        title = item['title']
        if not isinstance(title, str) or not 1 <= len(title.strip()) <= 80:
            raise ValueError('承诺权益名称须为 1 至 80 字')
        quantity = item['quantity']
        if type(quantity) is not int or not 1 <= quantity <= MAX_PERK_QUANTITY:
            raise ValueError('承诺权益数量须为正整数')
        days = item.get('claim_window_days', DEFAULT_CLAIM_WINDOW_DAYS)
        if type(days) is not int or not 1 <= days <= MAX_CLAIM_WINDOW_DAYS:
            raise ValueError('承诺权益申请期限须为有效天数')
        service_id = item.get('service_id')
        if service_id is not None and (type(service_id) is not int or not 0 < service_id <= 9223372036854775807):
            raise ValueError('承诺权益适用服务编号无效')
        normalized.append({
            'key': key, 'kind': kind, 'title': title.strip(), 'quantity': quantity,
            'claim_window_days': days, 'service_id': service_id,
        })
    return normalized


class StoreCardPerk(models.Model):
    """Perk quota bound to one purchased BossCard opening snapshot."""

    card = models.ForeignKey('wallet.BossCard', on_delete=models.PROTECT, related_name='perks')
    key = models.CharField(max_length=32)
    kind = models.CharField(max_length=16, choices=PERK_KIND_CHOICES)
    title = models.CharField(max_length=80)
    service_id = models.PositiveBigIntegerField(null=True, blank=True)
    total_quantity = models.PositiveIntegerField()
    claimed_quantity = models.PositiveIntegerField(default=0)
    redeemed_quantity = models.PositiveIntegerField(default=0)
    claim_window_days = models.PositiveIntegerField(default=DEFAULT_CLAIM_WINDOW_DAYS)
    available_at = models.DateTimeField()
    notified_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['card', 'key'], name='store_card_perk_card_key_unique'),
            models.CheckConstraint(
                condition=(models.Q(total_quantity__gte=1, total_quantity__lte=MAX_PERK_QUANTITY)
                           & models.Q(claimed_quantity__gte=0, claimed_quantity__lte=models.F('total_quantity'))
                           & models.Q(redeemed_quantity__gte=0, redeemed_quantity__lte=models.F('claimed_quantity'))
                           & models.Q(claim_window_days__gte=1, claim_window_days__lte=MAX_CLAIM_WINDOW_DAYS)
                           & models.Q(version__gte=1)),
                name='store_card_perk_counts_valid',
            ),
        ]


class _ImmutableEventQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('承诺权益流水不可修改')

    def delete(self):
        raise ValidationError('承诺权益流水不可删除')


class StoreCardPerkEvent(models.Model):
    """Immutable per-action evidence linked to one card-face perk quota."""

    objects = _ImmutableEventQuerySet.as_manager()

    class Action(models.TextChoices):
        CLAIM = 'CLAIM', '本人申请'
        REDEEM = 'REDEEM', '门店核销'
        EXTEND = 'EXTEND', '有效期顺延'
        NOTIFY = 'NOTIFY', '开卡通知起算'

    perk = models.ForeignKey(StoreCardPerk, on_delete=models.PROTECT, related_name='events')
    action = models.CharField(max_length=8, choices=Action.choices)
    quantity = models.PositiveIntegerField(default=0)
    days = models.PositiveIntegerField(default=0)
    reason_source = models.CharField(max_length=8, choices=[('STORE', '门店原因'), ('PLATFORM', '平台原因')], default='STORE')
    client_request_id = models.CharField(max_length=64)
    request_fingerprint = models.CharField(max_length=64)
    actor = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    actor_cycle = models.PositiveIntegerField()
    note = models.CharField(max_length=255, blank=True, default='')
    snapshot = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['perk', 'action', 'client_request_id'],
                                    name='store_card_perk_event_req_unique'),
            models.CheckConstraint(
                condition=(models.Q(action__in=['CLAIM', 'REDEEM', 'EXTEND', 'NOTIFY'])
                           & models.Q(reason_source__in=['STORE', 'PLATFORM'])
                           & models.Q(quantity__gte=0) & models.Q(days__gte=0)
                           & (~models.Q(action__in=['CLAIM', 'REDEEM']) | models.Q(quantity__gt=0, days=0))
                           & (~models.Q(action='EXTEND') | models.Q(quantity=0, days__gt=0))
                           & (~models.Q(action='NOTIFY') | models.Q(quantity=0, days=0))),
                name='store_card_perk_event_terms_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('承诺权益流水不可修改')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('承诺权益流水不可删除')
