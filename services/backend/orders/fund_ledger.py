"""本店订单分类账。原流水保留业务凭证，分类账统一定位每笔收支和补资。"""
from django.db import models, router, transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Coalesce
from django.db.models.signals import post_save
from django.dispatch import receiver
from rest_framework.exceptions import ValidationError


# 来源模型、记账时间、业务原件、对应主单退款。不同来源的流水号可以相同。
RELEASES = {
    'refund': ('OrderPointsFundingRelease', 'created_at', 'posting_id', 'posting__points_refund__refund_id'),
    'transfer': ('OrderPointsTransferFundingRelease', 'created_at', 'revision_id', None),
    'post': ('PointsPostRefundTransferRelease', 'revision__created_at', 'revision_id', None),
    'followup': ('PointsFollowupTransferRelease', 'revision__created_at', 'revision_id', None),
    'addon': ('OrderAddonFundingRelease', 'run__created_at', 'run_id', None),
    'third': ('PointsThirdTransferRelease', 'revision__created_at', 'revision_id', None),
    'cancel': ('PointsPrestartCancelFundingRelease', 'created_at', 'evidence_id', 'evidence__points_refund__refund_id'),
    'precise': ('OrderPreciseFundingRelease', 'created_at', 'refund_id', 'refund_id'),
    'reservation': ('ReservationPointsCancelFundingRelease', 'created_at', 'evidence_id', 'evidence__points_refund__refund_id'),
}


class OrderFundEntry(models.Model):
    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='fund_entries')
    kind = models.CharField(max_length=24)
    event_id = models.PositiveBigIntegerField()
    source_id = models.PositiveBigIntegerField()
    amount = models.BigIntegerField()
    units = models.PositiveSmallIntegerField()
    occurred_at = models.DateTimeField()
    wallet_tx = models.OneToOneField('wallet.Transaction', null=True, on_delete=models.PROTECT, related_name='fund_entry')
    allocation = models.ForeignKey('orders.OrderPointsFundingAllocation', null=True, on_delete=models.PROTECT,
                                   related_name='fund_entries')
    refund_id = models.PositiveBigIntegerField(null=True)

    class Meta:
        indexes = [models.Index(fields=['order', 'kind', 'occurred_at'], name='order_fund_kind_time')]
        constraints = [
            models.UniqueConstraint(fields=['kind', 'event_id'], name='order_fund_source_once'),
            models.CheckConstraint(condition=Q(units__in=(10, 100)), name='order_fund_known_units'),
            models.CheckConstraint(condition=(
                Q(wallet_tx__isnull=False, wallet_tx=F('event_id'), allocation__isnull=True, refund_id__isnull=True)
                | Q(wallet_tx__isnull=True, allocation__isnull=False, kind='allocation',
                    allocation=F('event_id'), amount__gt=0, refund_id__isnull=True)
                | Q(wallet_tx__isnull=True, allocation__isnull=False, kind__in=tuple(RELEASES), amount__lt=0)
            ), name='order_fund_source_shape'),
        ]


@receiver(post_save, sender='wallet.Transaction')
def record_order_transaction(sender, instance, created, using, **kwargs):
    if created and instance.order_id and not kwargs['raw']:
        record_wallet([instance], using)


def record_wallet(rows, using):
    entries = [OrderFundEntry(order_id=r.order_id, kind='tx/' + r.tx_type, source_id=r.wallet_id,
                              event_id=r.pk, wallet_tx_id=r.pk, amount=r.amount,
                              units=r.coin_units_per_coin, occurred_at=r.created_at)
               for r in rows if r.order_id]
    if entries:
        OrderFundEntry.objects.using(using).bulk_create(entries)


def release_rows(query, kind):
    _, timestamp, source, refund = RELEASES[kind]
    return query.order_by().annotate(
        owner=Coalesce('allocation__redemption__order_id', 'allocation__service_order_id'),
        event_kind=Value(kind),
    ).values_list('owner', 'event_kind', 'pk', source, 'allocation_id', 'allocation__coin_units_per_coin',
                  timestamp, 'amount', refund or Value(None, output_field=models.BigIntegerField()))


def record_releases(rows, using):
    model = type(rows[0])
    kind = next(key for key, spec in RELEASES.items() if spec[0] == model.__name__)
    source = RELEASES[kind][2]
    # MySQL 批量插入不返回自增号。按业务唯一键取回同批原件。
    keys = {(getattr(r, source), r.allocation_id): r.amount for r in rows}
    query = model._base_manager.using(using).filter(
        allocation_id__in={k[1] for k in keys}, **{source + '__in': {k[0] for k in keys}})
    entries = []
    for order, _, pk, origin, allocation, units, at, amount, refund in release_rows(query, kind):
        if (origin, allocation) not in keys:
            continue
        if keys.pop((origin, allocation)) != amount:
            raise ValidationError('补资释放金额与原件不一致')
        entries.append(OrderFundEntry(order_id=order, kind=kind, event_id=pk, source_id=origin,
                                      allocation_id=allocation, amount=-amount, units=units,
                                      occurred_at=at, refund_id=refund))
    if keys or len(entries) != len(rows):
        raise ValidationError('本次补资释放缺少唯一原件')
    OrderFundEntry.objects.using(using).bulk_create(entries)


