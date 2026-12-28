from django.db import migrations

REMOVED_FEATURES = ('ADVANCED_ANALYTICS', 'WHITE_LABEL_API')


def remove_dead_feature_overrides(apps, schema_editor):
    Override = apps.get_model('stores', 'LicenseTierFeatureOverride')
    Override.objects.using(schema_editor.connection.alias).filter(feature__in=REMOVED_FEATURES).delete()


class Migration(migrations.Migration):
    dependencies = [('stores', '0056_remove_closure_dead_models')]
    operations = [migrations.RunPython(remove_dead_feature_overrides, migrations.RunPython.noop)]
