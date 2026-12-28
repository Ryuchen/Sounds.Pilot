from copy import deepcopy
from hashlib import sha256
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from common.compliance import BUILTIN_RULES_V1, PROVIDER_FEED_TEXT, check_content_against_rules
from console.ban_utils import apply_ban
from console.models import AdminAuditLog, AdminMembership, AdminRole, ContentComplianceReceipt
from stores.context import store_context
from stores.models import (
    ComplianceRuleVersion, PlatformAccount, PlatformRoleGrant, Store, StoreDomain, StoreProvisioningClaim,
)
from stores.platform_auth import issue_tokens

from .models import (
    ProviderFeedDraft, ProviderFeedModerationAction, ProviderFeedModerationGrant, ProviderFeedPublication,
    ProviderFeedReviewRequest,
)


ADMIN = '/api/admin/provider-feed/'
CLUB = '/api/club/provider-feed/'
RULES = '/api/admin/platform/compliance-rules'
FIRST_ADMIN = 6101
MODERATOR = 6102
OTHER_ADMIN = 6103
AUTHOR = 6104
BOSS = 6105
DRAFT = 6201
REVIEW = 6301


@override_settings(PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False,
                   ALLOWED_HOSTS=['admin.esports.club', 'feed-a.test', 'feed-b.test'])
