"""Simplified closure notice: zero-day default, optional 0-30 day window, no manual expiry confirmation."""
from datetime import datetime, timedelta, timezone as datetime_timezone
from unittest.mock import patch

from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens

from .closure import (
    ClosureError, SIMPLE_POLICY_VERSION, assert_new_activity_allowed, new_activity_allowed,
)
from .closure_clock import CLOCK_SOURCE, ControlClockEvidence, ControlClockUnavailable
from .context import resolve_store, store_context
from .models import (
    PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store,
    StoreClosureNotice, StoreClosureWithdrawal,
)
from .platform_auth import issue_tokens
from .tests_hosts import xinan_store


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan',
        'testserver': 'shenglang',
    },
)
class StoreClosureNoticeTests(TestCase):
    databases = {'default', 'store_b'}

    def setUp(self):
        self.first = resolve_store()
        self.first.status = Store.Status.ACTIVE
        self.first.save(update_fields=['status', 'updated_at'])
        self.second = xinan_store()
        self.super = self.platform_actor('closure-super', 'SUPER_ADMIN', '*', '13800008001')
        self.finance = self.platform_actor('closure-finance', 'FINANCE', '*', '13800008002')
        self.second_finance = self.platform_actor('closure-second-finance', 'FINANCE', self.second.slug, '13800008003')
        self.viewer = self.platform_actor('closure-viewer', 'ORDER_VIEWER', '*', '13800008004')
        self.super_client = self.platform_client(self.super)
        self.finance_client = self.platform_client(self.finance)
        self.second_finance_client = self.platform_client(self.second_finance)
        self.viewer_client = self.platform_client(self.viewer)
        self.public_tokens = {}
        for store in (self.first, self.second):
            with store_context(store):
                account = ClubAccount.objects.create_account(
                    id=807001, username='closure-same-boss', account_type='BOSS',
                    account_no='PILOT807001', nickname=store.name + '老板',
                )
                self.public_tokens[store.slug] = issue_account_tokens(account)[0]
        self.now = datetime(2026, 11, 1, 4, 0, tzinfo=datetime_timezone.utc)
        self.clock_error = None

        def explicit_clock():
            if self.clock_error is not None:
                raise self.clock_error
            return ControlClockEvidence(self.now, CLOCK_SOURCE, 'mysql-test:default')

        patcher = patch('stores.closure.read_control_clock', side_effect=explicit_clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def platform_actor(self, username, role, scope, phone):
        actor = PlatformAccount.objects.create(
            username=username, nickname=username + '-内部姓名', phone=phone, is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=actor, role=role, scope_slug=scope)
        return actor

    def platform_client(self, actor, host='admin.esports.club'):
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def url(self, store, suffix=''):
        return f'/api/admin/platform/store-management/{store.pk}/closure{suffix}'

    def start(self, store, *, client=None, request_id='closure-init-1', reason='经营方申请停业',
              category='OPERATOR_REQUEST', notice_days=None):
        body = {'reason_category': category, 'reason': reason, 'client_request_id': request_id}
        if notice_days is not None:
            body['notice_days'] = notice_days
        return (client or self.super_client).post(self.url(store), body, format='json')

    def admin_read(self, store, *, client=None):
        return (client or self.finance_client).get(self.url(store))

    def public(self, store):
        host = 'sl.esports.club' if store == self.first else 'xa.esports.club'
        return APIClient(
            HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + self.public_tokens[store.slug],
        ).get('/api/stores/closure/')

    def test_permissions_host_scope_and_removed_expiry_route(self):
        self.assertEqual(APIClient(HTTP_HOST='admin.esports.club').get(self.url(self.first)).status_code, 401)
        self.assertEqual(self.viewer_client.get(self.url(self.first)).status_code, 403)
        self.assertEqual(self.start(self.first, client=self.viewer_client).status_code, 403)
        self.assertEqual(self.start(self.first, client=self.finance_client).status_code, 403)
        self.assertEqual(self.finance_client.get(self.url(self.first)).status_code, 200)
        created = self.start(self.first)
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(self.second_finance_client.get(self.url(self.first)).status_code, 403)
        self.assertEqual(self.super_client.post(self.url(self.first, '/confirm-expiry'), {
            'reason': '旧到期确认已下线', 'client_request_id': 'legacy-expiry-404',
        }, format='json').status_code, 404)
        boss = APIClient(
            HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + self.public_tokens[self.first.slug],
        )
        self.assertEqual(boss.get(self.url(self.first)).status_code, 401)
        wrong_host = self.platform_client(self.super, host='sl.esports.club')
        self.assertEqual(wrong_host.get(self.url(self.first)).status_code, 403)

    def test_default_zero_day_notice_immediately_stops_new_business(self):
        self.assertTrue(new_activity_allowed(self.first))
        created = self.start(self.first)
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(created.data['data']['notice_days'], 0)
        self.assertIn('已停业', created.data['msg'])
        notice = StoreClosureNotice.objects.get(store=self.first)
        self.assertEqual(notice.notice_policy_version, SIMPLE_POLICY_VERSION)
        self.assertEqual(notice.notice_days, 0)
        self.assertEqual(notice.earliest_settlement_at, notice.started_at)
        state = self.admin_read(self.first).data['data']
        self.assertEqual(state['status'], 'SETTLEMENT_PENDING')
        self.assertFalse(state['new_activity_allowed'])
        self.assertFalse(new_activity_allowed(self.first))
        with self.assertRaises(ClosureError) as blocked:
            assert_new_activity_allowed(self.first)
        self.assertEqual(blocked.exception.code, 'STORE_CLOSURE_RESTRICTED')
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, Store.Status.ACTIVE)
        public = self.public(self.first).data['data']
        self.assertEqual(public['status'], 'SETTLEMENT_PENDING')
        self.assertIn('正在办理余额退还', public['announcement'])
        self.assertEqual(set(public), {
            'status', 'announcement_visible', 'clock_status', 'announcement',
            'started_at', 'earliest_settlement_at', 'notice_days',
        })

    def test_optional_notice_days_validation_and_auto_expiry_without_manual_confirm(self):
        for bad in (-1, 31, '5', True):
            response = self.start(self.first, notice_days=bad)
            self.assertEqual(response.status_code, 400, (bad, response.content))
        self.assertFalse(StoreClosureNotice.objects.exists())
        self.assertEqual(self.start(self.first, notice_days=5).status_code, 201)
        notice = StoreClosureNotice.objects.get()
        self.assertEqual(self.admin_read(self.first).data['data']['status'], 'NOTICE_ACTIVE')
        self.assertEqual(self.public(self.first).data['data']['status'], 'NOTICE_ACTIVE')
        self.now = notice.earliest_settlement_at - timedelta(seconds=1)
        self.assertEqual(self.admin_read(self.first).data['data']['status'], 'NOTICE_ACTIVE')
        self.now = notice.earliest_settlement_at
        self.assertEqual(self.admin_read(self.first).data['data']['status'], 'SETTLEMENT_PENDING')

    def test_two_stores_keep_separate_notices_and_public_projection_is_redacted(self):
        first = self.start(self.first, reason='声浪内部秘密原因与联系人', request_id='shared-closure-request')
        second = self.start(self.second, reason='兴安内部原因', request_id='shared-closure-request')
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertNotEqual(first.data['data']['closure_id'], second.data['data']['closure_id'])
        public = self.public(self.first).data['data']
        for secret in ('声浪内部秘密原因', 'closure-super', 'shared-closure-request', 'mysql-test:default'):
            self.assertNotIn(secret, str(public))
        for path, headers in (
            ('/api/stores/closure/?store=xinan', {}),
            ('/api/stores/closure/', {'HTTP_X_STORE_SLUG': 'xinan'}),
        ):
            self.assertEqual(APIClient(HTTP_HOST='sl.esports.club').get(path, **headers).status_code, 400)

    def test_repeated_start_replay_and_conflict_never_reset_deadline(self):
        first = self.start(self.first, notice_days=10)
        original_start = first.data['data']['started_at']
        original_deadline = first.data['data']['earliest_settlement_at']
        self.now += timedelta(days=2)
        replay = self.start(self.first, notice_days=10)
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.data['data']['replayed'])
        conflict = self.start(self.first, reason='同号不同原因', notice_days=10)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')
        conflict_days = self.start(self.first, notice_days=20)
        self.assertEqual(conflict_days.status_code, 409)
        existing = self.start(self.first, request_id='closure-init-2', notice_days=10)
        self.assertEqual(existing.status_code, 200)
        self.assertTrue(existing.data['data']['already_started'])
        self.assertEqual(existing.data['data']['earliest_settlement_at'], original_deadline)
        self.assertEqual(StoreClosureNotice.objects.count(), 1)
        self.assertEqual(PlatformAuditEvent.objects.filter(action='closure.notice_started').count(), 1)
        self.assertEqual(StoreClosureNotice.objects.get().started_at.isoformat(), original_start)

    def test_clock_failure_and_rollback(self):
        self.clock_error = ControlClockUnavailable('test clock offline')
        failed = self.start(self.first)
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(failed.data['errorCode'], 'CLOSURE_CLOCK_UNAVAILABLE')
        self.assertFalse(StoreClosureNotice.objects.exists())
        self.clock_error = None
        self.assertEqual(self.start(self.first, notice_days=5).status_code, 201)
        self.clock_error = ControlClockUnavailable('test clock offline')
        self.assertEqual(self.admin_read(self.first).status_code, 503)
        unknown = self.public(self.first)
        self.assertEqual((unknown.data['data']['status'], unknown.data['data']['clock_status']), ('UNKNOWN', 'UNAVAILABLE'))

    def test_notice_immutable_and_audit_failure_rolls_back_start(self):
        self.assertEqual(self.start(self.first).status_code, 201)
        notice = StoreClosureNotice.objects.get()
        notice.reason = '篡改'
        with self.assertRaises(DjangoValidationError):
            notice.save()
        with self.assertRaises(DjangoValidationError):
            StoreClosureNotice.objects.filter(pk=notice.pk).update(reason='篡改')
        with self.assertRaises(DjangoValidationError):
            notice.delete()
        self.assertEqual(self.super_client.delete(self.url(self.first)).status_code, 405)
        self.assertTrue(StoreClosureNotice.objects.filter(pk=notice.pk).exists())

    def test_public_not_started_and_withdrawn_hide_announcement_and_reads_remain(self):
        self.assertEqual(self.public(self.first).data['data'], {'status': 'NOT_STARTED', 'announcement_visible': False})
        self.assertEqual(self.start(self.first).status_code, 201)
        withdrawal = self.super_client.post(self.url(self.first, '/withdraw'), {
            'reason': '暂缓停业', 'client_request_id': 'withdraw-public-1',
        }, format='json')
        self.assertEqual(withdrawal.status_code, 201, withdrawal.content)
        self.assertTrue(StoreClosureWithdrawal.objects.exists())
        self.assertEqual(self.public(self.first).data['data'], {'status': 'NOT_STARTED', 'announcement_visible': False})
        self.assertTrue(new_activity_allowed(self.first))
        response = APIClient(
            HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + self.public_tokens[self.first.slug],
        ).get('/api/users/me/')
        self.assertEqual(response.status_code, 200, response.content)
