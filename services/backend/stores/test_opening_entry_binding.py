from django.db import InterfaceError, connections
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from stores.models import PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store, StoreDomain, StoreRoutingRevision
from stores.platform_auth import issue_tokens


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True,
    STORE_FIRST_OPEN_ENABLED=True,
    ALLOWED_HOSTS=['admin.esports.club', 'xa.esports.club', 'sl.esports.club'],
    STORE_HOST_BINDINGS={'xa.esports.club': 'xinan', 'sl.esports.club': 'shenglang'},
)
class OpeningEntryBindingTests(TestCase):
    databases = {'default', 'store_a', 'store_b'}

    def setUp(self):
        Store.objects.update_or_create(slug='shenglang', defaults={'database_alias': 'store_a'})
        # The local-preview directory entry is the provisioning lock anchor.
        Store.objects.update_or_create(slug='local-preview', defaults={
            'name': '本地预览', 'database_alias': 'default', 'status': Store.Status.ACTIVE,
        })
        self.store = Store.objects.create(
            slug='xinan', name='兴安电竞', database_alias='store_b',
            status=Store.Status.CONFIGURING, initialized_at=timezone.now(),
        )
        actor = PlatformAccount.objects.create(
            username='entry-check', phone='13800001111', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=actor, role='SUPER_ADMIN', scope_slug='*')
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        self.client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        self.url = f'/api/admin/platform/store-management/{self.store.pk}/setup/readiness'

    def test_other_store_or_unapproved_host_never_satisfies_entry_readiness(self):
        StoreDomain.objects.create(store=self.store, hostname='pilot-alt.example.test', active=True)
        for provider_url, expected in (
            ('https://sl.esports.club/player', False),
            ('https://pilot-alt.example.test/player', False),
            ('https://xa.esports.club/boss', False),
            ('https://xa.esports.club/player', True),
        ):
            with self.subTest(provider_url=provider_url):
                self.store.boss_url = 'https://xa.esports.club/boss'
                self.store.provider_url = provider_url
                self.store.save(update_fields=['boss_url', 'provider_url'])
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 200, response.data)
                rows = {row['key']: row for row in response.data['data']['checks']}
                self.assertEqual(rows['store_domain']['details']['allowed_domains'], ['xa.esports.club'])
                self.assertEqual(rows['store_entries']['details'], {
                    'boss_configured': True,
                    'provider_configured': expected,
                })
                self.assertEqual(rows['store_entries']['status'], 'READY' if expected else 'BLOCKED')

    def test_dynamic_domain_overridden_by_deployment_cannot_pass_opening_preflight(self):
        for hostname in ('sl.esports.club', 'admin.esports.club'):
            StoreDomain.objects.create(store=self.store, hostname=hostname, active=True)
            with self.subTest(hostname=hostname):
                self.store.boss_url = f'https://{hostname}/boss'
                self.store.provider_url = f'https://{hostname}/player'
                self.store.save(update_fields=['boss_url', 'provider_url'])
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 200, response.data)
                rows = {row['key']: row for row in response.data['data']['checks']}
                self.assertEqual(rows['store_domain']['details']['allowed_domains'], ['xa.esports.club'])
                self.assertEqual(rows['store_entries']['status'], 'BLOCKED')
                self.assertEqual(rows['store_entries']['details'], {
                    'boss_configured': False,
                    'provider_configured': False,
                })

    def test_tenant_driver_disconnect_fails_closed_in_read_and_confirmation(self):
        def disconnected(execute, sql, params, many, context):
            if sql.lstrip().upper().startswith('SELECT'):
                raise InterfaceError('isolated store driver disconnected')
            return execute(sql, params, many, context)

        with connections['store_b'].execute_wrapper(disconnected):
            for response in (
                self.client.get(self.url),
                self.client.post(self.url, {'confirm': True}, format='json'),
            ):
                self.assertEqual(response.status_code, 503, response.content)
                self.assertNotContains(response, 'isolated store driver disconnected', status_code=503)

        self.store.refresh_from_db()
        self.assertEqual(self.store.status, Store.Status.CONFIGURING)
        self.assertFalse(StoreRoutingRevision.objects.filter(store=self.store).exists())
        self.assertFalse(PlatformAuditEvent.objects.filter(
            action='store.first_opened', target_store_slug=self.store.slug,
        ).exists())
