from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('orders', '0362_backfill_order_fund_entries'),
    ]

    operations = [
        migrations.AddField(
            model_name='earlycompletionhours',
            name='plan_snapshot',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='earlycompletionhours',
            name='selected_addon_payment_ids',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
