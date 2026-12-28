from django.db import migrations

from console.initial_seed import seed_engagement_data


class Migration(migrations.Migration):
    dependencies = [('identifiers', '0001_initial'), ('engagement', '0002_initial_fk')]
    operations = [migrations.RunPython(seed_engagement_data, migrations.RunPython.noop)]
