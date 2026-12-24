from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0353_order_wallet_split')]
    operations = [
        migrations.AddField(
            model_name='aftersaleincomeadjustment', name='shop_reversal',
            field=models.OneToOneField('wallet.Transaction', null=True, editable=False,
                                       on_delete=models.PROTECT, related_name='+'),
        ),
        migrations.AddField(
            model_name='aftersaleincomeadjustment', name='refund_amount_hundredths',
            field=models.PositiveBigIntegerField(null=True, editable=False),
        ),
    ]
