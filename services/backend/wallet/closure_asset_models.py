"""SA02 closure non-principal asset disposal and store-wide closeout confirmations.

All rows live in the store database with the business ledger they describe.
Every fact is append-only: a later balance or payroll/rights change is proven
by new ledger rows and the scanner re-blocks from the current book, never from
the mere existence of an old confirmation.
"""
import uuid

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from common.canonical_json import digest
from wallet.money import COIN_UNIT_CHOICES, LEGACY_COIN_UNITS


def benefit_grant_fingerprint(grant):
    """Bind a benefit-grant write-off to the exact grant row that was reviewed."""
    return digest({
        'id': grant.pk, 'account_id': grant.account_id, 'tier_id': grant.tier_id,
        'event_key': grant.event_key, 'name': grant.name, 'kind': grant.kind,
        'quantity': grant.quantity, 'details': grant.details,
        'claimed_at': grant.claimed_at.isoformat(),
    }, ascii_safe=False)


class ClosureImmutableQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('闭店资产处置与结清确认记录不可修改')

    def delete(self):
        raise ValidationError('闭店资产处置与结清确认记录不可删除')


class ClosureImmutableManager(models.Manager.from_queryset(ClosureImmutableQuerySet)):
    pass


class StoreClosureAssetDisposal(models.Model):
    """One append-only declaration liquidating an account's non-principal assets."""

    class GiftAction(models.TextChoices):
        WRITE_OFF = 'WRITE_OFF', '作废核销不返赠送'
        NONE = 'NONE', '本次不处置'

    class PointsAction(models.TextChoices):
        CLEAR = 'CLEAR', '清空积分含负数'
        NONE = 'NONE', '本次不处置'

    class CompensationMode(models.TextChoices):
        CASH = 'CASH', '线下现金实付后核销'
        WRITE_OFF = 'WRITE_OFF', '按原约定确认核销'
        NONE = 'NONE', '本次不处置'

    objects = ClosureImmutableManager()
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    account = models.ForeignKey(
        'club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='closure_asset_disposals',
    )
    business_cycle = models.PositiveIntegerField()
    client_request_id = models.CharField(max_length=64, unique=True)
    request_fingerprint = models.CharField(max_length=64)
    platform_actor_id = models.UUIDField()
    gift_action = models.CharField(max_length=12, choices=GiftAction.choices)
    points_action = models.CharField(max_length=12, choices=PointsAction.choices)
    compensation_mode = models.CharField(max_length=12, choices=CompensationMode.choices)
    coin_units_per_coin = models.PositiveSmallIntegerField(default=LEGACY_COIN_UNITS, choices=COIN_UNIT_CHOICES)
    gift_units = models.PositiveBigIntegerField(default=0)
    compensation_units = models.PositiveBigIntegerField(default=0)
    compensation_fen = models.PositiveBigIntegerField(default=0)
    compensation_tail_hundredths = models.PositiveSmallIntegerField(default=0)
    external_reference_masked = models.CharField(max_length=140, blank=True, default='')
    external_reference_sha256 = models.CharField(max_length=64, null=True, blank=True)
    proof_sha256 = models.CharField(max_length=64, blank=True, default='')
    offline_occurred_at = models.DateTimeField(null=True, blank=True)
    points_before = models.BigIntegerField(null=True, blank=True)
    points_after = models.BigIntegerField(null=True, blank=True)
    wallet_before_units = models.BigIntegerField()
    wallet_after_units = models.BigIntegerField()
    frozen_units = models.PositiveBigIntegerField(default=0)
    gift_transaction = models.OneToOneField(
        'wallet.Transaction', on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )
    compensation_transaction = models.OneToOneField(
        'wallet.Transaction', on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )
    point_ledger = models.OneToOneField(
        'engagement.PointLedger', on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )
    reason = models.CharField(max_length=500)
    snapshot_before = models.JSONField(default=dict)
    snapshot_after = models.JSONField(default=dict)
    response = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=['account', 'business_cycle'], name='closure_asset_account_idx'),
        ]
        constraints = [
            # Nullable unique is portable to MySQL, which ignores partial indexes.
            models.UniqueConstraint(
                fields=['external_reference_sha256'], name='closure_asset_comp_reference_unique',
            ),
            models.CheckConstraint(
                condition=models.Q(gift_action__in=['WRITE_OFF', 'NONE'])
                & models.Q(points_action__in=['CLEAR', 'NONE'])
                & models.Q(compensation_mode__in=['CASH', 'WRITE_OFF', 'NONE']),
                name='closure_asset_actions_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(wallet_after_units__gte=0)
                & models.Q(wallet_before_units=models.F('wallet_after_units') + models.F('gift_units')
                            + models.F('compensation_units')),
                name='closure_asset_wallet_balanced',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(compensation_mode='CASH', compensation_fen__gt=0,
                             external_reference_sha256__isnull=False, external_reference_masked__gt='',
                             proof_sha256__gt='', offline_occurred_at__isnull=False)
                    | models.Q(compensation_mode__in=['WRITE_OFF', 'NONE'], compensation_fen=0,
                               external_reference_sha256__isnull=True, external_reference_masked='',
                               proof_sha256='', offline_occurred_at__isnull=True)
                ),
                name='closure_asset_compensation_proof_valid',
            ),
            models.CheckConstraint(
                condition=~models.Q(compensation_mode='NONE') | models.Q(compensation_units=0),
                name='closure_asset_compensation_none',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('闭店资产处置记录不可修改，请追加新请求')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('闭店资产处置记录不可删除')


class StoreClosurePayrollConfirmation(models.Model):
    """Store-wide attestation that all payroll items were settled as of the clock."""

    objects = ClosureImmutableManager()
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client_request_id = models.CharField(max_length=64, unique=True)
    request_fingerprint = models.CharField(max_length=64)
    platform_actor_id = models.UUIDField()
    confirmed_at = models.DateTimeField()
    clock_source = models.CharField(max_length=64)
    clock_identity = models.CharField(max_length=80)
    proof_sha256 = models.CharField(max_length=64)
    proof_ref = models.CharField(max_length=100)
    reason = models.CharField(max_length=500)
    snapshot_before = models.JSONField(default=dict)
    snapshot_after = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(proof_sha256='') & ~models.Q(reason='')
                & ~models.Q(clock_source='') & ~models.Q(clock_identity=''),
                name='closure_payroll_confirmation_evidence_present',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('工资结清确认记录不可修改')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('工资结清确认记录不可删除')


class StoreClosureRightsConfirmation(models.Model):
    """Store-wide attestation that every remaining right was checked item by item."""

    objects = ClosureImmutableManager()
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client_request_id = models.CharField(max_length=64, unique=True)
    request_fingerprint = models.CharField(max_length=64)
    platform_actor_id = models.UUIDField()
    confirmed_at = models.DateTimeField()
    clock_source = models.CharField(max_length=64)
    clock_identity = models.CharField(max_length=80)
    proof_sha256 = models.CharField(max_length=64)
    proof_ref = models.CharField(max_length=100)
    reason = models.CharField(max_length=500)
    snapshot_before = models.JSONField(default=dict)
    snapshot_after = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(proof_sha256='') & ~models.Q(reason='')
                & ~models.Q(clock_source='') & ~models.Q(clock_identity=''),
                name='closure_rights_confirmation_evidence_present',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('其他权益确认记录不可修改')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('其他权益确认记录不可删除')


class StoreClosureBenefitGrantDisposal(models.Model):
    """Per-grant write-off record binding a reviewed benefit grant snapshot."""

    class Action(models.TextChoices):
        WRITE_OFF = 'WRITE_OFF', '确认作废核销'

    objects = ClosureImmutableManager()
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    grant = models.OneToOneField(
        'engagement.MemberBenefitGrant', on_delete=models.PROTECT, related_name='closure_disposal',
    )
    account = models.ForeignKey(
        'club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='closure_grant_disposals',
    )
    business_cycle = models.PositiveIntegerField()
    client_request_id = models.CharField(max_length=64, unique=True)
    request_fingerprint = models.CharField(max_length=64)
    platform_actor_id = models.UUIDField()
    action = models.CharField(max_length=12, choices=Action.choices, default=Action.WRITE_OFF)
    grant_snapshot_sha256 = models.CharField(max_length=64)
    proof_sha256 = models.CharField(max_length=64)
    reason = models.CharField(max_length=500)
    snapshot_before = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(action='WRITE_OFF') & ~models.Q(proof_sha256='')
                & ~models.Q(grant_snapshot_sha256='') & ~models.Q(reason=''),
                name='closure_grant_disposal_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('权益处置记录不可修改')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('权益处置记录不可删除')
