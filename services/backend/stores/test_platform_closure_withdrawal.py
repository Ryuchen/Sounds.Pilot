"""SA02 append-only closure notice withdrawal: notice-period bound, immutable and idempotent."""
from datetime import datetime, timedelta, timezone as datetime_timezone
from unittest.mock import patch

from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens

from .closure import (
    ClosureError, assert_new_activity_allowed, closure_guard, new_activity_allowed,
)
from .closure_clock import CLOCK_SOURCE, ControlClockEvidence
from .context import resolve_store, store_context
from .models import (
    PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store,
    StoreClosureEvent, StoreClosureNotice, StoreClosureWithdrawal,
)
from .platform_auth import issue_tokens
from .serializers import StoreUpdateSerializer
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
class StoreClosureWithdrawalTests(TestCase):
    databases = {'default', 'store_b'}

    def setUp(self):
        self.first = resolve_store()
        self.first.status = Store.Status.ACTIVE
        self.first.initialized_at = timezone.now()
        self.first.save(update_fields=['status', 'initialized_at', 'updated_at'])
        self.second = xinan_store()
        self.super = self.platform_actor('withdraw-super', 'SUPER_ADMIN', '*', '13800009001')
        self.finance = self.platform_actor('withdraw-finance', 'FINANCE', '*', '13800009002')
        self.viewer = self.platform_actor('withdraw-viewer', 'ORDER_VIEWER', '*', '13800009003')
        self.super_client = self.platform_client(self.super)
        self.finance_client = self.platform_client(self.finance)
        self.viewer_client = self.platform_client(self.viewer)
        self.public_tokens = {}
        for store in (self.first, self.second):
            with store_context(store):
                account = ClubAccount.objects.create_account(
                    id=907001, username='withdraw-boss', account_type='BOSS',
                    account_no='PILOT907001', nickname=store.name + '老板',
                )
                self.public_tokens[store.slug] = issue_account_tokens(account)[0]
        self.now = datetime(2026, 11, 1, 4, 0, tzinfo=datetime_timezone.utc)

        def explicit_clock():
            return ControlClockEvidence(self.now, CLOCK_SOURCE, 'sqlite-test:default')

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

    def start(self, store, *, client=None, request_id='withdraw-init-1', reason='内部原因：经营方申请停止营业',
              category='OPERATOR_REQUEST'):
        return (client or self.super_client).post(self.url(store), {
            'reason_category': category, 'reason': reason, 'client_request_id': request_id,
        }, format='json')

    def confirm(self, store, *, client=None, request_id='withdraw-expiry-1', reason='控制库时钟确认公示已满 30 天'):
        return (client or self.super_client).post(self.url(store, '/confirm-expiry'), {
            'reason': reason, 'client_request_id': request_id,
        }, format='json')

    def withdraw(self, store, *, client=None, request_id='withdraw-1', reason='经营方撤回闭店申请'):
        return (client or self.super_client).post(self.url(store, '/withdraw'), {
            'reason': reason, 'client_request_id': request_id,
        }, format='json')

    def admin_read(self, store, *, client=None):
        return (client or self.finance_client).get(self.url(store))

    def public(self, store):
        host = 'sl.esports.club' if store == self.first else 'xa.esports.club'
        return APIClient(
            HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + self.public_tokens[store.slug],
        ).get('/api/stores/closure/')

    def started(self, store=None):
        response = self.start(store or self.first)
        self.assertEqual(response.status_code, 201, response.content)
        return StoreClosureNotice.objects.get(store=store or self.first)

    # --- C2: guard and public projection -------------------------------------

    def test_store_without_notice_stays_unrestricted_and_unannounced(self):
        self.assertTrue(new_activity_allowed(self.first))
        assert_new_activity_allowed(self.first)
        self.assertEqual(closure_guard(self.first)['closure_recorded'], False)
        self.assertEqual(self.public(self.first).data['data'], {
            'status': 'NOT_STARTED', 'announcement_visible': False,
        })
        self.assertEqual(self.admin_read(self.first).data['data']['status'], 'NOT_STARTED')
        self.assertIsNone(self.admin_read(self.first).data['data']['withdrawal'])

    def test_active_store_with_notice_still_blocks_new_activity(self):
        notice = self.started()
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, Store.Status.ACTIVE)
        self.assertFalse(new_activity_allowed(self.first))
        self.assertEqual(closure_guard(self.first)['closure_recorded'], True)
        with self.assertRaises(ClosureError) as blocked:
            assert_new_activity_allowed(self.first)
        self.assertEqual(blocked.exception.code, 'STORE_CLOSURE_RESTRICTED')
        self.assertEqual(self.public(self.first).data['data']['status'], 'NOTICE_ACTIVE')
        self.assertEqual(notice.notice_days, 30)

    def test_withdrawal_inside_notice_period_restores_new_activity_and_hides_announcement(self):
        notice = self.started()
        self.now = notice.started_at + timedelta(days=3)
        response = self.withdraw(self.first)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.data['data']['outcome'], 'CREATED')
        self.assertFalse(response.data['data']['replayed'])
        self.assertFalse(response.data['data']['already_withdrawn'])
        self.assertEqual(response.data['data']['status'], 'WITHDRAWN')
        self.assertEqual(response.data['data']['store_status'], Store.Status.ACTIVE)
        self.assertEqual(response.data['data']['notice_id'], str(notice.pk))

        self.assertTrue(new_activity_allowed(self.first))
        assert_new_activity_allowed(self.first)
        self.assertEqual(closure_guard(self.first)['closure_recorded'], False)
        self.assertEqual(self.public(self.first).data['data'], {
            'status': 'NOT_STARTED', 'announcement_visible': False,
        })

        summary = self.admin_read(self.first).data['data']
        self.assertEqual(summary['status'], 'WITHDRAWN')
        self.assertTrue(summary['new_activity_allowed'])
        self.assertEqual(summary['store_status'], Store.Status.ACTIVE)
        self.assertIsNone(summary['expiry_event'])
        self.assertEqual(summary['withdrawal']['reason'], '经营方撤回闭店申请')
        self.assertEqual(summary['withdrawal']['notice_id'], str(notice.pk))
        self.assertEqual(summary['withdrawal']['actor']['username'], self.super.username)
        # 原始公示事实保持不变，撤回只追加后续事实。
        self.assertEqual(summary['notice']['reason'], notice.reason)
        self.assertEqual(summary['notice']['started_at'], notice.started_at.isoformat())
        self.assertEqual(summary['notice']['earliest_settlement_at'], notice.earliest_settlement_at.isoformat())
        self.assertEqual(StoreClosureNotice.objects.count(), 1)
        notice.refresh_from_db()
        self.assertEqual(notice.client_request_id, 'withdraw-init-1')
        self.assertEqual(PlatformAuditEvent.objects.filter(action='closure.notice_withdrawn').count(), 1)

    def test_withdrawn_notice_cannot_be_revived_by_a_new_start(self):
        self.started()
        self.withdraw(self.first)
        revived = self.start(self.first, request_id='withdraw-init-2', reason='重新发起闭店')
        self.assertEqual(revived.status_code, 409, revived.content)
        self.assertEqual(revived.data['errorCode'], 'CLOSURE_ALREADY_WITHDRAWN')
        replay = self.start(self.first)
        self.assertEqual(replay.status_code, 409, replay.content)
        self.assertEqual(replay.data['errorCode'], 'CLOSURE_ALREADY_WITHDRAWN')
        self.assertEqual(StoreClosureNotice.objects.count(), 1)
        self.assertEqual(StoreClosureWithdrawal.objects.count(), 1)
        self.assertEqual(self.public(self.first).data['data']['status'], 'NOT_STARTED')

    def test_withdrawal_is_refused_after_the_notice_period_or_a_confirmed_expiry(self):
        notice = self.started()
        self.now = notice.earliest_settlement_at
        expired = self.withdraw(self.first)
        self.assertEqual(expired.status_code, 409, expired.content)
        self.assertEqual(expired.data['errorCode'], 'CLOSURE_NOTICE_EXPIRED')
        self.assertFalse(StoreClosureWithdrawal.objects.exists())
        self.assertFalse(new_activity_allowed(self.first))

        confirmed = self.confirm(self.first)
        self.assertEqual(confirmed.status_code, 201, confirmed.content)
        after_event = self.withdraw(self.first, request_id='withdraw-2')
        self.assertEqual(after_event.status_code, 409, after_event.content)
        self.assertEqual(after_event.data['errorCode'], 'CLOSURE_EXPIRY_CONFIRMED')
        self.assertFalse(StoreClosureWithdrawal.objects.exists())
        self.assertEqual(StoreClosureEvent.objects.count(), 1)
        self.assertFalse(new_activity_allowed(self.first))

    def test_withdrawal_is_refused_for_clock_review_non_active_store_and_missing_notice(self):
        missing = self.withdraw(self.first)
        self.assertEqual(missing.status_code, 409, missing.content)
        self.assertEqual(missing.data['errorCode'], 'CLOSURE_NOT_STARTED')

        notice = self.started()
        self.now = notice.started_at - timedelta(microseconds=1)
        backwards = self.withdraw(self.first)
        self.assertEqual(backwards.status_code, 409, backwards.content)
        self.assertEqual(backwards.data['errorCode'], 'CLOSURE_CLOCK_REVIEW')
        self.now = notice.started_at + timedelta(days=1)

        Store.objects.filter(pk=self.first.pk).update(status=Store.Status.DISABLED)
        disabled = self.withdraw(self.first)
        self.assertEqual(disabled.status_code, 409, disabled.content)
        self.assertEqual(disabled.data['errorCode'], 'STORE_CLOSURE_STATE_INVALID')
        self.assertFalse(StoreClosureWithdrawal.objects.exists())
        Store.objects.filter(pk=self.first.pk).update(status=Store.Status.ACTIVE)

    def test_withdrawal_replay_conflict_and_existing_never_add_a_second_record(self):
        self.started()
        created = self.withdraw(self.first)
        self.assertEqual(created.status_code, 201, created.content)
        replay = self.withdraw(self.first)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay.data['data']['outcome'], 'REPLAY')
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(replay.data['data']['id'], created.data['data']['id'])
        conflict = self.withdraw(self.first, reason='同号但撤回原因不同')
        self.assertEqual(conflict.status_code, 409, conflict.content)
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')
        existing = self.withdraw(self.first, request_id='withdraw-other', reason='另一个撤回请求')
        self.assertEqual(existing.status_code, 200, existing.content)
        self.assertEqual(existing.data['data']['outcome'], 'EXISTING')
        self.assertTrue(existing.data['data']['already_withdrawn'])
        self.assertEqual(existing.data['data']['id'], created.data['data']['id'])
        self.assertEqual(StoreClosureWithdrawal.objects.count(), 1)
        self.assertEqual(PlatformAuditEvent.objects.filter(action='closure.notice_withdrawn').count(), 1)

    def test_withdrawal_record_is_immutable(self):
        self.started()
        self.withdraw(self.first)
        withdrawal = StoreClosureWithdrawal.objects.get()
        withdrawal.reason = '篡改'
        with self.assertRaises(DjangoValidationError):
            withdrawal.save()
        with self.assertRaises(DjangoValidationError):
            withdrawal.delete()
        with self.assertRaises(DjangoValidationError):
            StoreClosureWithdrawal.objects.filter(pk=withdrawal.pk).update(reason='篡改')
        with self.assertRaises(DjangoValidationError):
            StoreClosureWithdrawal.objects.filter(pk=withdrawal.pk).delete()
        self.assertEqual(StoreClosureWithdrawal.objects.get().reason, '经营方撤回闭店申请')

    def test_withdraw_endpoint_permissions_host_and_body_are_enforced(self):
        self.started()
        self.assertEqual(self.viewer_client.get(self.url(self.first, '/withdraw')).status_code, 405)
        self.assertEqual(self.withdraw(self.first, client=self.viewer_client).status_code, 403)
        self.assertEqual(self.withdraw(self.first, client=self.finance_client).status_code, 403)
        wrong_host = self.platform_client(self.super, host='sl.esports.club')
        self.assertEqual(self.withdraw(self.first, client=wrong_host).status_code, 403)
        self.assertEqual(
            self.super_client.post(self.url(self.first, '/withdraw'), {'reason': '缺请求编号'}, format='json').status_code,
            400,
        )
        self.assertEqual(
            self.super_client.post(self.url(self.first, '/withdraw'), {
                'reason': '多余字段', 'client_request_id': 'withdraw-extra', 'notice_id': 'x',
            }, format='json').status_code,
            400,
        )
        self.assertEqual(self.withdraw(self.first, reason='   ').status_code, 400)
        self.assertEqual(self.withdraw(self.first, request_id='bad id!').status_code, 400)
        self.assertFalse(StoreClosureWithdrawal.objects.exists())
        self.assertEqual(self.super_client.post(
            '/api/admin/platform/store-management/999999/closure/withdraw', {
                'reason': '门店不存在', 'client_request_id': 'withdraw-404',
            }, format='json').status_code, 404)

    # --- C3: generic status editing must not bypass the closure flow ---------

    def _status_serializer(self, store, data):
        with patch('stores.dynamic_database.store_connection_ready', return_value=True):
            return StoreUpdateSerializer(store, data=data, partial=True)

    def test_generic_status_edit_cannot_bypass_an_unwithdrawn_notice(self):
        notice = self.started(self.second)
        # 营业中门店不得借通用编辑绕过 30 天公示与未清义务核对直接停用。
        blocked = self._status_serializer(self.second, {'status': 'DISABLED'})
        self.assertFalse(blocked.is_valid())
        self.assertIn('闭店须走公示与结清流程', str(blocked.errors))
        # 已停用门店不得借通用编辑改回营业绕过闭店守卫。
        disabled = Store.objects.get(pk=self.second.pk)
        disabled.status = Store.Status.DISABLED
        revived = self._status_serializer(disabled, {'status': 'ACTIVE'})
        self.assertFalse(revived.is_valid())
        self.assertIn('闭店公示撤回', str(revived.errors))
        # 只改店名、顺带提交原状态不得被拦截。
        self.assertTrue(self._status_serializer(self.second, {'name': '仅改店名', 'status': 'ACTIVE'}).is_valid())
        self.assertTrue(self._status_serializer(self.second, {'name': '仅改店名'}).is_valid())
        self.second.refresh_from_db()
        self.assertEqual(self.second.status, Store.Status.ACTIVE)
        self.assertEqual(StoreClosureNotice.objects.get(pk=notice.pk).reason, notice.reason)

    def test_generic_status_edit_is_unrestricted_without_a_notice_or_after_withdrawal(self):
        self.assertTrue(self._status_serializer(self.second, {'status': 'DISABLED'}).is_valid())
        disabled = Store.objects.get(pk=self.second.pk)
        disabled.status = Store.Status.DISABLED
        self.assertTrue(self._status_serializer(disabled, {'status': 'ACTIVE'}).is_valid())
        self.started(self.second)
        self.now = self.second.closure_notice.started_at + timedelta(days=1)
        self.assertEqual(self.withdraw(self.second).status_code, 201)
        self.assertTrue(self._status_serializer(self.second, {'status': 'DISABLED'}).is_valid())
        self.assertTrue(self._status_serializer(disabled, {'status': 'ACTIVE'}).is_valid())
