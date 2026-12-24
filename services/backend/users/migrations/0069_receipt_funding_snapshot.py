from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('users', '0068_boss_password_recovery')]

    operations = [
        migrations.AddField(
            model_name='passreceiptusagestate',
            name='funding_snapshot',
            field=models.JSONField(editable=False, null=True),
        ),
    ]
