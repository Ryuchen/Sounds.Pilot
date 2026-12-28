from django.db import migrations

from console.initial_seed import seed_users_data


class Migration(migrations.Migration):
    dependencies = [('identifiers', '0001_initial'), ('users', '0002_initial_fk')]
    operations = [migrations.RunPython(seed_users_data, migrations.RunPython.noop)]
