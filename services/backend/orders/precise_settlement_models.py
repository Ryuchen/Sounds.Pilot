"""Payment-time terms and actual credits for an exact ordinary service split."""
from django.conf import settings
from django.db import models

from wallet.money import COIN_HUNDREDTHS

from .fund_ledger import FundingReleaseSource


class OrderPreciseSettlement(models.Model):
    order = models.OneToOneField('orders.Order', on_delete=models.PROTECT, related_name='precise_settlement')
    payment = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, related_name='+')
    coin_units_per_coin = models.PositiveSmallIntegerField(default=COIN_HUNDREDTHS, editable=False)
    paid_amount = models.PositiveBigIntegerField()
    shop_income = models.PositiveBigIntegerField()
    calculation_snapshot = models.TextField(null=True, editable=False)
    calculation_applied = models.BooleanField(default=False, editable=False)
    vip_discount_terms = models.JSONField(null=True, editable=False)
    discount_terms = models.JSONField(null=True, editable=False)
    shop_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
                                            null=True, blank=True, related_name='+')
    finalized_handoff = models.OneToOneField('orders.OrderPrestartHandoff', on_delete=models.PROTECT,
                                             null=True, editable=False, related_name='+')
    finalized_at = models.DateTimeField(null=True, blank=True)
    finalized_hourly_shop_income = models.PositiveBigIntegerField(null=True, editable=False)
    finalized_addon_shop_income = models.PositiveBigIntegerField(null=True, editable=False)
    zero_completion_refund = models.OneToOneField('orders.OrderRefund', on_delete=models.PROTECT,
                                                  null=True, editable=False, related_name='+')

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(coin_units_per_coin=COIN_HUNDREDTHS, paid_amount__gt=0)
                                   & models.Q(shop_income__lte=models.F('paid_amount')), name='precise_settlement_amount_shape'),
            models.CheckConstraint(condition=(models.Q(finalized_addon_shop_income__isnull=True) & ((models.Q(zero_completion_refund__isnull=True) & ((
                models.Q(finalized_hourly_shop_income__isnull=True) & (
                models.Q(finalized_at__isnull=True, shop_transaction__isnull=True, finalized_handoff__isnull=True)
                | models.Q(finalized_at__isnull=False, finalized_handoff__isnull=False)
                | models.Q(finalized_at__isnull=False, finalized_handoff__isnull=True, shop_income=0, shop_transaction__isnull=True)
                | models.Q(finalized_at__isnull=False, finalized_handoff__isnull=True, shop_income__gt=0, shop_transaction__isnull=False)))
                | (models.Q(finalized_hourly_shop_income__isnull=False, finalized_at__isnull=False, finalized_handoff__isnull=True,
                            finalized_hourly_shop_income__lte=models.F('shop_income')) & (
                    models.Q(finalized_hourly_shop_income=0, shop_transaction__isnull=True)
                    | models.Q(finalized_hourly_shop_income__gt=0, shop_transaction__isnull=False)))))
                | models.Q(zero_completion_refund__isnull=False, finalized_at__isnull=False,
                           finalized_hourly_shop_income__isnull=True, finalized_handoff__isnull=True, shop_transaction__isnull=True)))
                | (models.Q(finalized_addon_shop_income__lte=models.F('paid_amount'),
                            finalized_addon_shop_income__isnull=False, finalized_at__isnull=False,
                            finalized_hourly_shop_income__isnull=True, finalized_handoff__isnull=True,
                            zero_completion_refund__isnull=True) & (
                    models.Q(finalized_addon_shop_income=0, shop_transaction__isnull=True)
                    | models.Q(finalized_addon_shop_income__gt=0, shop_transaction__isnull=False))),
                name='precise_settlement_shop_posting'),
        ]


class OrderPreciseFundingRelease(FundingReleaseSource):
    allocation = models.ForeignKey('orders.OrderPointsFundingAllocation', on_delete=models.PROTECT,
                                   related_name='precise_releases')
    refund = models.ForeignKey('orders.OrderRefund', on_delete=models.PROTECT, related_name='precise_funding_releases')
    amount = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name='precise_funding_release_positive'),
            models.UniqueConstraint(fields=['allocation', 'refund'], name='precise_funding_release_one_refund'),
        ]