class ReleaseQuerySet(models.QuerySet):
    def bulk_create(self, objs, **kwargs):
        rows = list(objs)
        if not rows:
            return []
        if kwargs.get('ignore_conflicts') or kwargs.get('update_conflicts'):
            raise ValidationError('补资释放不能忽略或覆盖原件')
        self._for_write = True
        with transaction.atomic(using=self.db, savepoint=False):
            saved = super().bulk_create(rows, **kwargs)
            record_releases(saved, self.db)
            return saved


class FundingReleaseSource(models.Model):
    objects = ReleaseQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            return super().save(*args, **kwargs)
        using = kwargs.get('using') or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using, savepoint=False):
            super().save(*args, **kwargs)
            record_releases([self], using)


def wallet_entry_matches(tx, order):
    entry = getattr(tx, 'fund_entry', None)
    return bool(entry and entry._state.db == tx._state.db == order._state.db
                and entry.order_id == tx.order_id == order.pk and entry.event_id == tx.pk
                and entry.kind == 'tx/' + tx.tx_type and entry.source_id == tx.wallet_id
                and entry.amount == tx.amount and entry.units == tx.coin_units_per_coin
                and entry.occurred_at == tx.created_at)


def _later_income_skipped(tx, order, cutoff):
    """只读按期核对专用：仅整笔落在截止后的干净收入可跳过，其余一律保留核对。"""
    entry = getattr(tx, 'fund_entry', None)
    if (entry is None or entry.order_id != order.pk or entry.event_id != tx.pk
            or entry.kind != 'tx/' + tx.tx_type or entry.source_id != tx.wallet_id
            or tx.order_id != order.pk or tx.reversal_of_id is not None
            or tx.first_reversal is not None or tx.amount <= 0):
        return False
    if tx.tx_type not in ('INCOME', 'SHOP_INCOME') or tx.created_at is None:
        return False
    if entry.occurred_at != tx.created_at or entry.occurred_at.tzinfo is None:
        return False
    return entry.occurred_at >= cutoff


def wallet_transactions(order, checks=None, *, exclude_income_after=None):
    """原流水和分类账相互见证。核账报告保留差异，业务写入遇到差异即停止。

    exclude_income_after 仅供只读月报按期核对：整笔落在截止后的干净收入可跳过；
    跨截止、两侧时点不一致、丢失任一侧、错单、订单借贷、原付款退款与冲正仍逐笔核对。
    """
    from wallet.models import Transaction
    from .settlement import SettlementError

    using = router.db_for_read(Transaction, instance=order)
    # 冲正可能漏挂订单或尚未成功，仍须按原流水取最早时间。
    reversals = Transaction.objects.filter(reversal_of_id=models.OuterRef('pk')).order_by('created_at')
    base = Transaction.objects.using(using).select_related('fund_entry', 'wallet__user').annotate(
        first_reversal=models.Subquery(reversals.values('created_at')[:1])).order_by()
    # 两侧都按本单索引查，原流水移到别单或分类账漏记均不能消失。
    rows = list(base.filter(order=order).union(
        base.filter(fund_entry__order=order).exclude(order=order), all=True).order_by('pk'))
    for tx in rows:
        if exclude_income_after is not None and _later_income_skipped(tx, order, exclude_income_after):
            continue
        matches = wallet_entry_matches(tx, order)
        if not matches and (checks is None or tx.order_id != order.pk):
            if tx.tx_type == Transaction.TxType.REFUND:
                from .order_funds import RefundLedgerError
                raise RefundLedgerError('订单分类账与退款流水不一致')
            raise SettlementError('订单分类账与钱包流水不一致')
        if checks is not None:
            checks.compare(f'tx.{tx.pk}.ledger', True, matches)
    return rows


def funding_entries(ids):
    """按分配一次取账，逐笔对照原件。不得把缺失的记账行当作零余额。"""
    from django.apps import apps

    if not ids:
        return []
    allocation = apps.get_model('orders', 'OrderPointsFundingAllocation')
    raw = allocation.objects.filter(pk__in=ids).order_by().annotate(
        owner=Coalesce('redemption__order_id', 'service_order_id'), event_kind=Value('allocation'),
    ).values_list('owner', 'event_kind', 'pk', 'receipt_id', F('pk'), 'coin_units_per_coin',
                  'created_at', 'amount', Value(None, output_field=models.BigIntegerField()))
    sources = [release_rows(apps.get_model('orders', spec[0]).objects.filter(allocation_id__in=ids), kind)
               for kind, spec in RELEASES.items()]
    journal = OrderFundEntry.objects.filter(allocation_id__in=ids).order_by().values_list(
        'order_id', 'kind', 'event_id', 'source_id', 'allocation_id', 'units', 'occurred_at', 'amount', 'refund_id')
    # 用符号外的独立标记区分分配原件与正向记账，保留同额、同时事件。
    def tagged(query, stored):
        return query.annotate(stored=Value(stored))
    originals, entries = {}, {}
    for *row, stored in tagged(raw, False).union(*(tagged(q, False) for q in sources), tagged(journal, True), all=True):
        kind, key = row[1:3]
        if not stored and kind != 'allocation':
            row[7] = -row[7]
        target = entries if stored else originals
        if (kind, key) in target:
            raise ValidationError('订单分类账存在重复补资流水')
        target[kind, key] = row
    if originals != entries or not all(('allocation', pk) in entries for pk in ids):
        raise ValidationError('订单分类账与补资原件不一致')
    return sorted((row for row in entries.values() if row[1] != 'allocation'),
                  key=lambda row: (row[4], row[6], row[1], row[2]))
