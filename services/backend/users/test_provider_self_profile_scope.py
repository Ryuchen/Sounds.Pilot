from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_provider
from common.test_pk_alignment import align_store_pks_method
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store


@override_settings(ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False)
class ProviderSelfProfileScopeTests(TestCase):
    databases = {'default', 'store_b'}

    @staticmethod
    def seed(store, host, nickname, private_key):
        with store_context(store):
            user = make_provider(display_name=nickname, deposit_mode='EARNINGS')
            account = get_or_create_account_for_legacy_user(user)
            profile = user.escort_profile
            profile.account = account
            profile.dispatch_notification_preferences = {private_key: False}
            profile.save(update_fields=['account', 'dispatch_notification_preferences'])
            client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            return account, client

    @align_store_pks_method
    def test_self_preferences_do_not_follow_caller_supplied_account_or_cross_store_host(self):
        first, second = resolve_store(), xinan_store()
        self_account, self_client = self.seed(first, 'sl.esports.club', '声浪本人', 'own-example')
        other_account, other_client = self.seed(first, 'sl.esports.club', '声浪同事', 'peer-example')
        second_account, second_client = self.seed(second, 'xa.esports.club', '兴安同号', 'other-store-example')
        self.assertEqual(self_account.pk, second_account.pk)
        path = '/api/users/escorts/me/'

        def settings(client, query, name, key):
            result = client.get(path, query)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data['data']['display_name'], name)
            self.assertEqual(result.data['data']['dispatch_notification_preferences'], {key: False})

        settings(self_client, {'account_id': other_account.pk, 'provider_id': other_account.pk},
                 '声浪本人', 'own-example')
        settings(other_client, {'account_id': self_account.pk}, '声浪同事', 'peer-example')
        settings(second_client, {}, '兴安同号', 'other-store-example')
        self.assertEqual(self_client.get(path, HTTP_HOST='xa.esports.club').status_code, 401)

        detail = self_client.get(f'/api/users/escorts/{other_account.pk}/')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertTrue(detail.data['data']['display_name'].endswith('声浪同事'))
        self.assertNotIn('dispatch_notification_preferences', detail.data['data'])
