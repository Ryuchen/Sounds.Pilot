from django.db import migrations

from console.initial_seed import seed_club_accounts_data


class Migration(migrations.Migration):
    dependencies = [('identifiers', '0001_initial'), ('club_accounts', '0002_initial_fk')]
    operations = [migrations.RunPython(seed_club_accounts_data, migrations.RunPython.noop)]
