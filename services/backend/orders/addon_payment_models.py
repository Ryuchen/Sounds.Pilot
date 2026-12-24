from django.db import models
from django.db.models.lookups import Exact
from wallet.money import LEGACY_COIN_UNITS, convert_coin_units


class OrderAddonPayment(models.Model):
    """Independent payment receipt; no earnings are released at payment time."""

    intent = models.OneToOneField('orders.OrderAddonIntent', on_delete=models.PROTECT, related_name='payment')
    buyer_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, related_name='+')
    operator = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    inviter = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+',
                                null=True, blank=True)
    commission_fee = models.PositiveIntegerField()
    provider_income = models.PositiveIntegerField()
    inviter_income = models.PositiveIntegerField()
    inviter_rate = models.PositiveSmallIntegerField()
    store_income = models.PositiveIntegerField()
    principal = models.PositiveIntegerField()
    collected_units = models.PositiveIntegerField(default=0)
    funding_required = models.PositiveIntegerField()
    benefit_terms = models.JSONField()
    paid_at = models.DateTimeField()

    @property
    def coin_units_per_coin(self):
        return self.intent.confirmation_coin_units_per_coin or LEGACY_COIN_UNITS

    def funding_amount(self, amount):
        return convert_coin_units(amount, LEGACY_COIN_UNITS, self.coin_units_per_coin)

    def business_amount(self, amount):
        return convert_coin_units(amount, self.coin_units_per_coin, LEGACY_COIN_UNITS)

    def matches_buyer_debit_amount(self):
        return (self.buyer_transaction.coin_units_per_coin == self.coin_units_per_coin
                and self.buyer_transaction.amount == -self.funding_amount(self.intent.amount))

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Exact(
                models.F('principal') + models.F('collected_units') + models.F('funding_required'),
                models.F('provider_income') + models.F('inviter_income') + models.F('store_income')),
                name='addon_payment_funding_balance'),
            models.CheckConstraint(condition=models.Q(inviter_rate__range=(0, 100)), name='addon_payment_inviter_rate_valid'),
        ]


class OrderAddonFundingAllocation(models.Model):
    payment = models.ForeignKey(OrderAddonPayment, on_delete=models.PROTECT, related_name='allocations')
    lot = models.ForeignKey('engagement.PointFundingLot', on_delete=models.PROTECT, related_name='+')
    kind = models.CharField(max_length=16, choices=[('PREPAID', '本金'), ('GIFT', '赠送'),
                                                   ('COMPENSATION', '赔付')])
    amount = models.PositiveBigIntegerField()
    refunded_amount = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['payment', 'lot', 'kind'], name='addon_funding_source_unique'),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name='addon_funding_amount_positive'),
            models.CheckConstraint(condition=models.Q(kind__in=['PREPAID', 'GIFT', 'COMPENSATION']),
                                   name='addon_funding_kind_valid'),
            models.CheckConstraint(condition=models.Q(refunded_amount__lte=models.F('amount')),
                                   name='addon_funding_refund_lte_amount'),
        ]
