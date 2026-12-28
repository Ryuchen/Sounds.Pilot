from django.db import migrations

from console.initial_seed import seed_stores_data


class Migration(migrations.Migration):
    dependencies = [('identifiers', '0001_initial'), ('stores', '0001_initial')]
    operations = [migrations.RunPython(seed_stores_data, migrations.RunPython.noop)]