class OrderPreciseSettlementShare(models.Model):
    settlement = models.ForeignKey(OrderPreciseSettlement, on_delete=models.PROTECT, related_name='shares')
    assignment = models.ForeignKey('orders.OrderProvider', on_delete=models.PROTECT, related_name='precise_shares')
    handoff = models.OneToOneField('orders.OrderPrestartHandoff', on_delete=models.PROTECT, null=True, editable=False, related_name='+')
    transfer_event = models.OneToOneField('orders.OrderTransferSeatEvent', on_delete=models.PROTECT, null=True, editable=False, related_name='+')
    version = models.PositiveSmallIntegerField(default=0, editable=False)
    provider = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    provider_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    provider_business_cycle = models.PositiveIntegerField()
    settlement_base = models.PositiveBigIntegerField()
    commission_type = models.CharField(max_length=10, default='PERCENT', editable=False)
    commission_rate = models.PositiveSmallIntegerField()
    commission_fixed = models.PositiveBigIntegerField(default=0, editable=False)
    fixed_rule = models.JSONField(null=True, editable=False)
    provider_income = models.PositiveBigIntegerField()
    income_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
                                              null=True, blank=True, related_name='+')
    zero_completion_refund = models.OneToOneField('orders.OrderRefund', on_delete=models.PROTECT,
                                                  null=True, editable=False, related_name='+')
    zero_addon_refund = models.OneToOneField('orders.OrderAddonRefund', on_delete=models.PROTECT,
                                            null=True, editable=False, related_name='+')
    zero_waiver_refund = models.OneToOneField('orders.OrderRefund', on_delete=models.PROTECT,
                                              null=True, editable=False, related_name='+')
    posted_at = models.DateTimeField(null=True, blank=True)

    @property
    def current_settlement_base(self):
        return self.settlement_base - getattr(self, '_verified_completion_refund', 0)

    @property
    def current_income(self):
        waiver_deduction = getattr(self, '_verified_waiver_pending_deduction', 0)
        if self.current_settlement_base == self.settlement_base:
            return self.provider_income - waiver_deduction
        from .settlement import compute_provider_income
        return compute_provider_income(self.current_settlement_base, self.commission_type, self.commission_rate,
                                       self.commission_fixed)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['settlement', 'provider_account', 'version'], name='precise_settlement_version_provider'),
            models.UniqueConstraint(fields=['assignment', 'version'], name='precise_settlement_version_assignment'),
            models.CheckConstraint(condition=models.Q(version=0, handoff__isnull=True, transfer_event__isnull=True)
                | models.Q(version__in=(1, 2), handoff__isnull=False, transfer_event__isnull=False), name='precise_settlement_handoff_version'),
            models.CheckConstraint(condition=models.Q(settlement_base__gt=0, commission_rate__lte=100,
                provider_business_cycle__gt=0, provider_income__lte=models.F('settlement_base')),
                name='precise_settlement_share_amount_shape'),
            models.CheckConstraint(condition=models.Q(commission_type='PERCENT', commission_fixed=0, fixed_rule__isnull=True)
                | models.Q(commission_type='FIXED', commission_rate=0, fixed_rule__isnull=False, version=0,
                           commission_fixed__lte=models.F('settlement_base')),
                name='precise_settlement_share_commission_rule'),
            models.CheckConstraint(condition=(models.Q(zero_waiver_refund__isnull=True) & (
                models.Q(posted_at__isnull=True, income_transaction__isnull=True,
                                                        zero_completion_refund__isnull=True, zero_addon_refund__isnull=True)
                | models.Q(posted_at__isnull=False, provider_income=0, income_transaction__isnull=True,
                           zero_addon_refund__isnull=True)
                | models.Q(posted_at__isnull=False, income_transaction__isnull=True,
                           zero_completion_refund__isnull=False, zero_addon_refund__isnull=True)
                | models.Q(posted_at__isnull=False, provider_income__gt=0, income_transaction__isnull=True,
                           zero_completion_refund__isnull=True, zero_addon_refund__isnull=False)
                | models.Q(posted_at__isnull=False, provider_income__gt=0, income_transaction__isnull=False,
                           zero_completion_refund__isnull=True, zero_addon_refund__isnull=True)))
                | models.Q(posted_at__isnull=False, provider_income__gt=0, income_transaction__isnull=True,
                           zero_completion_refund__isnull=True, zero_addon_refund__isnull=True, zero_waiver_refund__isnull=False),
                name='precise_settlement_share_posting'),
        ]
