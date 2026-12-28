from django.db import migrations

from console.initial_seed import seed_console_data


class Migration(migrations.Migration):
    dependencies = [('identifiers', '0001_initial'), ('console', '0002_initial_fk')]
    operations = [migrations.RunPython(seed_console_data, migrations.RunPython.noop)]
