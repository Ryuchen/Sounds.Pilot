import copy
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.compliance import BUILTIN_RULES_SHA256, BUILTIN_RULES_V1, USER_NICKNAME, rules_sha256
from console.models import ContentComplianceReceipt
from orders.models import GameCategory
from orders.tests.factories import make_user
from stores.context import resolve_store, store_context
from stores.models import ComplianceRuleState, ComplianceRuleVersion
from stores.tests_hosts import xinan_store
from users.models import BossRegistrationChallenge, CustomerGameProfile


def publish_rules(version=2):
    rules = copy.deepcopy(list(BUILTIN_RULES_V1))
    row = ComplianceRuleVersion.objects.create(
        version=version, status=ComplianceRuleVersion.Status.PUBLISHED,
        rules=rules, rules_sha256=rules_sha256(rules),
    )
    ComplianceRuleState.objects.update_or_create(pk=1, defaults={'current_version': row})
    return row


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
class NicknameComplianceTests(TestCase):
    def setUp(self):
        self.rules = publish_rules()
        self.user = make_user(role='CUSTOMER', nickname='原始昵称')
        self.account = get_or_create_account_for_legacy_user(self.user)
        self.account.nickname = '原始昵称'
        self.account.save(update_fields=['nickname'])
        token, _ = issue_account_tokens(self.account)
        self.client = APIClient(HTTP_AUTHORIZATION='Bearer ' + token)

    def test_reserved_and_extreme_nicknames_are_rejected_without_change_or_receipt(self):
        for field, value in (('nickname', '官方客服'), ('game_nickname', '店长推荐'),
                             ('nickname', '全网最佳')):
            with self.subTest(field=field, value=value):
                response = self.client.patch('/api/users/me/', {field: value}, format='json')
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.data['code'], 400)
        self.account.refresh_from_db()
        self.assertEqual(self.account.nickname, '原始昵称')
        self.assertEqual(self.account.game_nickname, '')
        self.assertFalse(ContentComplianceReceipt.objects.exists())

    def test_game_profile_nickname_is_rejected_before_any_profile_write(self):
        category = GameCategory.objects.create(name='合规游戏资料测试')
        response = self.client.patch('/api/users/me/', {'game_profiles': [{
            'game_category': category.id, 'nickname': '客服小安', 'region': '国服',
        }]}, format='json')
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(CustomerGameProfile.objects.filter(account=self.account).exists())
        self.assertFalse(ContentComplianceReceipt.objects.exists())

    def test_clean_nickname_change_saves_and_records_current_rule_version(self):
        response = self.client.patch('/api/users/me/', {'nickname': '合规新昵称'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.account.refresh_from_db()
        self.assertEqual(self.account.nickname, '合规新昵称')
        receipt = ContentComplianceReceipt.objects.get(
            content_type='club_account', object_id=self.account.pk, field_name=USER_NICKNAME,
        )
        self.assertEqual(receipt.rule_version, self.rules.version)
        self.assertEqual(receipt.rule_set_sha256, BUILTIN_RULES_SHA256)
        self.assertEqual(receipt.actor_account_id, self.account.pk)
        self.assertEqual(receipt.actor_label, f'ACCOUNT:{self.account.pk}')
        unchanged = self.client.patch('/api/users/me/', {'nickname': '合规新昵称'}, format='json')
        self.assertEqual(unchanged.status_code, 200, unchanged.content)
        self.assertEqual(ContentComplianceReceipt.objects.count(), 1)

    def test_game_nickname_and_profile_nickname_changes_record_receipts_by_object(self):
        category = GameCategory.objects.create(name='游戏昵称测试')
        response = self.client.patch('/api/users/me/', {
            'game_nickname': '合规游戏昵称',
            'game_profiles': [{
                'game_category': category.id, 'nickname': '合规角色名', 'region': '国服', 'is_default': True,
            }],
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        profile = CustomerGameProfile.objects.get(account=self.account, game_category=category)
        profile_receipt = ContentComplianceReceipt.objects.get(
            content_type='customer_game_profile', object_id=profile.pk, field_name=USER_NICKNAME,
        )
        self.assertEqual(profile_receipt.rule_version, self.rules.version)
        account_receipt = ContentComplianceReceipt.objects.get(
            content_type='club_account', object_id=self.account.pk, field_name=USER_NICKNAME,
        )
        self.assertEqual(account_receipt.rule_version, self.rules.version)
        before = ContentComplianceReceipt.objects.count()
        unchanged = self.client.patch('/api/users/me/', {
            'game_nickname': '合规游戏昵称',
            'game_profiles': [{
                'game_category': category.id, 'nickname': '合规角色名', 'region': '国服', 'is_default': True,
            }],
        }, format='json')
        self.assertEqual(unchanged.status_code, 200, unchanged.content)
        self.assertEqual(ContentComplianceReceipt.objects.count(), before)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
                   COMPLIANCE_ALLOW_BUILTIN_BOOTSTRAP=False)
class NicknameComplianceUnavailableTests(TestCase):
    def test_missing_published_rules_rejects_nickname_change(self):
        ComplianceRuleState.objects.filter(pk=1).update(current_version=None)
        user = make_user(role='CUSTOMER', nickname='原始昵称')
        account = get_or_create_account_for_legacy_user(user)
        account.nickname = '原始昵称'
        account.save(update_fields=['nickname'])
        token, _ = issue_account_tokens(account)
        response = APIClient(HTTP_AUTHORIZATION='Bearer ' + token).patch(
            '/api/users/me/', {'nickname': '合规新昵称'}, format='json',
        )
        self.assertEqual(response.status_code, 503, response.content)
        account.refresh_from_db()
        self.assertEqual(account.nickname, '原始昵称')
        self.assertFalse(ContentComplianceReceipt.objects.exists())


@override_settings(ALLOWED_HOSTS=['*'], LEGACY_FORCE_AUTH_COMPAT=False,
                   LICENSE_ACCOUNT_ADMISSION_ENABLED=False)
class BossRegistrationNicknameComplianceTests(TestCase):
    def setUp(self):
        self.rules = publish_rules()
        self.client = APIClient(HTTP_HOST='sl.esports.club')
        self.codes = []
        patch('users.boss_registration.send_verification_code',
              side_effect=lambda phone, code: self.codes.append((phone, code))).start()
        self.addCleanup(patch.stopall)

    def challenge(self):
        response = self.client.post(
            '/api/users/boss-registration/sms/', {'phone': '13800001111'}, format='json',
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['smsChallenge'], self.codes[-1][1]

    def register(self, challenge, code, nickname):
        return self.client.post('/api/users/boss-registration/', {
            'smsChallenge': challenge, 'smsCode': code, 'username': 'boss-compliance',
            'password': 'Example-Password-2026', 'nickname': nickname,
        }, format='json')

    def test_reserved_nickname_is_rejected_before_account_creation_and_clean_retry_is_receipted(self):
        challenge, code = self.challenge()
        rejected = self.register(challenge, code, '官方客服')
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(rejected.data['code'], 400)
        self.assertFalse(ClubAccount.objects.filter(username='boss-compliance').exists())
        self.assertFalse(get_user_model().objects.filter(username='boss-compliance').exists())
        self.assertFalse(BossRegistrationChallenge.objects.filter(consumed=True).exists())
        self.assertFalse(ContentComplianceReceipt.objects.exists())
        accepted = self.register(challenge, code, '合规新用户')
        self.assertEqual(accepted.status_code, 201, accepted.data)
        account = ClubAccount.objects.get(username='boss-compliance')
        self.assertEqual(account.nickname, '合规新用户')
        receipt = ContentComplianceReceipt.objects.get(
            content_type='club_account', object_id=account.pk, field_name=USER_NICKNAME,
        )
        self.assertEqual(receipt.rule_version, self.rules.version)
        self.assertEqual(receipt.rule_set_sha256, BUILTIN_RULES_SHA256)
        self.assertEqual(receipt.actor_account_id, account.pk)

    def test_receipt_failure_rolls_back_account_and_keeps_challenge_usable(self):
        challenge, code = self.challenge()
        with patch('users.boss_registration.record_content_receipt', side_effect=DatabaseError('receipt offline')):
            with self.assertRaises(DatabaseError):
                self.register(challenge, code, '合规新用户')
        self.assertFalse(ClubAccount.objects.filter(username='boss-compliance').exists())
        self.assertFalse(get_user_model().objects.filter(username='boss-compliance').exists())
        row = BossRegistrationChallenge.objects.get(nonce=challenge)
        self.assertFalse(row.consumed)
        self.assertFalse(ContentComplianceReceipt.objects.exists())
        retried = self.register(challenge, code, '合规新用户')
        self.assertEqual(retried.status_code, 201, retried.data)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
                   STORE_DATABASE_ALIASES=('store_b',))
class NicknameComplianceStoreIsolationTests(TestCase):
    databases = {'default', 'store_b'}

    def setUp(self):
        self.rules = publish_rules()

    def seed(self, store, host, nickname):
        with store_context(store):
            user = make_user(role='CUSTOMER', nickname=nickname)
            account = get_or_create_account_for_legacy_user(user)
            account.nickname = nickname
            account.save(update_fields=['nickname'])
            token, _ = issue_account_tokens(account)
            return account, APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def test_receipts_and_nickname_writes_stay_in_the_request_store_and_account(self):
        first, second = resolve_store(), xinan_store()
        account_a, client_a = self.seed(first, 'sl.esports.club', '声浪原昵称')
        account_b, client_b = self.seed(second, 'xa.esports.club', '兴安原昵称')
        crossed = client_a.patch('/api/users/me/', {'nickname': '越店昵称'}, format='json',
                                 HTTP_HOST='xa.esports.club')
        self.assertEqual(crossed.status_code, 401, crossed.content)
        first_change = client_a.patch('/api/users/me/', {'nickname': '声浪合规昵称'}, format='json')
        self.assertEqual(first_change.status_code, 200, first_change.content)
        second_change = client_b.patch('/api/users/me/', {'nickname': '兴安合规昵称'}, format='json')
        self.assertEqual(second_change.status_code, 200, second_change.content)
        with store_context(first):
            account_a.refresh_from_db()
            self.assertEqual(account_a.nickname, '声浪合规昵称')
            receipts_a = list(ContentComplianceReceipt.objects.all())
            self.assertEqual(len(receipts_a), 1)
            self.assertEqual((receipts_a[0].object_id, receipts_a[0].actor_account_id),
                             (account_a.pk, account_a.pk))
            self.assertEqual(receipts_a[0].rule_version, self.rules.version)
        with store_context(second):
            account_b.refresh_from_db()
            self.assertEqual(account_b.nickname, '兴安合规昵称')
            receipts_b = list(ContentComplianceReceipt.objects.all())
            self.assertEqual(len(receipts_b), 1)
            self.assertEqual((receipts_b[0].object_id, receipts_b[0].actor_account_id),
                             (account_b.pk, account_b.pk))
            self.assertEqual(receipts_b[0].rule_version, self.rules.version)
        self.assertNotEqual(receipts_a[0].content_sha256, receipts_b[0].content_sha256)
