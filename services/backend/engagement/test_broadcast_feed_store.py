from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import Broadcast
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from common.test_pk_alignment import align_store_pks_case


@override_settings(ALLOWED_HOSTS=['admin.esports.club', 'sl.esports.club', 'xa.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False)
@align_store_pks_case
class BroadcastFeedStoreTests(TestCase):
    databases = {'default', 'store_b'}

    @staticmethod
    def client_for(account, host):
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])

    def seed(self, store, host, content):
        with store_context(store):
            user = make_console_user(['engagement:view', 'engagement:edit'])
            operator = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = operator
            user.admin_membership.save(update_fields=['account'])
            customer = ClubAccount.objects.create_account(username='same-feed-customer', account_type='BOSS')
            now = timezone.now()
            row = Broadcast.objects.create(
                event_key='same-review-event', kind='REVIEW', content=content, account=customer,
                starts_at=now, expires_at=now + timedelta(days=1), published_at=now,
            )
            return row.pk, self.client_for(customer, host), self.client_for(operator, 'admin.esports.club')

    def test_customer_feed_hides_private_fields_and_respects_local_staff_hiding(self):
        first_pk, first_boss, first_staff = self.seed(resolve_store(), 'sl.esports.club', '声浪测试好评')
        second_pk, second_boss, _ = self.seed(xinan_store(), 'xa.esports.club', '兴安测试好评')
        self.assertEqual(first_pk, second_pk)
        feed = '/api/club/feed/?page=1&kind=REVIEW'
        detail = f'/api/admin/broadcasts/{first_pk}/'

        def items(client):
            response = client.get(feed)
            self.assertEqual(response.status_code, 200, response.data)
            return response.data['data']['items']

        first_items, second_items = items(first_boss), items(second_boss)
        for entries, content in ((first_items, '声浪测试好评'), (second_items, '兴安测试好评')):
            self.assertEqual(len(entries), 1)
            self.assertEqual(set(entries[0]), {'id', 'kind', 'content', 'created_at'})
            self.assertEqual(entries[0]['content'], content)
        self.assertEqual(first_boss.get(feed, HTTP_HOST='xa.esports.club').status_code, 401)
        self.assertEqual(first_boss.patch(detail, {'is_visible': False}, format='json').status_code, 403)
        self.assertEqual(items(first_boss), first_items)

        hidden = first_staff.patch(detail, {'is_visible': False}, format='json')
        self.assertEqual(hidden.status_code, 200, hidden.data)
        self.assertFalse(hidden.data['data']['is_visible'])
        self.assertEqual(items(first_boss), [])
        self.assertEqual(items(second_boss), second_items)
