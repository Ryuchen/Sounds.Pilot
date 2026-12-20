from django.db import models


class PlatformServiceFeeAccrual(models.Model):
    """Original store liability for one payment. Amounts are coin hundredths."""

    class Status(models.TextChoices):
        ACCRUED = 'ACCRUED', '已计提'
        NOT_DUE = 'NOT_DUE', '无需计提'
        REVIEW = 'REVIEW', '待核对'

    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='platform_service_fees')
    payment = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, related_name='platform_service_fee', null=True)
    card_payment = models.OneToOneField('wallet.StoreCardOrderPayment', on_delete=models.PROTECT,
                                         related_name='platform_service_fee', null=True)
    addon_settlement = models.OneToOneField('orders.OrderAddonSettlement', on_delete=models.PROTECT,
                                            related_name='platform_service_fee', null=True, blank=True)
    cancellation_refund = models.OneToOneField('orders.OrderRefund', on_delete=models.PROTECT, related_name='+', null=True)
    original_coin_hundredths = models.PositiveBigIntegerField(null=True)
    net_original_coin_hundredths = models.PositiveBigIntegerField(null=True)
    fee_coin_hundredths = models.PositiveBigIntegerField(null=True)
    rate_bps = models.PositiveSmallIntegerField()
    policy_version = models.CharField(max_length=32)
    settled_at = models.DateTimeField()
    recorded_at = models.DateTimeField(null=True)
    license_reference = models.CharField(max_length=36, blank=True)
    settlement_license_reference = models.CharField(max_length=36, blank=True)
    license_terms = models.JSONField(default=dict)
    status = models.CharField(max_length=8, choices=Status.choices)
    review_reason = models.CharField(max_length=32, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=(
                models.Q(payment__isnull=False, card_payment__isnull=True)
                | models.Q(payment__isnull=True, card_payment__isnull=False, addon_settlement__isnull=True)
            ), name='platform_fee_one_payment_source'),
            models.CheckConstraint(condition=(
                models.Q(status='ACCRUED', original_coin_hundredths__gt=0,
                         original_coin_hundredths__isnull=False, fee_coin_hundredths__isnull=False, review_reason='')
                & ~models.Q(license_reference='')
                | models.Q(status='REVIEW', fee_coin_hundredths__isnull=True) & ~models.Q(review_reason='')
                | models.Q(status='NOT_DUE', original_coin_hundredths__gt=0,
                           original_coin_hundredths__isnull=False, net_original_coin_hundredths=0,
                           net_original_coin_hundredths__isnull=False, fee_coin_hundredths=0,
                           fee_coin_hundredths__isnull=False, review_reason='')
            ), name='platform_service_fee_evidence'),
            models.CheckConstraint(condition=(
                models.Q(net_original_coin_hundredths__isnull=True)
                | models.Q(original_coin_hundredths__isnull=False,
                           net_original_coin_hundredths__lte=models.F('original_coin_hundredths'))
            ), name='platform_service_fee_net_basis_valid'),
            models.CheckConstraint(condition=(models.Q(cancellation_refund__isnull=True)
                | models.Q(addon_settlement__isnull=True, status__in=['NOT_DUE', 'REVIEW'])),
                name='platform_fee_cancellation_shape'),
        ]


class PlatformServiceFeeReversal(models.Model):
    """Append-only adjustment to one original fee in the actual refund month."""

    accrual = models.ForeignKey(PlatformServiceFeeAccrual, on_delete=models.PROTECT, related_name='reversals')
    order_refund = models.OneToOneField('orders.OrderRefund', on_delete=models.PROTECT,
                                       related_name='+', null=True)
    addon_refund = models.OneToOneField('orders.OrderAddonRefund', on_delete=models.PROTECT,
                                       related_name='+', null=True)
    refund_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
                                             related_name='+', null=True)
    refunded_at = models.DateTimeField(null=True)
    refund_month = models.DateField(null=True, db_index=True)
    net_original_coin_hundredths = models.PositiveBigIntegerField(null=True)
    retained_fee_coin_hundredths = models.PositiveBigIntegerField(null=True)
    reversed_fee_coin_hundredths = models.PositiveBigIntegerField(null=True)
    review_reason = models.CharField(max_length=32, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=(
                models.Q(order_refund__isnull=False, addon_refund__isnull=True)
                | models.Q(order_refund__isnull=True, addon_refund__isnull=False)
            ), name='platform_fee_reversal_one_refund'),
            models.CheckConstraint(condition=(
                models.Q(refund_transaction__isnull=False, refunded_at__isnull=False, refund_month__isnull=False,
                         net_original_coin_hundredths__isnull=False, retained_fee_coin_hundredths__isnull=False,
                         reversed_fee_coin_hundredths__isnull=False, review_reason='')
                | models.Q(net_original_coin_hundredths__isnull=True, retained_fee_coin_hundredths__isnull=True,
                           reversed_fee_coin_hundredths__isnull=True) & ~models.Q(review_reason='')
            ), name='platform_fee_reversal_evidence'),
        ]
