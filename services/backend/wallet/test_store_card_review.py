from concurrent.futures import Future, ThreadPoolExecutor
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount
from common.mysql_test_support import require_disposable_mysql
from console.models import AdminAuditLog, AdminMembership, AdminRole
from stores.context import store_context
from stores.db import transaction
from stores.models import PlatformAccount, PlatformRoleGrant, Store
from stores.platform_accounts import AccountChangeError
from stores.platform_auth import issue_tokens
from wallet import store_card_models
from wallet.models import PrepaidCardProduct, SystemConfig
from wallet.store_card_models import (
    REVIEW_REQUIRED_KEY, review_store_card_tier, save_store_card_draft, set_store_card_review_required,
    set_store_card_tier_enabled,
)


TERMS = {
    'name': '定向测试卡档', 'opening_fen': 1_000, 'minimum_renewal_fen': 100,
    'principal_ceiling_fen': 2_000, 'price_rate': 97, 'eligible_service_ids': [32],
    'promised_perks': [],
}


class _StoreCardReviewFixtures:
    def setUp(self):
        if connections['default'].vendor == 'mysql':
            for alias in self.databases:
                require_disposable_mysql(connections[alias])
        alias = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'
        self.store, _ = Store.objects.update_or_create(slug='shenglang', defaults={
            'name': '声浪', 'database_alias': alias, 'status': Store.Status.ACTIVE,
            'initialized_at': timezone.now(),
        })
        self.actor, self.token = self.platform('card-platform', PlatformRoleGrant.Role.SUPER_ADMIN)
        with store_context(self.store):
            self.editor = self.editor_for_store()

    def platform(self, username, role, scope='*'):
        account = PlatformAccount.objects.create(username=username, phone='10000000000', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=account, role=role, scope_slug=scope)
        token, _ = issue_tokens(account, 'SMS', account.phone)
        return account, AccessToken(token)

    def editor_for_store(self, *, permissions=('dictionary:edit',)):
        user = get_user_model().objects.create(username='card-dictionary-editor', role='ADMIN')
        account = ClubAccount.objects.create(username=user.username, account_no='card-dictionary-editor',
                                              account_type=ClubAccount.AccountType.STAFF)
        role = AdminRole.objects.create(name='卡档字典角色', code='card-dictionary-editor', permissions=list(permissions))
        AdminMembership.objects.create(user=user, account=account).roles.add(role)
        return account

    def review(self, tier, *, decision=PrepaidCardProduct.Review.APPROVED, reason='核对当前卡档配置',
               token=None, store=None):
        return review_store_card_tier(
            self.token if token is None else token, store_slug=(store or self.store).slug,
            tier_id=tier.pk, expected_version=tier.version, decision=decision, reason=reason,
        )

    def enable(self, tier, *, enabled=True, editor=None):
        return set_store_card_tier_enabled(editor or self.editor, tier, expected_version=tier.version, enabled=enabled)


