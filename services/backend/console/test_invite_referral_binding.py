from hashlib import sha256
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, LegacyAccountMap
from club_accounts.tokens import issue_account_tokens
from console.invite_referral_binding import AUDIT_RESOURCE, SCOPE
from console.models import AdminAuditLog
from engagement.models import PointLedger, RewardClaim
from engagement.retirement import preview_retirement, retire
from orders.inviter import buyer_inviter
from orders.tests.factories import make_console_user, make_user
from stores.context import store_context
from stores.models import Store
from wallet.models import IdempotencyKey, Transaction


SHARE_URL = '/api/club/invite-code/'
ADMIN_HOST = 'admin.esports.club'
FIRST_HOST = 'sl.esports.club'
SECOND_HOST = 'xa.esports.club'
FIRST_ALIAS = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'


def _store(slug, alias):
    return Store.objects.update_or_create(slug=slug, defaults={
        'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
    })[0]


def _client(account, host):
    return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])


def _staff(*permissions):
    user = make_console_user(permissions)
    account = ClubAccount.objects.create_account(username=user.username, account_type='STAFF')
    membership = user.admin_membership
    membership.account = account
    membership.save(update_fields=['account'])
    return _client(account, ADMIN_HOST), account, membership.roles.get()


def _boss(username, **fields):
    return ClubAccount.objects.create_account(username=username, account_type='BOSS', **fields)


def _legacy(account, **fields):
    user = make_user(username=account.username, **fields)
    LegacyAccountMap.objects.create(account=account, legacy_user_id=user.pk, legacy_role=user.role)
    return user


def _profile(account):
    return f'/api/admin/users/{account.pk}/'


def _payload(code, request_id='original-invite-request'):
    return {'invite_code': code, 'client_request_id': request_id}


