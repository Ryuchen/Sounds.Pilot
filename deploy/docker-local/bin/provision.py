"""Initialize new Docker-owned stores through the ordinary management commands."""
import os
import sys
from unittest.mock import patch

import django

django.setup()

from django.core.management import call_command
from stores.management.commands import bootstrap_platform_admin
from stores.models import PlatformAccount, Store


def provision_store(slug, name, host, alias, phone, password_env):
    base = f'http://{host}:18080'
    args = {
        'slug': slug, 'name': name, 'database': alias,
        'boss_url': f'{base}/boss/', 'provider_url': f'{base}/player/',
        'admin_url': 'http://admin.pilot.localhost:18080/',
    }
    store = Store.objects.filter(slug=slug).first()
    if store and store.initialized_at is not None:
        call_command('migrate_stores', slug=slug, verbosity=0)
        return
    call_command('provision_store', **args, create_database=True,
                 admin_username=f'{slug}-local-admin', admin_phone=phone,
                 password_env=password_env)


if os.environ.get('DJANGO_SETTINGS_MODULE') != 'config.docker_dev_settings':
    raise RuntimeError('Provisioning is only available in the Pilot Docker development stack.')

call_command('migrate', database='default', interactive=False, verbosity=0)
call_command('check_mysql_readiness')
provision_store('shenglang', '声浪电竞', 'sl.pilot.localhost', 'tenant_shenglang',
                '10000000001', 'PILOT_SHENGLANG_ADMIN_PASSWORD')
provision_store('xinan', '兴安电竞', 'xa.pilot.localhost', 'tenant_xinan',
                '10000000002', 'PILOT_XINAN_ADMIN_PASSWORD')

if not PlatformAccount.objects.filter(username='pilot-local-platform').exists():
    # Supply generated bootstrap input without opening an external channel or printing the password.
    with (patch.object(sys.stdin, 'isatty', return_value=True),
          patch.object(bootstrap_platform_admin, 'getpass',
                       return_value=os.environ['PILOT_PLATFORM_ADMIN_PASSWORD'])):
        call_command('bootstrap_platform_admin', username='pilot-local-platform',
                     phone='10000000003', nickname='本机平台管理员')

call_command('collectstatic', interactive=False, verbosity=0)
