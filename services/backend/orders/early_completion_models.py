from django.core.exceptions import ValidationError
from django.db import models


class EarlyCompletionRoundsConfirmation(models.Model):
    """One party's confirmed round count for a purchased single-provider order."""

    class Party(models.TextChoices):
        BOSS = 'BOSS', '老板'
        PROVIDER = 'PROVIDER', '陪玩'

    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='early_rounds_confirmations')
    assignment = models.ForeignKey('orders.OrderProvider', on_delete=models.PROTECT, related_name='+')
    actor = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    party = models.CharField(max_length=8, choices=Party.choices)
    business_cycle = models.PositiveIntegerField()
    purchased_rounds = models.PositiveIntegerField()
    completed_rounds = models.PositiveIntegerField()
    confirmed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['order', 'party', '-id'], name='early_rounds_confirmation')]
        constraints = [
            models.CheckConstraint(condition=models.Q(party__in=['BOSS', 'PROVIDER'], business_cycle__gt=0,
                completed_rounds__lt=models.F('purchased_rounds')), name='early_rounds_confirmation_valid'),
        ]


class EarlyCompletionHours(models.Model):
    order = models.OneToOneField('orders.Order', on_delete=models.PROTECT, related_name='early_completion_hours')
    reservation = models.ForeignKey('orders.Reservation', on_delete=models.PROTECT, related_name='+')
    assignment = models.ForeignKey('orders.OrderProvider', on_delete=models.PROTECT, related_name='+')
    work_stint = models.ForeignKey('orders.OrderWorkStint', on_delete=models.PROTECT, related_name='+')
    payment = models.ForeignKey('wallet.Transaction', on_delete=models.PROTECT, related_name='+')
    purchased_seconds = models.PositiveIntegerField()
    threshold_seconds = models.PositiveSmallIntegerField()
    threshold_version = models.PositiveIntegerField()
    refund = models.OneToOneField('orders.OrderRefund', null=True, blank=True, on_delete=models.PROTECT,
                                  related_name='hourly_completion')
    applied_at = models.DateTimeField(null=True, blank=True)
    selected_addon_payment_ids = models.JSONField(default=list, blank=True)
    plan_snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(purchased_seconds__gte=3600,
                threshold_seconds__gt=0, threshold_seconds__lt=3600), name='early_hours_duration_valid'),
            models.CheckConstraint(condition=models.Q(refund__isnull=True) | models.Q(applied_at__isnull=False),
                                   name='early_hours_refund_after_application'),
        ]


class EarlyCompletionHoursConfirmation(models.Model):
    agreement = models.ForeignKey(EarlyCompletionHours, on_delete=models.PROTECT, related_name='confirmations')
    actor = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    party = models.CharField(max_length=8, choices=EarlyCompletionRoundsConfirmation.Party.choices)
    business_cycle = models.PositiveIntegerField()
    actual_seconds = models.PositiveIntegerField()
    confirmed_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=['agreement', 'party', '-id'], name='early_hours_confirmation')]
        constraints = [
            models.CheckConstraint(condition=models.Q(party__in=['BOSS', 'PROVIDER'], business_cycle__gt=0,
                actual_seconds__gt=0), name='early_hours_confirmation_valid'),
        ]


class DualHourlyAgreement(models.Model):
    """One seat's frozen terms and, after execution, its original refund."""

    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='dual_hourly_agreements')
    seat = models.ForeignKey('orders.ReservationSeat', on_delete=models.PROTECT, related_name='+')
    payment = models.ForeignKey('wallet.Transaction', on_delete=models.PROTECT, related_name='+')
    original_paid = models.PositiveBigIntegerField()
    commission_rate = models.PositiveSmallIntegerField()
    coin_units_per_coin = models.PositiveSmallIntegerField()
    purchased_seconds = models.PositiveIntegerField()
    actual_seconds = models.PositiveIntegerField()
    threshold_seconds = models.PositiveSmallIntegerField()
    threshold_version = models.PositiveIntegerField()
    ready_source = models.ForeignKey('engagement.DefaultPaymentSource', null=True, editable=False,
                                     on_delete=models.PROTECT, related_name='+')
    ready_amount = models.PositiveBigIntegerField(null=True, editable=False)
    ready_at = models.DateTimeField(null=True, editable=False)
    refund = models.OneToOneField('orders.OrderRefund', null=True, editable=False,
                                 on_delete=models.PROTECT, related_name='dual_hourly_completion')

    def clean(self):
        if self.order_id and self.seat_id and self.seat.reservation.order_id != self.order_id:
            raise ValidationError('目标席与原订单不一致')
        if self.order_id and self.payment_id and (
                self.payment.order_id != self.order_id or self.payment.tx_type != 'PAY'):
            raise ValidationError('该席须绑定本单原付款')
        if self.refund_id and (self.refund.order_id != self.order_id or self.refund.amount != self.ready_amount):
            raise ValidationError('该席实际退款与原准备凭证不一致')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['order', 'seat'], name='dual_hours_agreement_order_seat'),
            models.CheckConstraint(
                condition=models.Q(ready_source__isnull=True, ready_amount__isnull=True, ready_at__isnull=True)
                | models.Q(ready_source__isnull=False, ready_amount__isnull=False, ready_amount__gt=0,
                           ready_amount__lte=models.F('original_paid'), ready_at__isnull=False),
                name='dual_hours_ready_shape',
            ),
            models.CheckConstraint(condition=models.Q(refund__isnull=True) | models.Q(ready_at__isnull=False),
                                   name='dual_hours_refund_requires_ready'),
            models.CheckConstraint(
                condition=models.Q(original_paid__gt=0, commission_rate__lte=100,
                                   purchased_seconds__gte=3600, actual_seconds__gt=0,
                                   threshold_seconds__gt=0, threshold_seconds__lt=3600,
                                   coin_units_per_coin__in=[10, 100]),
                name='dual_hours_agreement_values_valid',
            ),
        ]