@override_settings(ALLOWED_HOSTS=[ADMIN_HOST, FIRST_HOST], LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False)
class InviteReferralBindingTests(TestCase):
    databases = {'default', FIRST_ALIAS}

    def setUp(self):
        self.store = _store('shenglang', FIRST_ALIAS)
        with store_context(self.store):
            self.editor, self.operator, self.role = _staff('user:edit', 'user:view', 'user:retire')
            self.inviter = _boss('sharing-boss')
            self.owner = _boss('invited-boss')
            self.sharer = _client(self.inviter, FIRST_HOST)
        share = self.sharer.get(SHARE_URL)
        self.assertEqual(share.status_code, 200, share.content)
        self.assertEqual(share['Cache-Control'], 'no-store')
        self.assertEqual(set(share.data['data']), {'invite_code', 'source_version'})
        self.code = share.data['data']['invite_code']

    def test_staff_binding_and_same_request_recover_one_source_without_awards(self):
        with store_context(self.store):
            legacy_inviter, legacy_owner = _legacy(self.inviter), _legacy(self.owner, nickname='原档案昵称')
            original_ledgers = (Transaction.objects.count(), PointLedger.objects.count(), RewardClaim.objects.count())
        first = self.editor.patch(_profile(self.owner), _payload(self.code), format='json')
        self.assertEqual(first.status_code, 200, first.content)
        first_data = first.data['data']
        self.assertEqual(first_data, {'reference_id': first_data['reference_id'], 'client_request_id': 'original-invite-request',
            'source_version': 1, 'inviter_account_id': self.inviter.pk, 'replayed': False})
        replay = self.editor.patch(_profile(self.owner), _payload(self.code), format='json')
        self.assertEqual(replay.data['data'], {**first_data, 'replayed': True})
        self.assertEqual(self.editor.patch(_profile(self.owner), _payload(self.code, 'new-request'), format='json').status_code, 409)
        with store_context(self.store):
            self.owner.refresh_from_db()
            legacy_owner.refresh_from_db()
            self.assertEqual(buyer_inviter(self.owner, legacy_owner), (legacy_inviter, self.inviter, 0))
            self.assertEqual(legacy_owner.inviter_id, legacy_inviter.pk)
            self.assertEqual(legacy_owner.nickname, '原档案昵称')
            receipt = IdempotencyKey.objects.get(scope=SCOPE)
            self.assertEqual((receipt.pk, receipt.account_id), (first_data['reference_id'], self.operator.pk))
            self.assertEqual(receipt.response, {'source': {'version': 1, 'store_id': self.store.pk,
                'store_slug': self.store.slug, 'inviter_account_id': self.inviter.pk, 'inviter_business_cycle': 1},
                'code_sha256': sha256(self.code.encode('ascii')).hexdigest(), 'owner_account_id': self.owner.pk,
                'owner_business_cycle': 1})
            audit = AdminAuditLog.objects.get(path=_profile(self.owner))
            self.assertEqual((audit.resource, audit.operator_account_id), (AUDIT_RESOURCE, self.operator.pk))
            self.assertEqual(audit.request_body, {**receipt.response, 'client_request_id': receipt.request_id,
                                                 'reference_id': receipt.pk})
            self.assertEqual((Transaction.objects.count(), PointLedger.objects.count(), RewardClaim.objects.count()),
                             original_ledgers)

    def test_issuing_and_binding_use_the_current_boss_and_current_staff_permission(self):
        self.assertEqual(APIClient(HTTP_HOST=FIRST_HOST).get(SHARE_URL).status_code, 401)
        self.assertEqual(self.editor.get(SHARE_URL, HTTP_HOST=FIRST_HOST).status_code, 403)
        self.assertEqual(self.sharer.get(f'{SHARE_URL}?account_id={self.owner.pk}').status_code, 400)
        with store_context(self.store):
            viewer, _, _ = _staff('user:view')
            role_admin, _, _ = _staff('role:edit')
        self.assertEqual(viewer.patch(_profile(self.owner), _payload(self.code), format='json').status_code, 403)
        self.assertEqual(self.editor.patch(_profile(self.owner), _payload(self.code), format='json').status_code, 200)
        result = role_admin.patch(f'/api/admin/roles/{self.role.pk}/', {'permissions': ['user:view']}, format='json')
        self.assertEqual(result.status_code, 200, result.content)
        for key in ('original-invite-request', 'after-revocation'):
            self.assertEqual(self.editor.patch(_profile(self.owner), _payload(self.code, key), format='json').status_code, 403)

    def test_confirmed_native_legacy_and_pending_commission_terms_are_preserved(self):
        with store_context(self.store):
            original = _boss('original-inviter')
            existing = _boss('with-native-relation', inviter=original, inviter_commission_rate=15)
            legacy_only = _boss('with-legacy-relation')
            original_legacy = _legacy(original)
            legacy_owner = _legacy(legacy_only, inviter=original_legacy, inviter_commission_rate=8)
            pending_rate = _boss('rate-without-source', inviter_commission_rate=17)
        for account in (existing, legacy_only, pending_rate, self.inviter):
            with self.subTest(account=account.username):
                result = self.editor.patch(_profile(account), _payload(self.code), format='json')
                self.assertEqual(result.status_code, 409, result.content)
        with store_context(self.store):
            existing.refresh_from_db()
            legacy_only.refresh_from_db()
            legacy_owner.refresh_from_db()
            pending_rate.refresh_from_db()
            self.assertEqual((existing.inviter_id, existing.inviter_commission_rate), (original.pk, 15))
            self.assertEqual(buyer_inviter(legacy_only, legacy_owner), (original_legacy, original, 8))
            self.assertIsNone(legacy_only.inviter_id)
            self.assertEqual((pending_rate.inviter_id, pending_rate.inviter_commission_rate), (None, 17))
            self.assertFalse(IdempotencyKey.objects.filter(scope=SCOPE).exists())

    def test_ambiguous_sources_and_reused_request_ids_do_not_replace_the_source(self):
        with store_context(self.store):
            second = _boss('other-inviter')
            second_client = _client(second, FIRST_HOST)
        other_code = second_client.get(SHARE_URL).data['data']['invite_code']
        path = _profile(self.owner)
        for data in ({**_payload(self.code), 'inviter': second.pk}, _payload([self.code, other_code]),
                     {**_payload(self.code), 'inviter_commission_rate': 12}):
            result = self.editor.patch(path, data, format='json')
            self.assertEqual(result.status_code, 400, result.content)
        duplicate = f'{{"invite_code":"{self.code}","invite_code":"{other_code}","client_request_id":"duplicate"}}'
        self.assertEqual(self.editor.patch(path, duplicate, content_type='application/json').status_code, 400)
        self.assertEqual(self.editor.patch(path + '?invite_code=other', {'inviter': second.pk}, format='json').status_code, 400)
        first = self.editor.patch(path, _payload(self.code), format='json')
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(self.editor.patch(path, _payload(other_code), format='json').status_code, 409)
        self.assertEqual(self.editor.patch(path, _payload(self.code, 'ORIGINAL-INVITE-REQUEST'), format='json').status_code, 409)
        with store_context(self.store):
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.inviter_id, self.inviter.pk)
            self.assertEqual(AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE).count(), 1)

    def test_invalid_signature_and_old_cycle_code_require_a_current_code(self):
        invalid = self.editor.patch(_profile(self.owner), _payload(self.code + 'changed'), format='json')
        self.assertEqual(invalid.status_code, 409, invalid.content)
        with store_context(self.store):
            preview = preview_retirement(self.inviter, self.operator)
            self.assertTrue(preview['can_retire'], preview)
            retired = retire(self.inviter, self.operator, '测试邀请码的原周期失效', preview['confirmation_token'])
            new_client = _client(retired, FIRST_HOST)
            self.assertEqual(retired.business_cycle, 2)
        self.assertEqual(self.sharer.get(SHARE_URL).status_code, 401)
        outdated = self.editor.patch(_profile(self.owner), _payload(self.code), format='json')
        self.assertEqual(outdated.status_code, 409, outdated.content)
        new_code = new_client.get(SHARE_URL).data['data']['invite_code']
        self.assertNotEqual(new_code, self.code)
        self.assertEqual(self.editor.patch(_profile(self.owner), _payload(new_code), format='json').status_code, 200)
        with store_context(self.store):
            receipt = IdempotencyKey.objects.get(scope=SCOPE)
            self.assertEqual(receipt.response['source']['inviter_business_cycle'], 2)

    def test_audit_error_rolls_back_both_relations_and_keeps_request_retriable(self):
        with store_context(self.store):
            _legacy(self.inviter)
            legacy_owner = _legacy(self.owner)
        with patch('console.invite_referral_binding.AdminAuditLog.objects.create', side_effect=DatabaseError('audit')):
            with self.assertRaises(DatabaseError):
                self.editor.patch(_profile(self.owner), _payload(self.code), format='json')
        with store_context(self.store):
            self.owner.refresh_from_db()
            legacy_owner.refresh_from_db()
            self.assertIsNone(self.owner.inviter_id)
            self.assertIsNone(legacy_owner.inviter_id)
            self.assertFalse(IdempotencyKey.objects.filter(scope=SCOPE).exists())
        self.assertEqual(self.editor.patch(_profile(self.owner), _payload(self.code), format='json').status_code, 200)


