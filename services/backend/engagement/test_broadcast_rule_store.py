from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from engagement.models import Broadcast, BroadcastRule
from engagement.services import broadcast
from orders.tests.factories import make_console_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from common.test_pk_alignment import align_store_pks_case


@override_settings(ALLOWED_HOSTS=['admin.esports.club'], LEGACY_FORCE_AUTH_COMPAT=False)
@align_store_pks_case
class BroadcastRuleStoreTests(TestCase):
    databases = {'default', 'store_b'}

    @staticmethod
    def staff(perms):
        user = make_console_user(perms)
        operator = get_or_create_account_for_legacy_user(user)
        user.admin_membership.account = operator
        user.admin_membership.save(update_fields=['account'])
        return APIClient(HTTP_HOST='admin.esports.club',
            HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(operator)[0])

    def test_disabling_same_numbered_rule_only_suppresses_its_own_stores_new_broadcast(self):
        first, second = resolve_store(), xinan_store()
        with store_context(first):
            writer = self.staff(['engagement:view', 'engagement:edit'])
            first_rule = BroadcastRule.objects.create(kind='REVIEW', template='声浪好评 {nickname}')
            first_customer = ClubAccount.objects.create_account(
                username='same-customer', nickname='声浪顾客', account_type='BOSS',
            )
        with store_context(second):
            reader = self.staff(['engagement:view'])
            second_rule = BroadcastRule.objects.create(kind='REVIEW', template='兴安好评 {nickname}', mask_nickname=True)
            second_customer = ClubAccount.objects.create_account(
                username='same-customer', nickname='兴安顾客', account_type='BOSS',
            )
        self.assertEqual(first_rule.pk, second_rule.pk)
        path = f'/api/admin/broadcast-rules/{first_rule.pk}/'
        self.assertEqual(reader.patch(path, {'enabled': False}, format='json').status_code, 403)
        update = writer.patch(path, {'enabled': False}, format='json')
        self.assertEqual(update.status_code, 200, update.data)
        self.assertFalse(update.data['data']['enabled'])
        self.assertTrue(reader.get(path).data['data']['enabled'])

        with store_context(first), self.captureOnCommitCallbacks(using=first.database_alias) as first_queue:
            self.assertIsNone(broadcast('REVIEW', 'same-review-id', account=first_customer))
            self.assertFalse(Broadcast.objects.filter(event_key='same-review-id').exists())
        self.assertEqual(first_queue, [])
        with store_context(second), self.captureOnCommitCallbacks(using=second.database_alias) as second_queue:
            row = broadcast('REVIEW', 'same-review-id', account=second_customer)
            self.assertEqual(row.content, '兴安好评 兴**')
            self.assertEqual(broadcast('REVIEW', 'same-review-id', account=second_customer), row)
            self.assertEqual(Broadcast.objects.filter(event_key='same-review-id').count(), 1)
        # Captured but not executed: this test must never send a real message.
        self.assertEqual(len(second_queue), 1)
