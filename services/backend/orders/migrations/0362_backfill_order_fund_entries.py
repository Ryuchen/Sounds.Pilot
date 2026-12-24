"""只读取原件，迁移期间须停止店库资金写入。"""
from django.db import migrations
from django.db.models.functions import Coalesce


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


def backfill(apps, schema_editor):
    alias = schema_editor.connection.alias
    entries = apps.get_model('orders', 'OrderFundEntry').objects.using(alias)

    def pages(model, **filters):
        query = model.objects.using(alias).filter(**filters).order_by('pk')
        last = 0
        while True:
            ids = list(query.filter(pk__gt=last).values_list('pk', flat=True)[:500])
            if not ids:
                break
            yield query.filter(pk__in=ids)
            last = ids[-1]

    for page in pages(apps.get_model('wallet', 'Transaction'), order_id__isnull=False):
        entries.bulk_create([entries.model(order_id=r.order_id, kind='tx/' + r.tx_type, event_id=r.pk,
            wallet_tx_id=r.pk, source_id=r.wallet_id, amount=r.amount, units=r.coin_units_per_coin,
            occurred_at=r.created_at) for r in page])
    for page in pages(apps.get_model('orders', 'OrderPointsFundingAllocation')):
        entries.bulk_create([entries.model(order_id=r.redemption.order_id if r.redemption_id else r.service_order_id,
            kind='allocation', event_id=r.pk, allocation_id=r.pk, source_id=r.receipt_id, amount=r.amount,
            units=r.coin_units_per_coin, occurred_at=r.created_at) for r in page.select_related('redemption')])
    for kind, (model, timestamp, source, refund) in RELEASES.items():
        for page in pages(apps.get_model('orders', model)):
            rows = page.annotate(owner=Coalesce('allocation__redemption__order_id', 'allocation__service_order_id')
                                 ).values_list('owner', 'pk', source, 'allocation_id', 'allocation__coin_units_per_coin',
                                               timestamp, 'amount', refund or 'pk')
            entries.bulk_create([entries.model(order_id=order, kind=kind, event_id=pk, source_id=origin,
                allocation_id=allocation, amount=-amount, units=units, occurred_at=at,
                refund_id=linked if refund else None) for order, pk, origin, allocation, units, at, amount, linked in rows])


class Migration(migrations.Migration):
    dependencies = [('orders', '0361_order_fund_entry')]
    operations = [migrations.RunPython(backfill, atomic=True)]
