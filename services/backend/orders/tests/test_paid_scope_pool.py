from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import skipUnless
from uuid import uuid4

from django.db import connection
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from orders.models import GameCategory, Order
from orders.tests import test_game_commission_payment as fixture
from orders.tests import test_staff_team_dispatch as team_fixture
from orders.tests.factories import make_console_user, make_service
from users.models import EscortLevel, ProviderQualification


@override_settings(PRESTART_SCOPE_SNAPSHOT_ENABLED=True, GAME_COMMISSION_PAYMENT_ENABLED=False,
                   REFUND_DEPOSIT_DEFICIT_ENABLED=True,
                   LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
                   GRAB_TEAM_WINDOW_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True)
class PaidScopePoolTest(APITransactionTestCase):
    def setUp(self):
        from console.grab_config import save_grab_window
        from console.capacity_config import save_capacity
        fixture.GameCommissionPaymentTest.setUp(self)
        save_capacity(10, 0, lambda *args: None)
        for provider, account in zip(self.providers, self.accounts):
            profile = provider.escort_profile
            profile.account = account
            profile.wechat_avatar_legacy_exempt = True
            profile.save(update_fields=['account', 'wechat_avatar_legacy_exempt'])
            account.openid = f'paid-scope-openid-{account.pk}'
            account.is_openid_bound = True
            account.save(update_fields=['openid', 'is_openid_bound'])
        save_grab_window(30, 0, lambda *args: None)
        media = TemporaryDirectory(prefix='pilot-paid-scope-')
        self.addCleanup(media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
    link = fixture.GameCommissionPaymentTest.link
    auth = fixture.GameCommissionPaymentTest.auth
    create = fixture.GameCommissionPaymentTest.create

    def pool_order(self, **values):
        values.setdefault('client_request_id', f'paid-scope-{uuid4()}')
        response = self.create(dispatch_mode='AUTO_GRAB', **values)
        self.assertEqual(response.data['code'], 0, response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        Order.objects.filter(pk=order.pk).update(pool_entered_at=timezone.now()-timedelta(minutes=10),
                                                  auto_cancel_at=timezone.now()+timedelta(hours=1))
        return order

    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_original_minimum_controls_pool_action_and_final_grab(self):
        self.service.game_category = None; self.service.save(update_fields=['game_category'])
        level = EscortLevel.objects.create(name='原最低等级', commission_rate=20, sort_order=10)
        low = EscortLevel.objects.create(name='较低等级', commission_rate=20, sort_order=5)
        self.service.required_level = level; self.service.save(update_fields=['required_level'])
        self.providers[0].escort_profile.level = low; self.providers[0].escort_profile.save(update_fields=['level'])
        self.providers[1].escort_profile.level = level; self.providers[1].escort_profile.save(update_fields=['level'])
        from console.grab_config import save_grab_window
        save_grab_window(1, 1, lambda *args: None)
        order = self.pool_order()
        self.service.required_level = None; self.service.save(update_fields=['required_level'])
        self.auth(self.accounts[0])
        pool = self.client.get('/api/orders/orders/', {'status':'pending'}).data['data']
        self.assertNotIn(order.pk, [row['id'] for row in pool])
        denied = self.client.post(f'/api/orders/orders/{order.pk}/grab/', {}, format='json')
        self.assertNotEqual(denied.data['code'], 0, denied.data)
        self.auth(self.accounts[1])
        pool = self.client.get('/api/orders/orders/', {'status':'pending'}).data['data']
        row = next(row for row in pool if row['id'] == order.pk)
        self.assertIn('GRAB', row['allowed_actions'])
        self.providers[1].escort_profile.level = low; self.providers[1].escort_profile.save(update_fields=['level'])
        self.assertNotEqual(self.client.post(f'/api/orders/orders/{order.pk}/grab/', {}, format='json').data['code'], 0)
        self.providers[1].escort_profile.level = level; self.providers[1].escort_profile.save(update_fields=['level'])
        from time import sleep
        from orders.grab_single_flow import resolve
        grabbed = self.client.post(f'/api/orders/orders/{order.pk}/grab/',
                                   {'team_size': 1, 'client_request_id': 'scope-grab-final'}, format='json')
        self.assertEqual(grabbed.data['code'], 0, grabbed.data)
        sleep(1.2)
        self.assertEqual(resolve(order.pk), 'ASSIGNED')
        order.refresh_from_db(); self.assertEqual(order.provider_account_id, self.accounts[1].pk)

    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_changed_game_cannot_authorize_from_mutable_service_id(self):
        self.service.catalog_family = '原游戏服务'
        self.service.platform = 'PC'; self.service.security_level = 'ANY'; self.service.provider_grade = 'OPEN'
        self.service.save(update_fields=['catalog_family','platform','security_level','provider_grade'])
        for provider in self.providers:
            ProviderQualification.objects.create(profile=provider.escort_profile, game_category=self.game,
                provider_kind='RANK', platform='PC', security_level='ANY', grade='OPEN')
        equivalent = make_service(game_category=self.game, catalog_family='原游戏服务', provider_kind='RANK',
                                  platform='PC', security_level='ANY', provider_grade='OPEN')
        self.providers[1].escort_profile.service_items.add(equivalent)
        order = self.pool_order()
        other = GameCategory.objects.create(name='修改后游戏')
        self.service.game_category = other; self.service.catalog_family = '其他游戏服务'
        self.service.save(update_fields=['game_category','catalog_family'])
        self.auth(self.accounts[0])
        pool = self.client.get('/api/orders/orders/', {'status':'pending'}).data['data']
        self.assertNotIn(order.pk, [row['id'] for row in pool])
        self.assertNotEqual(self.client.post(f'/api/orders/orders/{order.pk}/grab/', {}, format='json').data['code'], 0)
        self.auth(self.accounts[1])
        pool = self.client.get('/api/orders/orders/', {'status':'pending', 'game_category':self.game.pk}).data['data']
        self.assertIn(order.pk, [row['id'] for row in pool])
        result = self.client.post(f'/api/orders/orders/{order.pk}/grab/', {}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)

    def test_staff_assignment_respects_original_minimum(self):
        from wallet.models import Transaction
        self.service.game_category = None; self.service.save(update_fields=['game_category'])
        level = EscortLevel.objects.create(name='原最低等级', commission_rate=20, sort_order=10)
        low = EscortLevel.objects.create(name='较低等级', commission_rate=20, sort_order=5)
        self.service.required_level = level; self.service.save(update_fields=['required_level'])
        self.providers[0].escort_profile.level = low; self.providers[0].escort_profile.save(update_fields=['level'])
        self.providers[1].escort_profile.level = level; self.providers[1].escort_profile.save(update_fields=['level'])
        response = self.create(dispatch_route='STAFF')
        self.assertEqual(response.data['code'], 0, response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        self.service.required_level = None; self.service.save(update_fields=['required_level'])
        staff = make_console_user(['order:view','order:dispatch']); admin = self.link(staff)
        staff.admin_membership.account = admin; staff.admin_membership.save(update_fields=['account'])
        self.auth(admin)
        body = {'provider_id':self.accounts[0].pk}
        denied = self.client.post(f'/api/admin/orders/{order.pk}/assign/', body, format='json')
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertEqual((denied.data['code'], denied.data['errorCode']), (409, 'CONFLICT'), denied.data)
        self.assertEqual(denied.data['msg'], '客服安排的新单由抢单池自动分发，不能直接指定陪玩；已安排订单请使用改派或转单流程')
        order.refresh_from_db()
        self.assertEqual((order.status, order.provider_id, order.provider_account_id), ('PENDING', None, None))
        self.assertFalse(order.providers.exists())
        self.wallet.refresh_from_db()
        self.assertEqual(self.wallet.balance, 100000 - order.amount)
        self.assertEqual(list(Transaction.objects.filter(order=order).values_list('tx_type', flat=True)), ['PAY'])

        self.service.required_level = level; self.service.save(update_fields=['required_level'])
        self.auth(self.boss_account)
        pool_order = self.pool_order()
        self.service.required_level = None; self.service.save(update_fields=['required_level'])
        self.auth(self.accounts[0])
        pool = self.client.get('/api/orders/orders/', {'status':'pending'}).data['data']
        self.assertNotIn(pool_order.pk, [row['id'] for row in pool])
        self.auth(self.accounts[1])
        pool = self.client.get('/api/orders/orders/', {'status':'pending'}).data['data']
        row = next(row for row in pool if row['id'] == pool_order.pk)
        self.assertIn('GRAB', row['allowed_actions'])

    def test_application_and_selection_recheck_original_minimum(self):
        from orders.models import OrderApplication
        self.service.game_category = None; self.service.save(update_fields=['game_category'])
        level = EscortLevel.objects.create(name='原最低等级', commission_rate=20, sort_order=10)
        low = EscortLevel.objects.create(name='较低等级', commission_rate=20, sort_order=5)
        self.service.required_level = level; self.service.save(update_fields=['required_level'])
        self.providers[0].escort_profile.level = low; self.providers[0].escort_profile.save(update_fields=['level'])
        self.providers[1].escort_profile.level = level; self.providers[1].escort_profile.save(update_fields=['level'])
        response = self.create(dispatch_mode='BOSS_SELECT')
        self.assertEqual(response.data['code'], 0, response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        Order.objects.filter(pk=order.pk).update(pool_entered_at=timezone.now()-timedelta(minutes=10),
                                                  auto_cancel_at=timezone.now()+timedelta(hours=1))
        self.service.required_level = None; self.service.save(update_fields=['required_level'])
        from users.test_voice_recordings import audio_file
        recordings = {}
        for account in self.accounts[:2]:
            self.auth(account)
            uploaded = self.client.post('/api/users/recordings/', {
                'audio': audio_file(), 'title': '报名试音', 'client_request_id': uuid4().hex,
            }, format='multipart')
            self.assertEqual(uploaded.data['code'], 0, uploaded.data)
            recordings[account.pk] = uploaded.data['data']['id']
        self.auth(self.accounts[0])
        self.assertNotEqual(self.client.post(f'/api/orders/orders/{order.pk}/grab/', {
            'recording_id': recordings[self.accounts[0].pk]}, format='json').data['code'], 0)
        self.auth(self.accounts[1])
        accepted = self.client.post(f'/api/orders/orders/{order.pk}/grab/', {
            'recording_id': recordings[self.accounts[1].pk]}, format='json')
        self.assertEqual(accepted.data['code'], 0, accepted.data)
        application = OrderApplication.objects.get(order=order, applicant=self.accounts[1])
        self.providers[1].escort_profile.level = low; self.providers[1].escort_profile.save(update_fields=['level'])
        self.auth(self.boss_account)
        url = f'/api/orders/orders/{order.pk}/applications/{application.pk}/select/'
        self.assertNotEqual(self.client.post(url, {}, format='json').data['code'], 0)
        self.providers[1].escort_profile.level = level; self.providers[1].escort_profile.save(update_fields=['level'])
        self.assertEqual(self.client.post(url, {}, format='json').data['code'], 0)

    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_corrupt_paid_scope_is_neither_visible_nor_grabbable(self):
        from orders.models import OrderPaidServiceScope
        self.service.game_category = None; self.service.save(update_fields=['game_category'])
        order = self.pool_order()
        snapshot = OrderPaidServiceScope.objects.get(order=order)
        snapshot.scope.pop('provider_kind'); snapshot.save(update_fields=['scope'])
        self.auth(self.accounts[0])
        pool = self.client.get('/api/orders/orders/', {'status':'pending'}).data['data']
        self.assertNotIn(order.pk, [row['id'] for row in pool])
        denied = self.client.post(f'/api/orders/orders/{order.pk}/grab/', {}, format='json')
        self.assertIn('原服务范围待核对', denied.data['msg'])

    @skipUnless(connection.vendor == 'mysql', '陪玩声明须使用真实 MySQL 生命周期锁')
    def test_malformed_qualification_snapshot_does_not_break_pool(self):
        self.service.game_category = None; self.service.save(update_fields=['game_category'])
        order = self.pool_order()
        Order.objects.filter(pk=order.pk).update(provider_requirement_snapshot=['invalid'])
        self.auth(self.accounts[0])
        pool = self.client.get('/api/orders/orders/', {'status':'pending'}).data['data']
        self.assertNotIn(order.pk, [row['id'] for row in pool])
        result = self.client.post(f'/api/orders/orders/{order.pk}/grab/', {}, format='json')
        self.assertIn('原服务范围待核对', result.data['msg'])


@override_settings(PRESTART_SCOPE_SNAPSHOT_ENABLED=True, GAME_COMMISSION_PAYMENT_ENABLED=False,
                   LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
                   GRAB_TEAM_WINDOW_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True)
class PaidScopeTeamAssignmentTest(APITransactionTestCase):
    setUp = team_fixture.StaffTeamDispatchTest.setUp
    auth = team_fixture.StaffTeamDispatchTest.auth
    create = team_fixture.StaffTeamDispatchTest.create
    assign = team_fixture.StaffTeamDispatchTest.assign

    def test_each_team_member_must_satisfy_original_minimum(self):
        from wallet.models import Transaction
        self.service.price = 5000
        self.service.save(update_fields=['price'])
        required = EscortLevel.objects.create(name='团队原最低等级', commission_rate=20, sort_order=10)
        lower = EscortLevel.objects.create(name='团队较低等级', commission_rate=20, sort_order=2)
        self.service.required_level = required; self.service.save(update_fields=['required_level'])
        self.providers[0].escort_profile.level = required; self.providers[0].escort_profile.save(update_fields=['level'])
        self.providers[1].escort_profile.level = lower; self.providers[1].escort_profile.save(update_fields=['level'])
        order = self.create()
        self.service.required_level = None; self.service.save(update_fields=['required_level'])
        balance_after_staff_order = 100000 - order.amount
        denied = self.assign(order)
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertEqual((denied.data['code'], denied.data['errorCode']), (409, 'CONFLICT'), denied.data)
        self.assertEqual(denied.data['msg'], '客服安排的新单由抢单池自动分发，不能直接指定陪玩；已安排订单请使用改派或转单流程')
        order.refresh_from_db()
        self.assertEqual(order.status, 'PENDING')
        self.assertFalse(order.providers.exists())
        from wallet.models import Wallet
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_after_staff_order)

        self.auth(self.boss)
        self.service.required_level = required; self.service.save(update_fields=['required_level'])
        request_id = f'team-minimum-{uuid4()}'
        payload = {
            'service_id': self.service.pk, 'dispatch_mode': 'BOSS_SELECT',
            'provider_ids': [self.accounts[p.pk].pk for p in self.providers[:2]],
            'client_request_id': request_id,
        }
        rejected = self.client.post('/api/orders/create/', payload, format='json')
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(rejected.data['code'], 400, rejected.data)
        self.assertEqual(rejected.data['msg'], '陪玩未开通对应端手游、难度或档位的接单资格')
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_after_staff_order)
        self.assertEqual(Transaction.objects.filter(order=order).count(), 1)

        self.providers[1].escort_profile.level = required; self.providers[1].escort_profile.save(update_fields=['level'])
        accepted = self.client.post('/api/orders/create/', {
            **payload, 'client_request_id': f'team-minimum-{uuid4()}',
        }, format='json')
        self.assertEqual(accepted.data['code'], 0, accepted.data)
        created = Order.objects.get(pk=accepted.data['data']['id'])
        self.assertTrue(created.requires_boss_selection)
        self.assertEqual(set(created.providers.values_list('provider_account_id', flat=True)),
                         {self.accounts[p.pk].pk for p in self.providers[:2]})
        self.assertEqual(Wallet.objects.get(user=self.boss).balance, balance_after_staff_order - created.amount)
