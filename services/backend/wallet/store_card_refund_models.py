"""PC04 store-card principal refund cases and append-only events."""
import re
import uuid

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from wallet.money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_FEN, coin_amount_limit


MAX_PRINCIPAL_HUNDREDTHS = coin_amount_limit(COIN_HUNDREDTHS)
MAX_REFUND_FEN = MAX_PRINCIPAL_HUNDREDTHS // COIN_HUNDREDTHS_PER_FEN
_SHA256 = re.compile(r'[0-9a-f]{64}')

FEE_POLICIES = {
    'NONE': 'PC04_NONE_V1',
    'PERCENT': 'PC04_PERCENT_V1',
    'FIXED': 'PC04_FIXED_V1',
}
ACTOR_KINDS = [('PLATFORM', '平台'), ('STAFF', '门店')]


class StoreCardRefundImmutableQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('店存卡退卡历史事件不可修改')

    def delete(self):
        raise ValidationError('店存卡退卡历史事件不可删除')


class StoreCardRefundEvent(models.Model):
    """Append-only PC04 fact and durable idempotent response."""

    class Kind(models.TextChoices):
        PREPARED = 'PREPARED', '退卡冻结'
        PAYMENT_RECORDED = 'PAYMENT_RECORDED', '线下实付登记'
        RELEASED = 'RELEASED', '冻结解除'

    objects = StoreCardRefundImmutableQuerySet.as_manager()
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey('wallet.StoreCardRefundCase', on_delete=models.PROTECT, related_name='events')
    kind = models.CharField(max_length=20, choices=Kind.choices)
    client_request_id = models.CharField(max_length=64, unique=True)
    request_fingerprint = models.CharField(max_length=64)
    actor_id = models.CharField(max_length=64)
    actor_kind = models.CharField(max_length=8, choices=ACTOR_KINDS, default='PLATFORM')
    from_status = models.CharField(max_length=12)
    to_status = models.CharField(max_length=12)
    detail = models.JSONField(default=dict)
    response = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [
            models.UniqueConstraint(fields=['case', 'kind'], name='store_card_refund_case_event_once'),
            models.CheckConstraint(
                condition=models.Q(kind__in=['PREPARED', 'PAYMENT_RECORDED', 'RELEASED'])
                & models.Q(actor_kind__in=['PLATFORM', 'STAFF']),
                name='store_card_refund_event_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('店存卡退卡事件不可修改，请追加后续事实')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('店存卡退卡事件不可删除')


class StoreCardRefundCase(models.Model):
    """One card's frozen unconsumed principal until offline refund or release."""

    class Status(models.TextChoices):
        FROZEN = 'FROZEN', '退卡办理中冻结'
        PAID = 'PAID', '线下实付已登记'
        RELEASED = 'RELEASED', '未实付冻结已解除'

    class FeeMode(models.TextChoices):
        NONE = 'NONE', '无手续费'
        PERCENT = 'PERCENT', '按万分比'
        FIXED = 'FIXED', '固定金额'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    card = models.ForeignKey('wallet.BossCard', on_delete=models.PROTECT, related_name='refund_cases')
    boss = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
                             related_name='store_card_refund_cases')
    store_slug = models.CharField(max_length=63)
    business_cycle = models.PositiveIntegerField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.FROZEN)
    # ACTIVE is unique per card and retained only by FROZEN cases; terminal
    # PAID/RELEASED cases use NULL so a later release or new case is independent.
    active_key = models.CharField(max_length=8, null=True, blank=True, default='ACTIVE', editable=False)
    version = models.PositiveIntegerField(default=1)
    principal_hundredths = models.PositiveBigIntegerField()
    tail_hundredths = models.PositiveSmallIntegerField()
    gross_refund_fen = models.PositiveBigIntegerField()
    fee_mode = models.CharField(max_length=8, choices=FeeMode.choices, default=FeeMode.NONE)
    fee_rate_bp = models.PositiveIntegerField(null=True, blank=True)
    fee_fixed_fen = models.PositiveBigIntegerField(null=True, blank=True)
    fee_fen = models.PositiveBigIntegerField(default=0)
    refund_fen = models.PositiveBigIntegerField()
    fee_policy = models.CharField(max_length=32)
    terms_snapshot = models.JSONField(default=dict)
    refund_paid_fen = models.PositiveBigIntegerField(null=True, blank=True)
    refund_reference_masked = models.CharField(max_length=140, blank=True, default='')
    refund_reference_sha256 = models.CharField(max_length=64, null=True, blank=True)
    proof_sha256 = models.CharField(max_length=64, blank=True, default='')
    refund_occurred_at = models.DateTimeField(null=True, blank=True)
    prepared_by = models.CharField(max_length=64)
    prepared_at = models.DateTimeField(default=timezone.now)
    paid_by = models.CharField(max_length=64, blank=True, default='')
    paid_at = models.DateTimeField(null=True, blank=True)
    released_by = models.CharField(max_length=64, blank=True, default='')
    released_at = models.DateTimeField(null=True, blank=True)
    release_reason = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=['store_slug', 'status'], name='store_card_refund_status_idx'),
            models.Index(fields=['card', 'status'], name='store_card_refund_card_idx'),
        ]
        constraints = [
            models.UniqueConstraint(fields=['card', 'active_key'], name='store_card_refund_active_card'),
            models.UniqueConstraint(
                fields=['refund_reference_sha256'],
                condition=models.Q(refund_reference_sha256__isnull=False),
                name='store_card_refund_reference_unique',
            ),
            # Nullable global unique is portable to MySQL, which silently
            # skips conditional unique constraints; NULL rows never collide.
            models.UniqueConstraint(
                fields=['refund_reference_sha256'],
                name='store_card_refund_reference_global_unique',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(principal_hundredths__gt=0, version__gte=1,
                             tail_hundredths__gte=0, tail_hundredths__lt=10,
                             gross_refund_fen__gte=0, fee_fen__gte=0, refund_fen__gte=0)
                    & models.Q(gross_refund_fen=models.F('fee_fen') + models.F('refund_fen'))
                    & models.Q(principal_hundredths=models.F('gross_refund_fen') * COIN_HUNDREDTHS_PER_FEN
                               + models.F('tail_hundredths'))
                ),
                name='store_card_refund_amounts_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(fee_mode='NONE', fee_policy='PC04_NONE_V1', fee_fen=0,
                             fee_rate_bp__isnull=True, fee_fixed_fen__isnull=True)
                    | models.Q(fee_mode='PERCENT', fee_policy='PC04_PERCENT_V1', fee_rate_bp__isnull=False,
                               fee_rate_bp__gte=0, fee_rate_bp__lte=10000, fee_fixed_fen__isnull=True)
                    | models.Q(fee_mode='FIXED', fee_policy='PC04_FIXED_V1', fee_fixed_fen__isnull=False,
                               fee_fixed_fen=models.F('fee_fen'), fee_rate_bp__isnull=True)
                ),
                name='store_card_refund_fee_policy_valid',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(status='FROZEN', active_key='ACTIVE', refund_paid_fen__isnull=True,
                             paid_at__isnull=True, paid_by='', released_at__isnull=True, released_by='',
                             release_reason='', refund_reference_sha256__isnull=True, proof_sha256='',
                             refund_occurred_at__isnull=True, refund_reference_masked='')
                    | (models.Q(status='PAID', active_key__isnull=True, refund_paid_fen__isnull=False,
                                refund_paid_fen=models.F('refund_fen'), paid_at__isnull=False,
                                released_at__isnull=True, released_by='', release_reason='',
                                refund_reference_sha256__isnull=False, proof_sha256__gt='',
                                refund_occurred_at__isnull=False)
                       & ~models.Q(paid_by=''))
                    | (models.Q(status='RELEASED', active_key__isnull=True, refund_paid_fen__isnull=True,
                                paid_at__isnull=True, paid_by='', released_at__isnull=False,
                                release_reason__gt='', refund_reference_sha256__isnull=True,
                                proof_sha256='', refund_occurred_at__isnull=True,
                                refund_reference_masked='')
                       & ~models.Q(released_by=''))
                ),
                name='store_card_refund_state_facts',
            ),
            models.CheckConstraint(condition=models.Q(status__in=['FROZEN', 'PAID', 'RELEASED']),
                                   name='store_card_refund_status_valid'),
            models.CheckConstraint(condition=models.Q(fee_mode__in=['NONE', 'PERCENT', 'FIXED']),
                                   name='store_card_refund_fee_mode_valid'),
        ]