class DualHourlyConfirmation(models.Model):
    """One participant's confirmation of the frozen seat trial inputs."""

    agreement = models.ForeignKey(DualHourlyAgreement, on_delete=models.PROTECT, related_name='confirmations')
    actor = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    party = models.CharField(max_length=8, choices=EarlyCompletionRoundsConfirmation.Party.choices)
    business_cycle = models.PositiveIntegerField()
    confirmed_at = models.DateTimeField(editable=False)

    def clean(self):
        if not (self.agreement_id and self.actor_id):
            return
        agreement, actor = self.agreement, self.actor
        if self.party == 'BOSS':
            expected = (agreement.order.customer_account_id, agreement.order.business_cycle)
        elif self.party == 'PROVIDER':
            expected = (agreement.seat.provider_account_id, agreement.seat.provider_business_cycle)
        else:
            raise ValidationError('确认身份无效')
        if ((self.actor_id, self.business_cycle) != expected or actor.account_type != self.party
                or actor.business_cycle != self.business_cycle or not actor.is_active
                or not actor.can_login or not actor.license_membership_active):
            raise ValidationError('只允许本单老板和目标席陪玩按当前账号周期确认')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['agreement', 'party'], name='dual_hours_one_confirmation_per_party'),
            models.UniqueConstraint(fields=['agreement', 'actor'], name='dual_hours_different_confirmation_actors'),
            models.CheckConstraint(condition=models.Q(party__in=['BOSS', 'PROVIDER'], business_cycle__gt=0),
                                   name='dual_hours_confirmation_values_valid'),
        ]


class TransferredHourlyAgreement(models.Model):
    """Frozen seat and payment for a single verified transfer."""

    order = models.OneToOneField('orders.Order', on_delete=models.PROTECT,
                                 related_name='transferred_hourly_agreement')
    seat_number = models.PositiveSmallIntegerField()
    transfer = models.OneToOneField('orders.OrderOriginalShareTransfer', on_delete=models.PROTECT, related_name='+')
    payment = models.ForeignKey('wallet.Transaction', on_delete=models.PROTECT, related_name='+')
    source = models.ForeignKey('engagement.DefaultPaymentSource', on_delete=models.PROTECT, related_name='+')
    purchased_seconds = models.PositiveIntegerField()
    threshold_seconds = models.PositiveSmallIntegerField()
    threshold_version = models.PositiveIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(seat_number__in=[1, 2], purchased_seconds__gte=3600,
                                   threshold_seconds__gt=0, threshold_seconds__lt=3600),
                name='transfer_hours_agreement_values',
            ),
        ]


class TransferredHourlyConfirmation(models.Model):
    agreement = models.ForeignKey(TransferredHourlyAgreement, on_delete=models.PROTECT, related_name='confirmations')
    segment = models.ForeignKey('orders.OrderParticipationSegment', null=True, on_delete=models.PROTECT,
                                related_name='+')
    receipt = models.OneToOneField('wallet.IdempotencyKey', on_delete=models.PROTECT, related_name='+')
    actor = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    business_cycle = models.PositiveIntegerField()
    actual_seconds = models.PositiveIntegerField()
    confirmed_at = models.DateTimeField(editable=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['agreement', 'actor'], name='transfer_hours_one_actor'),
            models.UniqueConstraint(fields=['agreement', 'segment'], name='transfer_hours_one_segment'),
            models.CheckConstraint(condition=models.Q(business_cycle__gt=0, actual_seconds__gt=0),
                                   name='transfer_hours_confirmation_values'),
        ]
