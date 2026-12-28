from django.db import migrations

REMOVED_PERMISSIONS = {'payment_fee:view', 'payment_fee:edit'}


def remove_payment_fee_permissions(apps, schema_editor):
    Role = apps.get_model('console', 'AdminRole')
    alias = schema_editor.connection.alias
    for role in Role.objects.using(alias).all():
        current = list(role.permissions or [])
        cleaned = [p for p in current if p not in REMOVED_PERMISSIONS]
        if cleaned != current:
            role.permissions = cleaned
            role.save(using=alias, update_fields=['permissions'])


class Migration(migrations.Migration):
    dependencies = [('console', '0044_main_order_waiver_permission')]
    operations = [migrations.RunPython(remove_payment_fee_permissions, migrations.RunPython.noop)]