def verify_refund_case_evidence(case, card, slug):
    """Pure read-only consistency check for a completed offline refund case."""
    return bool(
        case is not None and case.status == 'PAID' and card is not None
        and case.card_id == card.pk and case.boss_id == card.boss_id and case.store_slug == slug
        and card.status == 'CLOSED' and card.principal_hundredths == 0
        and isinstance(case.refund_reference_masked, str) and bool(case.refund_reference_masked)
        and isinstance(case.refund_reference_sha256, str) and _SHA256.fullmatch(case.refund_reference_sha256)
        and isinstance(case.proof_sha256, str) and _SHA256.fullmatch(case.proof_sha256)
        and type(case.fee_fen) is int and case.fee_fen >= 0
        and type(case.refund_fen) is int and case.refund_fen >= 0
        and case.refund_paid_fen == case.refund_fen
        and case.gross_refund_fen == case.fee_fen + case.refund_fen
        and type(case.principal_hundredths) is int and case.principal_hundredths > 0
        and case.tail_hundredths == case.principal_hundredths % COIN_HUNDREDTHS_PER_FEN
        and case.gross_refund_fen == case.principal_hundredths // COIN_HUNDREDTHS_PER_FEN
        and bool(case.paid_by) and case.paid_at is not None and case.refund_occurred_at is not None
        and case.released_at is None and case.active_key is None
    )
