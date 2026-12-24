from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('orders', '0351_platform_fee_card_source')]
    operations = [
        migrations.AddField(
            model_name='orderprecisesettlement', name='calculation_snapshot',
            field=models.TextField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name='orderprecisesettlement', name='calculation_applied',
            field=models.BooleanField(default=False, editable=False),
        ),
    ]