@skipUnless('store_b' in settings.DATABASES, 'Requires two isolated stores')
@override_settings(ALLOWED_HOSTS=[ADMIN_HOST, FIRST_HOST, SECOND_HOST], LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False)
class InviteReferralStoreTests(TestCase):
    databases = {'default', FIRST_ALIAS, 'store_b'} if 'store_b' in settings.DATABASES else {'default', FIRST_ALIAS}

    def test_same_numeric_ids_and_request_id_cannot_cross_the_store(self):
        first, second = _store('shenglang', FIRST_ALIAS), _store('xinan', 'store_b')
        actors = []
        for store, host in ((first, FIRST_HOST), (second, SECOND_HOST)):
            with store_context(store):
                inviter = _boss(f'{store.slug}-inviter', pk=817005, account_no='PILOT817005')
                owner = _boss(f'{store.slug}-owner', pk=817006, account_no='PILOT817006')
                staff, _, _ = _staff('user:edit')
                actors.append((owner, staff, _client(inviter, host)))
        first_owner, first_staff, first_sharer = actors[0]
        second_owner, second_staff, second_sharer = actors[1]
        self.assertEqual(first_owner.pk, second_owner.pk)
        first_code = first_sharer.get(SHARE_URL).data['data']['invite_code']
        second_code = second_sharer.get(SHARE_URL).data['data']['invite_code']
        self.assertEqual(first_sharer.get(SHARE_URL, HTTP_HOST=SECOND_HOST).status_code, 401)
        wrong = second_staff.patch(_profile(second_owner), _payload(first_code), format='json')
        self.assertEqual(wrong.status_code, 409, wrong.content)
        with store_context(second):
            second_owner.refresh_from_db()
            self.assertIsNone(second_owner.inviter_id)
            self.assertFalse(IdempotencyKey.objects.filter(scope=SCOPE).exists())
        self.assertEqual(first_staff.patch(_profile(first_owner), _payload(first_code), format='json').status_code, 200)
        self.assertEqual(second_staff.patch(_profile(second_owner), _payload(second_code), format='json').status_code, 200)
        for store, owner in ((first, first_owner), (second, second_owner)):
            with store_context(store):
                owner.refresh_from_db()
                self.assertEqual(owner.inviter_id, 817005)
                receipt = IdempotencyKey.objects.get(scope=SCOPE)
                self.assertEqual(receipt.response['source']['store_slug'], store.slug)
                self.assertEqual(receipt.request_id, 'original-invite-request')