class StoreCardReviewTest(_StoreCardReviewFixtures, TestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def test_review_and_enable_are_bound_to_the_current_version(self):
        with store_context(self.store):
            draft = save_store_card_draft(self.editor, configuration=TERMS)
            self.assertEqual((draft.review, draft.enabled, draft.version), ('PENDING', False, 1))
            with self.assertRaisesRegex(ValueError, '审核'):
                self.enable(draft)

            approved = self.review(draft)
            self.assertFalse(approved.enabled)
            enabled = self.enable(approved)
            opening = enabled.opening_terms(module_enabled=True)
            with self.assertRaisesRegex(ValueError, '未开放'):
                enabled.opening_terms(module_enabled=False)
            self.assertEqual((opening.tier_version, opening.price_rate, opening.eligible_service_ids),
                             (1, 97, frozenset({32})))
            self.assertEqual(self.review(draft).pk, draft.pk)
            with self.assertRaisesRegex(ValueError, '已审核'):
                self.review(draft, reason='不同的复核依据')
            disabled = self.enable(enabled, enabled=False)
            self.assertFalse(disabled.enabled)
            with self.assertRaisesRegex(ValueError, '未开放'):
                enabled.opening_terms(module_enabled=True)
            enabled = self.enable(disabled)

            revised = save_store_card_draft(self.editor, product=enabled, expected_version=1,
                                            configuration=TERMS | {'price_rate': 95, 'eligible_service_ids': [33]})
            self.assertEqual((revised.pk, revised.version, revised.review, revised.enabled),
                             (draft.pk, 2, 'PENDING', False))
            with self.assertRaisesRegex(ValueError, '未开放'):
                enabled.opening_terms(module_enabled=True)
            with self.assertRaisesRegex(ValueError, '版本'):
                self.review(draft)

            rejected = self.review(revised, decision=PrepaidCardProduct.Review.REJECTED, reason='配置需要修改')
            self.assertEqual((rejected.review, rejected.enabled), ('REJECTED', False))
            with self.assertRaisesRegex(ValueError, '审核'):
                self.enable(rejected)

            reviews = AdminAuditLog.objects.filter(resource='store-card-tier', object_id=str(draft.pk),
                                                    request_body__action='review').order_by('pk')
            self.assertEqual(reviews.count(), 2)
            first = reviews.first().request_body
            self.assertEqual((first['store_slug'], first['platform_account_id'], first['reason']),
                             (self.store.slug, str(self.actor.pk), '核对当前卡档配置'))
            self.assertEqual(first['after'], TERMS | {'version': 1, 'review': 'APPROVED', 'enabled': False})
            revision = AdminAuditLog.objects.get(resource='store-card-tier', object_id=str(draft.pk),
                                                  request_body__action='draft', request_body__after__version=2)
            self.assertEqual(revision.request_body['before'], first['after'] | {'enabled': True})
            self.assertEqual(revision.operator_account_id, self.editor.pk)

    def test_review_requires_a_current_global_platform_grant(self):
        with store_context(self.store):
            draft = save_store_card_draft(self.editor, configuration=TERMS)
            unauthorized = self.platform('card-finance', PlatformRoleGrant.Role.FINANCE)[1]
            scoped = self.platform('card-scoped', PlatformRoleGrant.Role.SUPER_ADMIN, self.store.slug)[1]
            for token in (unauthorized, scoped):
                with self.subTest(token=token['platform_account_id']), self.assertRaises(AccountChangeError):
                    self.review(draft, token=token)
            PlatformRoleGrant.objects.filter(account=self.actor).update(is_active=False)
            with self.assertRaises(AccountChangeError):
                self.review(draft)
            draft.refresh_from_db()
            self.assertEqual((draft.review, draft.enabled), ('PENDING', False))
            self.assertFalse(AdminAuditLog.objects.filter(resource='store-card-tier',
                                                          request_body__action='review').exists())

    def test_audit_failure_rolls_back_the_review_and_allows_retry(self):
        with store_context(self.store):
            draft = save_store_card_draft(self.editor, configuration=TERMS)
            with patch.object(AdminAuditLog.objects, 'create', side_effect=IntegrityError('audit failure')):
                with self.assertRaises(IntegrityError):
                    self.review(draft)
            draft.refresh_from_db()
            self.assertEqual((draft.review, draft.enabled), ('PENDING', False))
            self.assertEqual(self.review(draft).review, 'APPROVED')
            self.assertEqual(AdminAuditLog.objects.filter(resource='store-card-tier',
                                                          request_body__action='review').count(), 1)

    def test_dictionary_role_is_rechecked_after_waiting_for_write_locks(self):
        with store_context(self.store):
            approved = self.review(save_store_card_draft(self.editor, configuration=TERMS))
            before_tiers = list(PrepaidCardProduct.objects.order_by('pk').values())
            before_audits = list(AdminAuditLog.objects.order_by('pk').values())
            cases = (
                ('_lock_review_setting', lambda: save_store_card_draft(self.editor, configuration=TERMS)),
                ('_locked_tier', lambda: save_store_card_draft(
                    self.editor, product=approved, expected_version=1, configuration=TERMS | {'price_rate': 95},
                )),
                ('_locked_tier', lambda: self.enable(approved)),
            )
            for lock_name, write in cases:
                lock = getattr(store_card_models, lock_name)

                def revoke_at_lock_boundary(*args, **kwargs):
                    result = lock(*args, **kwargs)
                    self.editor.admin_membership.roles.clear()
                    return result

                with self.subTest(lock=lock_name), transaction.atomic(), patch.object(
                    store_card_models, lock_name, side_effect=revoke_at_lock_boundary,
                ) as lock_call:
                    with self.assertRaisesRegex(PermissionDenied, '本店字典编辑权限'):
                        write()
                    lock_call.assert_called_once()
                    self.assertEqual(list(PrepaidCardProduct.objects.order_by('pk').values()), before_tiers)
                    self.assertEqual(list(AdminAuditLog.objects.order_by('pk').values()), before_audits)
            self.assertTrue(self.enable(approved).enabled)

    def test_forced_review_ignores_saved_off_setting_and_rejects_old_toggle_calls(self):
        with store_context(self.store):
            stored = SystemConfig.objects.create(key=REVIEW_REQUIRED_KEY, value='1')
            before = list(AdminAuditLog.objects.order_by('pk').values())
            for value, required in (('1', False), ('0', True)):
                stored.value = value
                stored.save(update_fields=['value'])
                with self.subTest(required=required):
                    with self.assertRaisesRegex(ValueError, '审核开关暂未开放'):
                        set_store_card_review_required(self.token, store_slug=self.store.slug, required=required)
                    stored.refresh_from_db()
                    self.assertEqual(stored.value, value)
                    self.assertEqual(list(AdminAuditLog.objects.order_by('pk').values()), before)

            pending = save_store_card_draft(self.editor, configuration=TERMS)
            self.assertEqual((pending.review, pending.enabled), ('PENDING', False))
            with self.assertRaisesRegex(ValueError, '审核'):
                self.enable(pending)
            audit = AdminAuditLog.objects.get(resource='store-card-tier', object_id=str(pending.pk))
            self.assertIs(audit.request_body['review_required'], True)
            approved = self.review(pending)
            self.assertEqual(self.enable(approved).opening_terms(module_enabled=True).tier_id, pending.pk)

    def test_previous_exempt_version_cannot_be_opened_enabled_or_approved_in_place(self):
        with store_context(self.store):
            SystemConfig.objects.create(key=REVIEW_REQUIRED_KEY, value='0')
            previous = PrepaidCardProduct.objects.create(review=PrepaidCardProduct.Review.EXEMPT, enabled=True, **TERMS)
            before = list(AdminAuditLog.objects.order_by('pk').values())
            with self.assertRaisesRegex(ValueError, '未开放'):
                previous.opening_terms(module_enabled=True)
            with self.assertRaisesRegex(ValueError, '审核'):
                self.enable(previous)
            with self.assertRaisesRegex(ValueError, '不在审核范围'):
                self.review(previous)
            with self.assertRaisesRegex(ValueError, '审核开关暂未开放'):
                set_store_card_review_required(self.token, store_slug=self.store.slug, required=True)
            previous.refresh_from_db()
            self.assertEqual((previous.version, previous.review, previous.enabled), (1, 'EXEMPT', True))
            self.assertEqual(list(AdminAuditLog.objects.order_by('pk').values()), before)

            revised = save_store_card_draft(
                self.editor, product=previous, expected_version=1, configuration=TERMS | {'price_rate': 95},
            )
            self.assertEqual((revised.version, revised.review, revised.enabled), (2, 'PENDING', False))
            revision = AdminAuditLog.objects.get(resource='store-card-tier', object_id=str(previous.pk)).request_body
            self.assertEqual((revision['before']['version'], revision['before']['review']), (1, 'EXEMPT'))
            with self.assertRaisesRegex(ValueError, '版本'):
                self.review(previous)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_platform_writes_deny_a_disabled_store_and_allow_a_configuring_store(self):
        self.store.status = Store.Status.CONFIGURING
        self.store.save(update_fields=['status'])
        other = Store.objects.create(slug='xinan', name='兴安', database_alias='store_b',
                                     status=Store.Status.ACTIVE, initialized_at=timezone.now())
        with store_context(self.store):
            preparing = save_store_card_draft(self.editor, configuration=TERMS)
            preparing_audits = list(AdminAuditLog.objects.order_by('pk').values())
        with store_context(other):
            stopped = PrepaidCardProduct.objects.create(id=preparing.pk, **TERMS)
            before = list(PrepaidCardProduct.objects.order_by('pk').values())
            before_setting = list(SystemConfig.objects.filter(key=REVIEW_REQUIRED_KEY).values())
            before_audits = list(AdminAuditLog.objects.order_by('pk').values())
            Store.objects.filter(pk=other.pk).update(status=Store.Status.DISABLED)
            with self.assertRaisesRegex(ValueError, '门店已停用'):
                self.review(stopped, store=other)
            with self.assertRaisesRegex(ValueError, '门店已停用'):
                set_store_card_review_required(self.token, store_slug=other.slug, required=False)
            self.assertEqual(list(PrepaidCardProduct.objects.order_by('pk').values()), before)
            self.assertEqual(list(SystemConfig.objects.filter(key=REVIEW_REQUIRED_KEY).values()), before_setting)
            self.assertEqual(list(AdminAuditLog.objects.order_by('pk').values()), before_audits)

        with store_context(self.store):
            preparing.refresh_from_db()
            self.assertEqual((preparing.review, preparing.enabled), ('PENDING', False))
            self.assertEqual(SystemConfig.objects.get(key=REVIEW_REQUIRED_KEY).value, '1')
            self.assertEqual(list(AdminAuditLog.objects.order_by('pk').values()), preparing_audits)
            self.assertEqual(self.review(preparing).review, 'APPROVED')
            with self.assertRaisesRegex(ValueError, '审核开关暂未开放'):
                set_store_card_review_required(self.token, store_slug=self.store.slug, required=False)
            self.assertEqual(SystemConfig.objects.get(key=REVIEW_REQUIRED_KEY).value, '1')
            self.assertTrue(AdminAuditLog.objects.filter(request_body__action='review').exists())

    @skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires two isolated store databases')
    def test_same_tier_number_and_review_policy_stay_in_the_target_store(self):
        other = Store.objects.create(slug='xinan', name='兴安', database_alias='store_b',
                                     status=Store.Status.ACTIVE, initialized_at=timezone.now())
        with store_context(self.store):
            SystemConfig.objects.create(key=REVIEW_REQUIRED_KEY, value='0')
            first = PrepaidCardProduct.objects.create(id=74001, **TERMS)
        with store_context(other):
            second = PrepaidCardProduct.objects.create(id=74001, **(TERMS | {'price_rate': 95}))
            editor = self.editor_for_store()
            approved = self.review(first)
            second.refresh_from_db()
            self.assertEqual((second.review, second.enabled, second.price_rate), ('PENDING', False, 95))
            self.assertEqual(save_store_card_draft(editor, configuration=TERMS).review, 'PENDING')
            self.assertFalse(AdminAuditLog.objects.filter(request_body__action='review').exists())
            with self.assertRaises(PermissionDenied):
                self.enable(second)
            with self.assertRaisesRegex(ValueError, '不属于当前门店'):
                approved.opening_terms(module_enabled=True)
        with store_context(self.store):
            with self.assertRaisesRegex(ValueError, '不属于当前门店'):
                self.enable(second)
            opening = self.enable(approved).opening_terms(module_enabled=True)
            self.assertEqual((opening.store_slug, opening.tier_id, opening.price_rate), (self.store.slug, 74001, 97))
            self.assertEqual(save_store_card_draft(self.editor, configuration=TERMS).review, 'PENDING')


@skipUnless(connections['default'].vendor == 'mysql', 'requires isolated MySQL row locks')
class StoreCardReviewMySQLTest(_StoreCardReviewFixtures, TransactionTestCase):
    databases = {'default', 'store_a'} if settings.ISOLATED_CONTROL_PLANE else {'default'}

    def wait_on_locked_row(self, pool, row, write):
        worker_session = Future()
        db = connections[self.store.database_alias]

        def invoke():
            try:
                with store_context(self.store):
                    with connections[self.store.database_alias].cursor() as cursor:
                        cursor.execute('SET SESSION innodb_lock_wait_timeout = 12')
                        cursor.execute('SELECT CONNECTION_ID()')
                        worker_session.set_result(cursor.fetchone()[0])
                    return write()
            except Exception as exc:
                if not worker_session.done():
                    worker_session.set_exception(exc)
                raise
            finally:
                connections.close_all()

        with db.cursor() as cursor:
            cursor.execute('SELECT CONNECTION_ID()')
            lock_owner = cursor.fetchone()[0]
            pending = pool.submit(invoke)
            waiter = worker_session.result(timeout=5)
            self.assertNotEqual(waiter, lock_owner)
            deadline = monotonic() + 6
            while monotonic() < deadline and not pending.done():
                cursor.execute("""
                    SELECT 1
                    FROM performance_schema.data_lock_waits AS waits
                    JOIN performance_schema.data_locks AS requested
                        ON requested.ENGINE = waits.ENGINE
                        AND requested.ENGINE_LOCK_ID = waits.REQUESTING_ENGINE_LOCK_ID
                    JOIN performance_schema.threads AS waiter
                        ON waiter.THREAD_ID = waits.REQUESTING_THREAD_ID
                    JOIN performance_schema.threads AS holder
                        ON holder.THREAD_ID = waits.BLOCKING_THREAD_ID
                    WHERE waiter.PROCESSLIST_ID = %s AND holder.PROCESSLIST_ID = %s
                        AND requested.OBJECT_SCHEMA = DATABASE() AND requested.OBJECT_NAME = %s
                        AND requested.LOCK_TYPE = 'RECORD'
                    LIMIT 1
                """, (waiter, lock_owner, row._meta.db_table))
                if cursor.fetchone():
                    return pending
                sleep(0.025)
        self.fail(f'MySQL connection {waiter} did not wait on {row._meta.db_table} row {row.pk} '
                  f'held by connection {lock_owner}')

    def audit_rows(self):
        return list(AdminAuditLog.objects.filter(resource__in=('store-card-tier', 'store-card-review-setting'))
                    .order_by('pk').values('pk', 'object_id', 'request_body'))

    def test_waiting_enable_rechecks_revoked_editor(self):
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            tier = self.review(save_store_card_draft(self.editor, configuration=TERMS))
            before = self.audit_rows()
            with transaction.atomic():
                locked = PrepaidCardProduct.objects.select_for_update().get(pk=tier.pk)
                pending = self.wait_on_locked_row(pool, locked, lambda: self.enable(tier))
                self.editor.admin_membership.roles.clear()
            with self.assertRaisesRegex(PermissionDenied, '本店字典编辑权限'):
                pending.result(timeout=15)
            tier.refresh_from_db()
            self.assertEqual((tier.version, tier.review, tier.enabled), (1, 'APPROVED', False))
            self.assertFalse(self.editor.admin_membership.roles.exists())
            self.assertEqual(self.audit_rows(), before)

    def test_waiting_review_rejects_replaced_version(self):
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            original = save_store_card_draft(self.editor, configuration=TERMS)
            with transaction.atomic():
                setting = SystemConfig.objects.select_for_update().get(key=REVIEW_REQUIRED_KEY)
                pending = self.wait_on_locked_row(pool, setting, lambda: self.review(original))
                latest = save_store_card_draft(
                    self.editor, product=original, expected_version=1, configuration=TERMS | {'price_rate': 95},
                )
                after_edit = self.audit_rows()
            with self.assertRaisesRegex(ValueError, '卡档版本已变化'):
                pending.result(timeout=15)
            latest.refresh_from_db()
            self.assertEqual((latest.pk, latest.version, latest.price_rate, latest.review, latest.enabled),
                             (original.pk, 2, 95, 'PENDING', False))
            self.assertEqual(after_edit[-1]['request_body']['action'], 'draft')
            self.assertEqual(self.audit_rows(), after_edit)
            self.assertEqual(self.review(latest).review, 'APPROVED')

    def test_waiting_exempt_enable_rejects_required_review(self):
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            SystemConfig.objects.create(key=REVIEW_REQUIRED_KEY, value='0')
            tier = PrepaidCardProduct.objects.create(review=PrepaidCardProduct.Review.EXEMPT, **TERMS)
            before = self.audit_rows()
            with transaction.atomic():
                setting = SystemConfig.objects.select_for_update().get(key=REVIEW_REQUIRED_KEY)
                pending = self.wait_on_locked_row(pool, setting, lambda: self.enable(tier))
                setting.value = '1'
                setting.save(update_fields=['value'])
            with self.assertRaisesRegex(ValueError, '审核'):
                pending.result(timeout=15)
            tier.refresh_from_db()
            self.assertEqual((tier.version, tier.review, tier.enabled), (1, 'EXEMPT', False))
            self.assertEqual(SystemConfig.objects.get(key=REVIEW_REQUIRED_KEY).value, '1')
            self.assertEqual(self.audit_rows(), before)
