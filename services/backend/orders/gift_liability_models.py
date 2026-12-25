from django.db import models


class GiftLiabilityEventQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise TypeError('赠单承担事件台账不可修改')

    def delete(self):
        raise TypeError('赠单承担事件台账不可删除')

    def bulk_create(self, objs, *args, **kwargs):
        raise TypeError('赠单承担事件台账须逐条写入')

    def bulk_update(self, objs, fields, *args, **kwargs):
        raise TypeError('赠单承担事件台账不可修改')


class GiftLiabilityEventManager(models.Manager.from_queryset(GiftLiabilityEventQuerySet)):
    pass


class OrderGiftLiability(models.Model):
    """Store-registered provider responsibility for a gift order before service."""

    class Status(models.TextChoices):
        PENDING = 'PENDING', '待审批'
        APPROVED = 'APPROVED', '已批准待履约扣收'
        REJECTED = 'REJECTED', '已驳回'
        CHARGED = 'CHARGED', '已扣收'
        RELEASED = 'RELEASED', '已释放不扣人'

    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='gift_liabilities')
    provider_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
                                         related_name='gift_liabilities')
    provider_business_cycle = models.PositiveIntegerField()
    amount_hundredths = models.PositiveBigIntegerField()
    offline_reference = models.CharField(max_length=160)
    reason = models.CharField(max_length=255)
    request_fingerprint = models.CharField(max_length=64)
    requested_by = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    requester_business_cycle = models.PositiveIntegerField()
    client_request_id = models.CharField(max_length=64)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    reviewer = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, blank=True,
                                 related_name='+')
    reviewer_business_cycle = models.PositiveIntegerField(null=True, blank=True)
    decision_request_id = models.CharField(max_length=64, null=True, blank=True)
    decision_reason = models.CharField(max_length=255, blank=True, default='')
    decided_at = models.DateTimeField(null=True, blank=True)
    charge_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, null=True, blank=True,
                                              related_name='+')
    charged_at = models.DateTimeField(null=True, blank=True)
    release_reason = models.CharField(max_length=255, blank=True, default='')
    released_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['order', 'client_request_id'], name='gift_liability_order_request_once'),
            models.UniqueConstraint(fields=['reviewer', 'decision_request_id'], name='gift_liability_review_once'),
            models.CheckConstraint(condition=models.Q(amount_hundredths__gt=0), name='gift_liability_amount_positive'),
            models.CheckConstraint(condition=models.Q(status__in=['PENDING', 'APPROVED', 'REJECTED', 'CHARGED', 'RELEASED']),
                                   name='gift_liability_status_valid'),
            models.CheckConstraint(condition=(
                models.Q(status='PENDING', reviewer__isnull=True, reviewer_business_cycle__isnull=True,
                         decided_at__isnull=True, decision_request_id__isnull=True, decision_reason='',
                         charge_transaction__isnull=True, charged_at__isnull=True, release_reason='',
                         released_at__isnull=True)
                | models.Q(status='REJECTED', reviewer__isnull=False, reviewer_business_cycle__isnull=False,
                           decided_at__isnull=False, decision_request_id__isnull=False,
                           charge_transaction__isnull=True, charged_at__isnull=True, release_reason='',
                           released_at__isnull=True)
                | models.Q(status='APPROVED', reviewer__isnull=False, reviewer_business_cycle__isnull=False,
                           decided_at__isnull=False, decision_request_id__isnull=False,
                           charge_transaction__isnull=True, charged_at__isnull=True, release_reason='',
                           released_at__isnull=True)
                | models.Q(status='CHARGED', reviewer__isnull=False, reviewer_business_cycle__isnull=False,
                           decided_at__isnull=False, decision_request_id__isnull=False,
                           charge_transaction__isnull=False, charged_at__isnull=False, release_reason='',
                           released_at__isnull=True)
                | models.Q(status='RELEASED', charge_transaction__isnull=True, charged_at__isnull=True,
                           released_at__isnull=False, release_reason__gt='')),
                name='gift_liability_status_shape'),
        ]
        indexes = [
            models.Index(fields=['order', 'status'], name='gift_liab_order_status_idx'),
            models.Index(fields=['provider_account', 'status'], name='gift_liab_provider_stat_idx'),
        ]


class OrderGiftLiabilityEvent(models.Model):
    """Append-only audit ledger for gift liabilities, including shortfall attempts."""

    class Kind(models.TextChoices):
        REGISTERED = 'REGISTERED', '已登记'
        APPROVED = 'APPROVED', '已批准'
        REJECTED = 'REJECTED', '已驳回'
        RELEASED = 'RELEASED', '已释放'
        CHARGED = 'CHARGED', '已扣收'
        SHORTFALL = 'SHORTFALL', '实扣不足待追缴'

    objects = GiftLiabilityEventManager()
    liability = models.ForeignKey(OrderGiftLiability, on_delete=models.PROTECT, related_name='events')
    kind = models.CharField(max_length=16, choices=Kind.choices)
    actor = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    actor_business_cycle = models.PositiveIntegerField()
    client_request_id = models.CharField(max_length=64)
    request_fingerprint = models.CharField(max_length=64)
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['liability', 'kind', 'client_request_id'],
                                    name='gift_liability_event_request_once'),
            models.CheckConstraint(condition=models.Q(kind__in=['REGISTERED', 'APPROVED', 'REJECTED', 'RELEASED',
                                                                'CHARGED', 'SHORTFALL']),
                                   name='gift_liability_event_kind_valid'),
        ]
        indexes = [
            models.Index(fields=['liability', 'kind', '-created_at'], name='gift_liab_event_kind_idx'),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise TypeError('赠单承担事件台账不可修改')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise TypeError('赠单承担事件台账不可删除')
