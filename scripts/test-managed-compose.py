"""Read-only tests of the actual Docker Compose model; never starts a service."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import unittest


ROOT = Path(__file__).resolve().parent.parent


class ManagedComposeTests(unittest.TestCase):
    def model(self, *files, omit=(), extra_env=None):
        env = {'PATH': os.environ.get('PATH', os.defpath)}
        values = {'DJANGO_SECRET_KEY': 'compose-test-only-not-a-real-key-00000000',
                  'DJANGO_ALLOWED_HOSTS': 'api.test', 'PILOT_API_DOMAIN': 'api.test', 'PILOT_ADMIN_DOMAIN': 'admin.test',
                  'PILOT_SL_DOMAIN': 'sl.esports.club', 'PILOT_XINAN_DOMAIN': 'xa.esports.club',
                  'MYSQL_HOST': 'mysql.internal.test', 'MYSQL_PORT': '3307',
                  'MYSQL_USER': 'pilot_test', 'MYSQL_PASSWORD': 'compose-test-only', 'MYSQL_DATABASE': 'pilot_test',
                  'MYSQL_SSL_CA_FILE': '/dev/null'}
        if 'deploy/compose/docker-compose.remote.yml' in files:
            values['MYSQL_ROOT_PASSWORD'] = 'compose-test-root-only'
        values.update(extra_env or {})
        values = {key: value for key, value in values.items() if key not in omit}
        env.update(values)
        command = ['docker', 'compose', '--env-file', '/dev/null']
        for file in files:
            command += ['-f', str(ROOT / file)]
        run = subprocess.run(command + ['config', '--no-env-resolution', '--format', 'json'],
                             env=env, capture_output=True, text=True)
        if omit:
            self.assertNotEqual(run.returncode, 0, 'Missing required setting was accepted')
            return
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def test_no_embedded_database_or_public_backend_ports(self):
        model = self.model('deploy/compose/docker-compose.managed.yml')
        self.assertNotIn('db', model['services'])
        self.assertNotIn('mysql_data', model['volumes'])
        for name, service in model['services'].items():
            self.assertNotIn('db', service.get('depends_on', {}))
            if name != 'gateway':
                self.assertFalse(service.get('ports'))

    def test_all_backend_processes_use_identical_tls_credentials_and_migration_gate(self):
        services = self.model('deploy/compose/docker-compose.managed.yml')['services']
        expected = services['migrate']['environment']
        for name in ['web', 'celery-worker', 'celery-beat']:
            self.assertEqual(services[name]['environment'], expected)
            self.assertEqual(services[name]['depends_on']['migrate']['condition'], 'service_completed_successfully')
        for name in ['migrate', 'web', 'celery-worker', 'celery-beat']:
            self.assertEqual(services[name]['secrets'][0]['source'], 'mysql_ca')
        self.assertEqual(expected['MYSQL_HOST'], 'mysql.internal.test')
        self.assertEqual(expected['MYSQL_PORT'], '3307')
        self.assertEqual(expected['MYSQL_SSL_CA'], '/run/secrets/mysql_ca')
        self.assertEqual(services['web']['deploy']['replicas'], 2)
        self.assertEqual(services['celery-beat'].get('deploy', {}).get('replicas', 1), 1)

    def test_business_release_flags_match_existing_embedded_release(self):
        managed = self.model('deploy/compose/docker-compose.managed.yml')['services']
        embedded = self.model('deploy/compose/docker-compose.remote.yml', 'deploy/compose/docker-compose.release.yml')['services']
        for name in ['migrate', 'web', 'celery-worker', 'celery-beat']:
            for key, value in embedded[name]['environment'].items():
                if not key.startswith('MYSQL_'):
                    self.assertEqual(managed[name]['environment'][key], value, key)
        for name in ['web', 'celery-worker', 'celery-beat', 'admin-web', 'provider-h5', 'boss-web', 'gateway']:
            self.assertEqual(managed[name]['image'], embedded[name]['image'])
        self.assertIn('check_mysql_readiness', managed['migrate']['command'][-1].split('migrate_stores')[0])
        self.assertIn('migrate_stores', managed['migrate']['command'][-1])

    def test_missing_required_managed_settings_fail_during_configuration(self):
        for key in ['MYSQL_HOST', 'MYSQL_USER', 'MYSQL_PASSWORD', 'MYSQL_DATABASE', 'MYSQL_SSL_CA_FILE']:
            with self.subTest(key=key):
                self.model('deploy/compose/docker-compose.managed.yml', omit=(key,))

    def test_wechat_h5_configuration_is_opt_in_and_backend_only(self):
        settings = {'WECHAT_H5_APPID': 'wx0000000000000000',
                    'WECHAT_H5_SECRET': secrets.token_hex(16),
                    'WECHAT_H5_ALLOWED_ORIGINS': 'https://boss.test,https://admin.test',
                    'WECHAT_H5_API_ORIGIN': 'https://api.test'}
        for files in [('deploy/compose/docker-compose.managed.yml',),
                      ('deploy/compose/docker-compose.remote.yml', 'deploy/compose/docker-compose.release.yml')]:
            for configured in (False, True):
                with self.subTest(files=files, configured=configured):
                    injected = settings if configured else {}
                    services = self.model(*files, extra_env=injected)['services']
                    for name in ['migrate', 'web', 'celery-worker', 'celery-beat']:
                        environment = services[name]['environment']
                        self.assertEqual(environment['WECHAT_MOCK_LOGIN'], 'false')
                        for key in settings:
                            self.assertTrue(environment.get(key) == injected.get(key, ''),
                                            f'{name} has unexpected {key} configuration')
                    for name in ['admin-web', 'provider-h5', 'boss-web', 'gateway']:
                        self.assertTrue(settings.keys().isdisjoint(services[name].get('environment', {})))
                        self.assertTrue(settings.keys().isdisjoint(services[name].get('build', {}).get('args', {})))

    def test_wechat_recharge_credentials_are_forwarded_and_mounted_read_only(self):
        credential = '/run/secrets/wechat-recharge/merchants.json'
        host_dir = '/etc/pilot/wechat-recharge'
        for files in [('deploy/compose/docker-compose.managed.yml',),
                      ('deploy/compose/docker-compose.remote.yml', 'deploy/compose/docker-compose.release.yml'),
                      ('deploy/compose/docker-compose.yml',)]:
            for extra_env in ({}, {'WECHAT_RECHARGE_CREDENTIALS_FILE': credential,
                                   'WECHAT_RECHARGE_CREDENTIALS_HOST_DIR': host_dir}):
                with self.subTest(files=files, extra_env=extra_env):
                    services = self.model(*files, extra_env=extra_env)['services']
                    for name in ['migrate', 'web', 'celery-worker', 'celery-beat']:
                        service = services[name]
                        self.assertEqual(service['environment'].get('WECHAT_RECHARGE_CREDENTIALS_FILE'),
                                         extra_env.get('WECHAT_RECHARGE_CREDENTIALS_FILE', ''))
                        mounts = [volume for volume in service.get('volumes', [])
                                  if volume.get('target') == '/run/secrets/wechat-recharge']
                        self.assertEqual(len(mounts), 1, name)
                        mount = mounts[0]
                        self.assertTrue(mount.get('read_only'))
                        expected_source = extra_env.get('WECHAT_RECHARGE_CREDENTIALS_HOST_DIR')
                        if expected_source:
                            self.assertEqual(mount['source'], expected_source)
                        else:
                            self.assertTrue(Path(mount['source']).is_dir(), mount['source'])
                    for name in ['admin-web', 'provider-h5', 'boss-web', 'gateway']:
                        if name not in services:
                            continue
                        self.assertNotIn('WECHAT_RECHARGE_CREDENTIALS_FILE',
                                         services[name].get('environment', {}))
                        self.assertFalse(any(volume.get('target') == '/run/secrets/wechat-recharge'
                                             for volume in services[name].get('volumes', [])))

    def test_release_build_paths_and_three_store_entries_resolve(self):
        for files in [('deploy/compose/docker-compose.managed.yml',),
                      ('deploy/compose/docker-compose.remote.yml', 'deploy/compose/docker-compose.release.yml')]:
            with self.subTest(files=files):
                model = self.model(*files)
                self.assertEqual(model['name'], 'pilot-release')
                for volume in model['volumes'].values():
                    self.assertTrue(volume['name'].startswith('pilot-release_'))
                services = model['services']
                for name, app in [('admin-web', 'admin'), ('provider-h5', 'provider'), ('boss-web', 'boss')]:
                    build = services[name]['build']
                    self.assertEqual(Path(build['context']).resolve(), ROOT)
                    self.assertTrue((ROOT / build['dockerfile']).is_file())
                    self.assertEqual(build['args']['PILOT_APP'], app)
                    self.assertFalse(services[name].get('ports'))
                environment = services['web']['environment']
                for hostname in ('sl.esports.club', 'xa.esports.club', 'admin.test'):
                    self.assertIn(hostname, environment['DJANGO_ALLOWED_HOSTS'])
                mount = next(v for v in services['gateway']['volumes'] if v.get('target') == '/etc/caddy/Caddyfile')
                self.assertEqual(Path(mount['source']).resolve(), ROOT / 'deploy/Caddyfile')


if __name__ == '__main__':
    unittest.main()
