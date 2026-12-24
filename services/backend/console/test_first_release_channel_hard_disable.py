"""首版外部渠道硬禁用：KOOK／企微派单与 KOOK 积分不可启用、不可外发。"""
import hashlib
from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.external_channels import DISABLED_ERROR_CODE, DISABLED_MESSAGE, external_channels_enabled
from console.models import KookDispatchConfig, KookDispatchProbe, WecomDispatchConfig
from engagement.models import KookOnlineRuleVersion, KookPointsConfig
from integrations.kook_config import DEFAULT_TEMPLATE, encrypt_token
from orders.dispatching import channel_config, deliver_dispatch, dispatch_preview, enqueue_wecom_dispatch, queue_dispatch
from orders.models import KookDispatchRecord, Order, WecomDispatchRecord
from orders.tests.factories import configure_isolated_wecom, make_console_user, make_order, make_service, make_user

WEBHOOK = 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=isolated-test'


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, KOOK_BOT_TOKEN='',
                   WECOM_DISPATCH_ENABLED=False, WECOM_DISPATCH_WEBHOOK='')
class FirstReleaseChannelHardDisableTest(APITestCase):
    def setUp(self):
        self.kook_url = '/api/admin/config/kook-dispatch/'
        self.wecom_url = '/api/admin/config/wecom-dispatch/'
        self.points_url = '/api/admin/config/kook-points/'
        self.order = make_order(
            make_user(), service=make_service(price=10000), amount=8000, original_amount=10000,
            provider_income=6400, payment_status=Order.PaymentStatus.PAID,
        )

    def client_with(self, permissions):
        user = make_console_user(permissions)
        account = get_or_create_account_for_legacy_user(user)
        user.admin_membership.account = account
        user.admin_membership.save(update_fields=['account'])
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
        return client

    def kook_payload(self, **changes):
        route = {'id': 'main', 'name': '测试派单', 'enabled': True, 'channel_id': '123456',
                 'guild_id': '', 'game_category_id': None, 'gameplay_id': None, 'platform': '',
                 'template': DEFAULT_TEMPLATE, 'mention_role_ids': []}
        payload = {'revision': 0, 'enabled': True, 'bot_token': 'test-only-secret',
                   'auto_new_orders': True, 'auto_rejected_orders': False,
                   'provider_order_url': 'https://provider.xaesports.club', 'routes': [route]}
        payload.update(changes)
        return payload

    def wecom_payload(self, **changes):
        payload = {'revision': 0, 'enabled': True, 'auto_new_orders': True,
                   'auto_rejected_orders': False, 'webhook': WEBHOOK}
        payload.update(changes)
        return payload

    def points_payload(self, **changes):
        payload = {'revision': 0, 'enabled': True, 'guild_id': '123456',
                   'checkin_channel_id': '654321'}
        payload.update(changes)
        return payload

    def test_authorized_enable_requests_are_rejected_and_nothing_is_enabled(self):
        self.assertFalse(external_channels_enabled())
        configs = [
            (self.client_with(['dispatch_config:edit']), self.kook_url, self.kook_payload(), KookDispatchConfig),
            (self.client_with(['dispatch_config:edit']), self.wecom_url, self.wecom_payload(), WecomDispatchConfig),
            (self.client_with(['engagement:edit']), self.points_url, self.points_payload(), KookPointsConfig),
        ]
        for client, url, payload, model in configs:
            with self.subTest(url=url):
                response = client.put(url, payload, format='json')
                self.assertEqual(response.status_code, 409, response.data)
                self.assertEqual(response.data['errorCode'], DISABLED_ERROR_CODE)
                self.assertEqual(response.data['msg'], DISABLED_MESSAGE)
                row = model.objects.filter(pk=1).first()
                self.assertTrue(row is None or not row.enabled)

    def test_disabled_configuration_can_still_be_edited_without_enabling(self):
        kook = self.client_with(['dispatch_config:edit'])
        saved = kook.put(self.kook_url, self.kook_payload(enabled=False), format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertFalse(saved.data['data']['enabled'])
        row = KookDispatchConfig.objects.get(pk=1)
        self.assertFalse(row.enabled)
        self.assertEqual(row.revision, 1)
        again = kook.put(self.kook_url, self.kook_payload(
            revision=1, enabled=False, provider_order_url='https://provider.example.test'), format='json')
        self.assertEqual(again.status_code, 200, again.data)
        self.assertEqual(again.data['data']['provider_order_url'], 'https://provider.example.test')
        self.assertFalse(again.data['data']['enabled'])

        wecom = self.client_with(['dispatch_config:edit'])
        saved = wecom.put(self.wecom_url, self.wecom_payload(enabled=False), format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertFalse(saved.data['data']['enabled'])
        self.assertTrue(saved.data['data']['webhook_saved'])
        row = WecomDispatchConfig.objects.get(pk=1)
        self.assertFalse(row.enabled)
        self.assertEqual(row.revision, 1)

        points = self.client_with(['engagement:edit'])
        saved = points.put(self.points_url, self.points_payload(enabled=False), format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertFalse(saved.data['data']['enabled'])
        self.assertEqual(saved.data['data']['guild_id'], '123456')
        row = KookPointsConfig.objects.get(pk=1)
        self.assertFalse(row.enabled)
        self.assertEqual(row.revision, 1)

    def test_permission_denied_still_precedes_hard_disable_rejection(self):
        configs = [
            (self.client_with(['dispatch_config:view']), self.kook_url, self.kook_payload(), KookDispatchConfig),
            (self.client_with(['dispatch_config:view']), self.wecom_url, self.wecom_payload(), WecomDispatchConfig),
            (self.client_with(['engagement:view']), self.points_url, self.points_payload(), KookPointsConfig),
        ]
        for client, url, payload, model in configs:
            with self.subTest(url=url):
                response = client.put(url, payload, format='json')
                self.assertEqual(response.status_code, 403, response.data)
                self.assertFalse(model.objects.filter(pk=1, enabled=True).exists())

    def test_get_remains_readable_with_residual_enabled_configuration(self):
        KookDispatchConfig.objects.update_or_create(pk=1, defaults={
            'enabled': True, 'bot_token_ciphertext': encrypt_token('residual-token'),
            'routes': [{'id': 'main', 'name': '残留规则', 'enabled': True, 'channel_id': '123456',
                        'game_category_id': None, 'gameplay_id': None, 'platform': '',
                        'template': '', 'mention_role_ids': []}],
        })
        WecomDispatchConfig.objects.update_or_create(pk=1, defaults={
            'enabled': True, 'webhook_ciphertext': encrypt_token(WEBHOOK)})
        KookPointsConfig.objects.update_or_create(pk=1, defaults={
            'enabled': True, 'guild_id': '123456', 'checkin_channel_id': '654321'})
        KookOnlineRuleVersion.objects.get_or_create(
            pk=0, defaults={'revision': 0, 'window_ms': 7200000, 'points': 1})

        kook = self.client_with(['dispatch_config:view'])
        response = kook.get(self.kook_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['data']['enabled'])
        self.assertTrue(response.data['data']['token_saved'])
        wecom = self.client_with(['dispatch_config:view'])
        response = wecom.get(self.wecom_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['data']['enabled'])
        self.assertTrue(response.data['data']['webhook_saved'])
        points = self.client_with(['engagement:view'])
        response = points.get(self.points_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['data']['enabled'])

    def test_residual_enabled_config_is_not_ready_and_never_sends_order_dispatch(self):
        KookDispatchConfig.objects.update_or_create(pk=1, defaults={
            'enabled': True, 'bot_token_ciphertext': encrypt_token('residual-token'),
            'routes': [{'id': 'main', 'name': '残留规则', 'enabled': True, 'channel_id': '123456',
                        'game_category_id': None, 'gameplay_id': None, 'platform': '',
                        'template': '', 'mention_role_ids': []}],
        })
        configure_isolated_wecom()
        self.assertEqual(channel_config('KOOK', self.order)[:2], (False, ''))
        self.assertEqual(channel_config('WECOM', self.order)[:2], (False, ''))
        preview = dispatch_preview(self.order)
        self.assertTrue(all(not item['configured'] for item in preview['channels']))
        self.assertIsNone(queue_dispatch(self.order, 'KOOK'))
        self.assertIsNone(queue_dispatch(self.order, 'WECOM'))
        self.assertIsNone(enqueue_wecom_dispatch(self.order, KookDispatchRecord.Trigger.NEW_ORDER))

        kook_record = KookDispatchRecord.objects.create(
            order=self.order, sequence=0, trigger=KookDispatchRecord.Trigger.NEW_ORDER,
            channel_id='123456', content='旧待发文案', card_content='[]')
        wecom_target = hashlib.sha256(WEBHOOK.encode()).hexdigest()
        wecom_record = WecomDispatchRecord.objects.create(
            order=self.order, sequence=0, trigger=KookDispatchRecord.Trigger.NEW_ORDER,
            channel_id=wecom_target, content='旧待发文案')
        with patch('integrations.kook.KookClient.send_channel_message') as kook_send, \
                patch('integrations.wecom.WecomClient.send_text') as wecom_send, \
                patch('integrations.kook.urlopen') as kook_http, patch('integrations.wecom.urlopen') as wecom_http:
            self.assertEqual(deliver_dispatch('KOOK', kook_record.pk), 'failed:first_release_disabled')
            self.assertEqual(deliver_dispatch('WECOM', wecom_record.pk), 'failed:first_release_disabled')
            kook_send.assert_not_called()
            wecom_send.assert_not_called()
            kook_http.assert_not_called()
            wecom_http.assert_not_called()
        for record, model in ((kook_record, KookDispatchRecord), (wecom_record, WecomDispatchRecord)):
            row = model.objects.get(pk=record.pk)
            self.assertEqual((row.status, row.attempts, row.last_error), ('FAILED', 0, DISABLED_MESSAGE))

    def test_residual_enabled_config_cannot_send_kook_probe_card(self):
        KookDispatchConfig.objects.update_or_create(pk=1, defaults={
            'enabled': True, 'bot_token_ciphertext': encrypt_token('residual-token'),
            'routes': [{'id': 'main', 'name': '残留规则', 'enabled': True, 'channel_id': '123456',
                        'game_category_id': None, 'gameplay_id': None, 'platform': '',
                        'template': '', 'mention_role_ids': []}],
        })
        client = self.client_with(['dispatch_config:edit'])
        body = {'route_id': 'main', 'request_id': str(uuid4()), 'confirm': True}
        with patch('integrations.kook.KookClient.send_channel_message') as send, \
                patch('integrations.kook.urlopen') as http:
            response = client.post(self.kook_url + 'test/', body, format='json')
            send.assert_not_called()
            http.assert_not_called()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['errorCode'], DISABLED_ERROR_CODE)
        self.assertFalse(KookDispatchProbe.objects.exists())

    def test_residual_kook_points_config_cannot_connect_or_challenge(self):
        from engagement.kook_points import enabled_config, challenge
        from engagement.models import KookPointsConfig
        from rest_framework.exceptions import ValidationError

        KookPointsConfig.objects.update_or_create(pk=1, defaults={'enabled': True})
        self.assertIsNone(enabled_config())

        account = get_or_create_account_for_legacy_user(make_user())
        with self.assertRaises(ValidationError):
            challenge(account)

    def test_kook_channel_check_requires_permission_and_blocked_before_external_call(self):
        KookDispatchConfig.objects.update_or_create(pk=1, defaults={
            'enabled': False, 'bot_token_ciphertext': encrypt_token('check-token'),
            'routes': [{'id': 'main', 'name': '规则', 'enabled': True, 'channel_id': '123456',
                        'game_category_id': None, 'gameplay_id': None, 'platform': '',
                        'template': '', 'mention_role_ids': []}],
        })
        url = '/api/admin/config/kook-dispatch/check/'
        denied = self.client_with(['order:view']).post(url, {}, format='json')
        self.assertEqual(denied.status_code, 403)

        allowed_client = self.client_with(['dispatch_config:edit'])
        with patch('integrations.kook.KookClient.get_channel') as get_channel, \
                patch('integrations.kook.urlopen') as http:
            response = allowed_client.post(url, {}, format='json')
            get_channel.assert_not_called()
            http.assert_not_called()
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['errorCode'], DISABLED_ERROR_CODE)

    @override_settings(FIRST_RELEASE_EXTERNAL_CHANNELS_ENABLED=True)
    def test_central_switch_can_lift_gate_for_future_paid_release(self):
        self.assertTrue(external_channels_enabled())
        response = self.client_with(['dispatch_config:edit']).put(
            self.kook_url, self.kook_payload(), format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(KookDispatchConfig.objects.get(pk=1).enabled)
