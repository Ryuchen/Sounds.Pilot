from django.db import migrations, models
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [('orders', '0359_addon_and_followup_collections')]

    operations = [
        migrations.AlterField(
            model_name='orderpointsrefund', name='created_at',
            field=models.DateTimeField(default=timezone.now, editable=False),
        ),
        migrations.AddField(
            model_name='orderpointsrefund',
            name='funding_snapshot',
            field=models.JSONField(editable=False, null=True),
        ),
    ]
