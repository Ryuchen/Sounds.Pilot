from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0352_precise_calculation_snapshot')]
    operations = [
        migrations.AddField(
            model_name='aftersaleincomeadjustment', name='refund_request_id',
            field=models.CharField(max_length=64, null=True, editable=False),
        ),
        migrations.AddField(
            model_name='orderrefund', name='approved_recovery',
            field=models.OneToOneField('orders.AfterSaleIncomeAdjustment', on_delete=models.PROTECT,
                                       null=True, editable=False, related_name='+'),
        ),
        migrations.AddField(
            model_name='order', name='wallet_split_snapshot',
            field=models.TextField(null=True, editable=False),
        ),
    ]