class ProviderFeedModerationTests(TestCase):
    databases = {'default', 'store_a', 'store_b'}

    @classmethod
    def setUpTestData(cls):
        cls.stores = {}
        cls.texts = {'a': '甲店陪玩今晚在线', 'b': '乙店陪玩今晚在线'}
        for key, text in cls.texts.items():
            store = Store.objects.create(slug=f'feed-{key}', name=f'动态隔离店 {key}', database_alias=f'store_{key}',
                                         status=Store.Status.ACTIVE, initialized_at=timezone.now())
            StoreDomain.objects.create(store=store, hostname=f'feed-{key}.test')
            StoreProvisioningClaim.objects.create(
                store=store, database_fingerprint=key * 64, admin_username='first-admin',
            )
            cls.stores[key] = store
            with store_context(store):
                role, _ = AdminRole.objects.get_or_create(code='super_admin', defaults={'name': '门店超管', 'permissions': ['admin:edit']})
                editor = AdminRole.objects.create(code='editor', name='编辑', permissions=['engagement:edit', 'content:view'])
                for pk, name, assigned_role in ((FIRST_ADMIN, 'first-admin', role), (MODERATOR, 'editor', editor),
                                                 (OTHER_ADMIN, 'other-admin', role)):
                    account = cls._account(pk, name, 'STAFF')
                    user = get_user_model().objects.create_user(username=name, role='ADMIN')
                    AdminMembership.objects.create(account=account, user=user).roles.add(assigned_role)
                author = cls._account(AUTHOR, 'provider', 'PROVIDER')
                cls._account(BOSS, 'boss', 'BOSS')
                draft = ProviderFeedDraft.objects.create(
                    pk=DRAFT, author=author, business_cycle=author.business_cycle, text=text,
                    client_request_id='original-draft',
                )
                ProviderFeedReviewRequest.objects.create(
                    pk=REVIEW, draft=draft, author=author, draft_version=1,
                    submitted_text=text, client_request_id='original-review',
                )
        cls.platform_account = PlatformAccount.objects.create(
            username='feed-rules-admin', phone='13800001234', is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=cls.platform_account, role='SUPER_ADMIN', scope_slug='*')

    @staticmethod
    def _account(pk, username, role):
        return ClubAccount.objects.create_account(
            id=pk, username=username, account_no=f'PILOT{pk:06d}', nickname=username, account_type=role,
        )

    def client_for(self, pk, *, store='a', host=None):
        with store_context(self.stores[store]):
            token = issue_account_tokens(ClubAccount.objects.get(pk=pk))[0]
        if host is None:
            host = 'admin.esports.club' if pk in (FIRST_ADMIN, MODERATOR, OTHER_ADMIN) else f'feed-{store}.test'
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def data(self, response, status=200):
        self.assertEqual(response.status_code, status, response.content)
        return response.data['data']

    def publish_rules(self, *, applies=True, extra_term=None):
        token, _ = issue_tokens(self.platform_account, 'SMS', self.platform_account.phone)
        client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        rules = list(deepcopy(BUILTIN_RULES_V1))
        common = next(rule for rule in rules if rule['code'] == 'EXTREME_WORD_COMMON')
        if applies:
            common['applies_to'].append(PROVIDER_FEED_TEXT)
        if extra_term:
            common['terms'].append(extra_term)
        draft = self.data(client.post(RULES, {'rules': rules}, format='json'), 201)
        return self.data(client.post(f'{RULES}/{draft["version"]}/publish', {}, format='json'))

    def grant(self, *, store='a'):
        return self.data(self.client_for(FIRST_ADMIN, store=store).post(f'{ADMIN}grants/{MODERATOR}/grant/', {
            'expected_version': 0, 'client_request_id': 'original-grant',
        }, format='json'))

    def action(self, client, action, request_id, *, review=REVIEW, version=1, **fields):
        return client.post(f'{ADMIN}review-requests/{review}/{action}/', {
            'client_request_id': request_id, 'draft_version': version, **fields,
        }, format='json')

    def publish(self, *, store='a'):
        moderator = self.client_for(MODERATOR, store=store)
        approval = self.data(self.action(moderator, 'approve', 'original-approval'))
        return self.data(self.action(moderator, 'publish', 'original-publication', approval_id=approval['decision_id']))

    def owner_review(self, *, store='a'):
        return self.data(self.client_for(AUTHOR, store=store).get(f'{CLUB}drafts/{DRAFT}/review-requests/{REVIEW}/'))

    def public_rows(self, *, store='a'):
        return self.data(self.client_for(BOSS, store=store).get(f'{CLUB}publications/'))['list']

    @override_settings(ISOLATED_CONTROL_PLANE=True)
    def test_two_stores_publish_scoped_snapshots_and_original_receipts(self):
        release = self.publish_rules()
        for key in ('a', 'b'):
            self.assertTrue(self.grant(store=key)['is_active'])
            self.assertEqual(self.public_rows(store=key), [])
            staff = self.client_for(MODERATOR, store=key)
            self.assertEqual(self.data(staff.get(f'{ADMIN}review-requests/'))['list'][0]['text'], self.texts[key])
            self.assertEqual(self.data(staff.get(f'{ADMIN}review-requests/{REVIEW}/'))['draft_id'], DRAFT)
        first = self.publish()
        self.assertEqual(self.public_rows(store='b'), [])
        second = self.publish(store='b')
        for key, result in (('a', first), ('b', second)):
            self.assertEqual(result['review_id'], REVIEW)
            self.assertEqual(result['rule_version'], release['version'])
            self.assertEqual(result['content_sha256'], sha256(self.texts[key].encode()).hexdigest())
            self.assertEqual(self.owner_review(store=key)['moderation']['status'], 'PUBLISHED')
            response = self.client_for(BOSS, store=key).get(f'{CLUB}publications/{result["publication_id"]}/')
            public = self.data(response)
            self.assertEqual(public['text'], self.texts[key])
            self.assertEqual(set(public), {'id', 'text', 'published_version', 'published_at', 'author'})
            self.assertIn('no-store', response['Cache-Control'])
            self.assertEqual(self.publish(store=key), result)
            wrong_host = 'feed-b.test' if key == 'a' else 'feed-a.test'
            wrong = self.client_for(BOSS, store=key, host=wrong_host)
            self.assertEqual(wrong.get(f'{CLUB}publications/{public["id"]}/').status_code, 401)
            with store_context(self.stores[key]):
                self.assertEqual(ProviderFeedPublication.objects.count(), 1)
                self.assertEqual(ProviderFeedModerationAction.objects.count(), 3)
                audit = AdminAuditLog.objects.get(resource='provider-feed-publish')
                self.assertEqual(audit.request_body['client_request_id'], 'original-publication')
                self.assertEqual(audit.request_body['after']['rule_version'], release['version'])
                self.assertEqual(audit.operator_account_id, MODERATOR)
                self.assertNotIn(self.texts[key], str(audit.request_body))
        self.assertEqual(APIClient(HTTP_HOST='feed-a.test').get(f'{CLUB}publications/').status_code, 401)
        self.assertEqual(self.client_for(AUTHOR).get(f'{CLUB}publications/').status_code, 403)

    def test_grant_requires_bound_first_admin_and_revocation_blocks_original_session(self):
        self.publish_rules()
        root = self.client_for(FIRST_ADMIN)
        other_root = self.client_for(OTHER_ADMIN)
        staff = self.client_for(MODERATOR)
        grant_url = f'{ADMIN}grants/{MODERATOR}/grant/'
        body = {'expected_version': 0, 'client_request_id': 'original-grant'}
        self.assertEqual(other_root.post(grant_url, body, format='json').status_code, 403)
        self.assertEqual(staff.get(f'{ADMIN}review-requests/{REVIEW}/').status_code, 403)
        self.assertEqual(self.action(root, 'approve', 'without-grant').status_code, 403)
        self.assertEqual(self.action(staff, 'approve', 'without-grant').status_code, 403)
        grant = self.grant()
        approval = self.data(self.action(staff, 'approve', 'approved-before-revocation'))
        self.assertEqual(self.action(self.client_for(MODERATOR, store='b'), 'approve', 'wrong-store').status_code, 403)
        revoked = self.data(root.post(f'{ADMIN}grants/{MODERATOR}/revoke/', {
            'expected_version': 1, 'client_request_id': 'original-revoke',
        }, format='json'))
        self.assertEqual((revoked['is_active'], revoked['version']), (False, 2))
        self.assertEqual(self.action(staff, 'approve', 'approved-before-revocation').status_code, 403)
        self.assertEqual(self.action(staff, 'publish', 'revoked', approval_id=approval['decision_id']).status_code, 403)
        self.assertEqual(self.data(root.post(grant_url, body, format='json')), grant)
        self.assertEqual(self.data(root.get(f'{ADMIN}grants/{MODERATOR}/')), revoked)
        self.assertEqual(root.post(grant_url, {**body, 'client_request_id': 'stale-grant'}, format='json').status_code, 409)
        with store_context(self.stores['a']):
            self.assertEqual(ProviderFeedModerationAction.objects.count(), 3)
            self.assertFalse(ProviderFeedPublication.objects.exists())
            self.assertFalse(ProviderFeedModerationGrant.objects.get(account_id=MODERATOR).is_active)

    def test_staff_review_distinguishes_used_approval_from_unpublished_approval(self):
        release = self.publish_rules()
        self.grant()
        self.grant(store='b')
        staff = self.client_for(MODERATOR)
        detail = f'{ADMIN}review-requests/{REVIEW}/'
        approved = self.data(self.action(staff, 'approve', 'first-approval'))
        self.assertIsNone(self.data(staff.get(detail))['publication'])

        published = self.data(self.action(
            staff, 'publish', 'first-publication', approval_id=approved['decision_id'],
        ))
        original = {'id': published['publication_id'], 'approval_id': approved['decision_id'], 'approval': approved}
        self.assertEqual(self.data(staff.get(detail))['publication'], {**original, 'status': 'PUBLISHED'})
        publications = f'{ADMIN}publications/?before_id={original["id"] + 1}'
        listing = staff.get(publications)
        self.assertIn('no-store', listing['Cache-Control'])
        self.assertEqual(self.data(listing)['list'][0]['approval'], approved)
        self.assertEqual(self.data(self.client_for(MODERATOR, store='b').get(publications))['list'], [])
        self.data(staff.post(f'{ADMIN}publications/{original["id"]}/withdraw/', {
            'published_version': 1, 'reason': '下架后核对原发布', 'client_request_id': 'first-takedown',
        }, format='json'))
        self.assertEqual(self.data(staff.get(publications))['list'], [])

        withdrawn = self.data(staff.get(detail))
        history = {**original, 'status': 'TAKEN_DOWN'}
        self.assertEqual(withdrawn['publication'], history)
        self.assertEqual(withdrawn['moderation'], approved)
        self.assertEqual(withdrawn['moderation']['rule_version'], release['version'])
        self.assertIsNone(self.data(self.client_for(MODERATOR, store='b').get(detail))['publication'])
        self.assertEqual(self.client_for(OTHER_ADMIN).get(detail).status_code, 403)
        self.assertNotIn('publication', self.owner_review())

        current_rules = self.publish_rules(extra_term='联合复核换版测试词')
        stale = self.data(staff.get(detail))
        self.assertEqual(stale['moderation'], {'status': 'PENDING_REVIEW'})
        self.assertEqual(stale['publication'], history)
        self.assertEqual(self.action(staff, 'publish', 'expired-approval',
                                     approval_id=approved['decision_id']).status_code, 409)

        renewed = self.data(self.action(staff, 'approve', 'renewed-approval'))
        self.assertNotEqual(renewed['decision_id'], original['approval_id'])
        self.assertEqual(renewed['rule_version'], current_rules['version'])
        self.assertNotEqual(renewed['rule_version'], approved['rule_version'])
        latest = self.data(staff.get(detail))
        self.assertEqual(latest['moderation'], renewed)
        self.assertEqual(latest['publication'], history)
        self.data(self.action(staff, 'publish', 'renewed-publication', approval_id=renewed['decision_id']))
        self.data(self.client_for(FIRST_ADMIN).post(f'{ADMIN}grants/{MODERATOR}/revoke/', {
            'expected_version': 1, 'client_request_id': 'revoke-publication-reader',
        }, format='json'))
        self.assertEqual(staff.get(publications).status_code, 403)
        self.assertEqual(staff.get(detail).status_code, 403)

    def test_staff_membership_replacement_does_not_inherit_the_grant(self):
        self.grant()
        moderator = self.client_for(MODERATOR)
        with store_context(self.stores['a']):
            former = AdminMembership.objects.get(account_id=MODERATOR)
            user_id = former.user_id
            former.delete()
            AdminMembership.objects.create(account_id=MODERATOR, user_id=user_id)
        self.assertEqual(moderator.get(f'{ADMIN}review-requests/').status_code, 403)
        status = self.data(self.client_for(FIRST_ADMIN).get(f'{ADMIN}grants/{MODERATOR}/'))
        self.assertEqual((status['is_active'], status['version']), (False, 1))

    def test_updated_draft_blocks_old_evidence_but_old_publication_can_be_removed(self):
        self.publish_rules()
        self.grant()
        original = self.publish()
        with store_context(self.stores['a']):
            ProviderFeedDraft.objects.filter(pk=DRAFT).update(text='甲店新版本', version=2)
            self.assertEqual(ProviderFeedReviewRequest.objects.get(pk=REVIEW).submitted_text, self.texts['a'])
        staff = self.client_for(MODERATOR)
        self.assertEqual(self.action(staff, 'approve', 'old-draft').status_code, 409)
        self.assertEqual(self.action(staff, 'publish', 'old-draft-publish', approval_id=original['approval_id']).status_code, 409)
        self.assertEqual(self.public_rows()[0]['text'], self.texts['a'])
        self.assertEqual(self.data(staff.get(f'{ADMIN}publications/'))['list'][0]['published_version'], 1)
        withdraw_url = f'{ADMIN}publications/{original["publication_id"]}/withdraw/'
        request = {'published_version': 2, 'reason': '移除旧动态', 'client_request_id': 'original-down'}
        self.assertEqual(staff.post(withdraw_url, request, format='json').status_code, 409)
        request['published_version'] = 1
        after = self.data(staff.post(withdraw_url, request, format='json'))
        self.assertEqual(after['status'], 'TAKEN_DOWN')
        self.assertEqual(self.data(staff.post(withdraw_url, request, format='json')), after)
        self.assertEqual(self.public_rows(), [])
        self.assertEqual(self.client_for(BOSS).get(f'{CLUB}publications/{original["publication_id"]}/').status_code, 404)
        with store_context(self.stores['a']):
            self.assertTrue(ProviderFeedPublication.objects.filter(pk=original['publication_id']).exists())
            self.assertEqual(AdminAuditLog.objects.filter(resource='provider-feed-take-down').count(), 1)
            self.assertEqual(ContentComplianceReceipt.objects.count(), 1)

        review = self.data(self.client_for(AUTHOR).post(f'{CLUB}drafts/{DRAFT}/review-requests/', {
            'draft_version': 2, 'client_request_id': 'updated-review',
        }, format='json'))['id']
        approved = self.data(self.action(staff, 'approve', 'approve-updated', review=review, version=2))
        self.data(self.action(staff, 'publish', 'publish-updated', review=review, version=2,
                              approval_id=approved['decision_id']))
        self.assertEqual(self.public_rows()[0]['text'], '甲店新版本')

    def test_legacy_and_changed_rules_leave_pending_until_current_proof_exists(self):
        old = self.publish_rules(applies=False)
        self.grant()
        staff = self.client_for(MODERATOR)
        self.assertEqual(self.action(staff, 'approve', 'same-approval').status_code, 503)
        self.assertNotIn('moderation', self.owner_review())
        self.assertEqual(self.public_rows(), [])
        first = self.publish_rules()
        approved = self.data(self.action(staff, 'approve', 'same-approval'))
        self.assertEqual(approved['rule_version'], first['version'])
        newest = self.publish_rules(extra_term='合成新版禁用语')
        self.assertEqual(self.action(staff, 'publish', 'same-approval', approval_id=approved['decision_id']).status_code, 409)
        self.assertEqual(self.action(staff, 'publish', 'same-publish', approval_id=approved['decision_id']).status_code, 409)
        self.assertNotIn('moderation', self.owner_review())
        self.assertEqual(self.data(self.action(staff, 'approve', 'same-approval')), approved)
        renewed = self.data(self.action(staff, 'approve', 'current-approval'))
        with store_context(self.stores['a']):
            ProviderFeedModerationAction.objects.filter(pk=renewed['decision_id']).update(compliance_receipt=None)
        self.assertEqual(self.action(staff, 'publish', 'same-publish', approval_id=renewed['decision_id']).status_code, 409)
        self.assertEqual(self.public_rows(), [])
        self.assertNotIn('moderation', self.owner_review())
        repaired = self.data(self.action(staff, 'approve', 'restored-approval'))
        published = self.data(self.action(staff, 'publish', 'same-publish', approval_id=repaired['decision_id']))
        self.assertEqual(published['rule_version'], newest['version'])
        for publication, field in ((old, 'STORE_INTRODUCTION'), (first, PROVIDER_FEED_TEXT)):
            historical = ComplianceRuleVersion.objects.get(version=publication['version'])
            evidence = check_content_against_rules(field, self.texts['a'], historical.rules, version=historical.version)
            self.assertEqual(evidence.digest, historical.rules_sha256)
        with store_context(self.stores['a']):
            self.assertEqual(ContentComplianceReceipt.objects.get(pk=approved['compliance_receipt_id']).rule_version,
                             first['version'])

    def test_rule_hit_cannot_create_an_approval_and_staff_can_reject_the_original(self):
        self.publish_rules(extra_term=self.texts['a'])
        self.grant()
        moderator = self.client_for(MODERATOR)
        self.assertEqual(self.action(moderator, 'approve', 'blocked-term').status_code, 400)
        self.assertNotIn('moderation', self.owner_review())
        rejected = self.data(self.action(moderator, 'reject', 'original-rejection', reason='含禁用词'))
        self.assertEqual(rejected['status'], 'REJECTED')
        self.assertEqual(self.owner_review()['moderation']['reason'], '含禁用词')
        self.assertEqual(self.action(moderator, 'publish', 'rejected-publish', approval_id=rejected['decision_id']).status_code, 409)
        self.assertEqual(self.public_rows(), [])
        with store_context(self.stores['a']):
            self.assertEqual(ProviderFeedReviewRequest.objects.get(pk=REVIEW).submitted_text, self.texts['a'])
            self.assertFalse(ContentComplianceReceipt.objects.exists())

    def test_staff_can_reject_an_unpublished_approval_after_a_rule_change(self):
        self.publish_rules()
        self.grant()
        moderator = self.client_for(MODERATOR)
        former = self.data(self.action(moderator, 'approve', 'old-approval'))
        self.publish_rules(extra_term=self.texts['a'])
        self.assertNotIn('moderation', self.owner_review())
        self.assertEqual(self.action(moderator, 'approve', 'new-rule-hit').status_code, 400)
        rejected = self.data(self.action(moderator, 'reject', 'reject-stale-approval', reason='新版规则要求驳回'))
        self.assertEqual(rejected['status'], 'REJECTED')
        self.assertEqual(self.owner_review()['moderation']['status'], 'REJECTED')
        with store_context(self.stores['a']):
            retained = ProviderFeedModerationAction.objects.get(pk=former['decision_id'])
            self.assertEqual(retained.compliance_receipt.rule_version, former['rule_version'])
            self.assertFalse(ProviderFeedPublication.objects.exists())

    def test_author_ban_blocks_reads_and_new_moderation_while_other_store_is_untouched(self):
        self.publish_rules()
        self.grant()
        self.grant(store='b')
        result = self.publish()
        other = self.publish(store='b')
        buyer = self.client_for(BOSS)
        with store_context(self.stores['a']):
            apply_ban(ClubAccount.objects.get(pk=AUTHOR), '隔离验收封禁作者')
        self.assertEqual(self.public_rows(), [])
        self.assertEqual(buyer.get(f'{CLUB}publications/{result["publication_id"]}/').status_code, 404)
        self.assertEqual(self.action(self.client_for(MODERATOR), 'approve', 'after-ban').status_code, 404)
        self.assertEqual(self.public_rows(store='b')[0]['id'], other['publication_id'])
        with store_context(self.stores['a']):
            apply_ban(ClubAccount.objects.get(pk=BOSS), '隔离验收封禁买家')
        self.assertEqual(buyer.get(f'{CLUB}publications/').status_code, 401)

    def test_published_snapshot_keeps_its_rule_and_requires_intact_evidence(self):
        self.publish_rules()
        self.grant()
        result = self.publish()
        self.publish_rules(applies=False)
        self.assertEqual(self.public_rows()[0]['text'], self.texts['a'])
        with store_context(self.stores['a']):
            ContentComplianceReceipt.objects.filter(pk=result['compliance_receipt_id']).update(rule_set_sha256='0' * 64)
        self.assertEqual(self.public_rows(), [])
        self.assertEqual(self.client_for(BOSS).get(f'{CLUB}publications/{result["publication_id"]}/').status_code, 404)
        self.assertNotIn('moderation', self.owner_review())
        withdrawn = self.data(self.client_for(MODERATOR).post(f'{ADMIN}publications/{result["publication_id"]}/withdraw/', {
            'published_version': 1, 'reason': '移除待核动态', 'client_request_id': 'withdraw-no-rule',
        }, format='json'))
        self.assertEqual(withdrawn['status'], 'TAKEN_DOWN')

    def test_author_withdrawal_immediately_hides_its_publication(self):
        self.publish_rules()
        self.grant()
        published = self.publish()
        self.assertEqual(self.client_for(AUTHOR).delete(f'{CLUB}drafts/{DRAFT}/').status_code, 200)
        self.assertEqual(self.public_rows(), [])
        self.assertEqual(self.client_for(BOSS).get(f'{CLUB}publications/{published["publication_id"]}/').status_code, 404)

    def test_audit_failure_rolls_back_publication_and_original_key(self):
        self.publish_rules()
        self.grant()
        moderator = self.client_for(MODERATOR)
        approval = self.data(self.action(moderator, 'approve', 'original-approval'))
        with patch('engagement.provider_feed_moderation.AdminAuditLog.objects.create', side_effect=DatabaseError('audit failed')):
            failed = self.action(moderator, 'publish', 'original-publication', approval_id=approval['decision_id'])
        self.assertEqual(failed.status_code, 503)
        with store_context(self.stores['a']):
            self.assertFalse(ProviderFeedPublication.objects.exists())
            self.assertFalse(ProviderFeedModerationAction.objects.filter(client_request_id='original-publication').exists())
            self.assertIsNone(ProviderFeedDraft.objects.get(pk=DRAFT).current_publication_id)
        result = self.data(self.action(moderator, 'publish', 'original-publication', approval_id=approval['decision_id']))
        self.assertEqual(self.public_rows()[0]['id'], result['publication_id'])
