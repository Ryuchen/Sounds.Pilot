from django.db import models


class OrderAddonIntent(models.Model):
    """A reviewed purchase intent; it never represents a payment or entitlement."""

    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='addon_intents')
    segment = models.ForeignKey('orders.OrderParticipationSegment', on_delete=models.PROTECT, related_name='+')
    provider = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    addon = models.ForeignKey('orders.ServiceItem', on_delete=models.PROTECT, related_name='+')
    buyer = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    operator = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    request_id = models.CharField(max_length=80)
    request_hash = models.CharField(max_length=64)
    confirmation_coin_units_per_coin = models.PositiveSmallIntegerField(
        choices=[(10, '十分位'), (100, '百分位')], null=True, editable=False,
    )
    unit = models.CharField(max_length=12)
    quantity = models.PositiveIntegerField()
    unit_price = models.PositiveIntegerField()
    amount = models.PositiveIntegerField()
    principal = models.PositiveIntegerField()
    gift = models.PositiveIntegerField(default=0)
    compensation = models.PositiveIntegerField(default=0)
    config_version = models.PositiveIntegerField()
    condition_mode = models.CharField(max_length=16)
    condition_snapshot = models.CharField(max_length=500, blank=True, default='')
    addon_name = models.CharField(max_length=100)
    commission_snapshot = models.JSONField()
    confirmation = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['order', 'request_id'], name='addon_intent_request_unique'),
            models.CheckConstraint(condition=models.Q(confirmation_coin_units_per_coin__isnull=True)
                | models.Q(confirmation_coin_units_per_coin__in=(10, 100)), name='addon_intent_confirmation_units_valid'),
            models.CheckConstraint(condition=models.Q(quantity__gte=1), name='addon_intent_quantity_positive'),
            models.CheckConstraint(condition=models.Q(amount=models.F('unit_price') * models.F('quantity')),
                                   name='addon_intent_price_total_valid'),
            models.CheckConstraint(condition=models.Q(amount=models.F('principal') + models.F('gift') + models.F('compensation')),
                                   name='addon_intent_sources_sum'),
            models.CheckConstraint(condition=models.Q(condition_mode__in=['NONE', 'STAFF_REVIEW']),
                                   name='addon_intent_condition_valid'),
            models.CheckConstraint(condition=models.Q(unit__in=['HOUR', 'ROUND', 'ITEM', 'PACKAGE']),
                                   name='addon_intent_unit_valid'),
        ]

    @classmethod
    def payment_scope(cls, order, *, allow_unpaid, payment_intent_id):
        """只看已付款的加购。付款检查还要包含本次指定的草稿。"""

        query = order.addon_intents.select_related('segment', 'payment')
        target = payment_intent_id if allow_unpaid else None
        if target is not None:
            target = cls._meta.pk.get_prep_value(target)
            query = query.filter(models.Q(payment__isnull=False) | models.Q(pk=target))
        elif not allow_unpaid:
            query = query.filter(payment__isnull=False)
        intents = list(query.order_by('pk'))
        ids = {intent.pk for intent in intents}
        if len(ids) != len(intents) or (target is not None and target not in ids):
            return []
        return intents
