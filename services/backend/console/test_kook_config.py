import json
from unittest.mock import MagicMock, patch
from uuid import uuid4
from urllib.error import HTTPError

from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from integrations.kook import KookClient, KookDeliveryUnknown, KookError, KookMessageResult
from integrations.kook_config import DEFAULT_TEMPLATE, decrypt_token, encrypt_token, get_kook_config, route_for_order
from orders.dispatching import deliver_dispatch, dispatch_preview, queue_dispatch
from orders.kook_dispatch import enqueue_kook_dispatch
from orders.models import GameCategory, Gameplay, KookDispatchRecord, Order, WecomDispatchRecord
from orders.tests.factories import make_console_user, make_order, make_service, make_user
from wallet.models import Transaction
from .models import AdminAuditLog, KookDispatchConfig, KookDispatchProbe


class TokenEncryptionTest(SimpleTestCase):
    def test_ciphertext_never_contains_token_and_key_rotation_can_use_fallback(self):
        ciphertext = encrypt_token('test-only-secret')
        self.assertNotIn('test-only-secret', ciphertext)
        self.assertEqual(decrypt_token(ciphertext), 'test-only-secret')
        with override_settings(SECRET_KEY='different', SECRET_KEY_FALLBACKS=[]):
            self.assertEqual(decrypt_token(ciphertext), '')
        with override_settings(SECRET_KEY='different', SECRET_KEY_FALLBACKS=['pilot-test-only-secret-key-not-for-production-use']):
            self.assertEqual(decrypt_token(ciphertext), 'test-only-secret')

    @patch('integrations.kook.urlopen')
    def test_channel_check_uses_get_and_rejects_voice_or_category(self, network):
        response = MagicMock()
        network.return_value = response
        response.__enter__.return_value.read.return_value = json.dumps({'code': 0, 'data': {
            'id': '123', 'guild_id': '456', 'name': '派单', 'type': 1, 'is_category': False}}).encode()
        client = KookClient(token='test-only')
        self.assertEqual(client.get_channel('123')['guild_id'], '456')
        self.assertEqual(network.call_args.args[0].get_method(), 'GET')
        self.assertTrue(network.call_args.args[0].full_url.endswith('/channel/view?target_id=123'))
        response.__enter__.return_value.read.return_value = json.dumps({'code': 0, 'data': {'type': 2}}).encode()
        with self.assertRaisesMessage(KookError, '文字频道'):
            client.get_channel('123')

    @patch('integrations.kook.urlopen')
    def test_detail_permission_failure_can_confirm_metadata_from_authorized_guild_list(self, network):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({'code': 0, 'data': {
            'items': [{'id': '123', 'name': '派单', 'type': 1}], 'meta': {'page_total': 1}}}).encode()
        network.side_effect = [HTTPError('https://www.kookapp.cn', 403, 'Forbidden', {}, None), response]
        result = KookClient(token='test-only').get_channel('123', guild_id='456')
        self.assertEqual(result['verification'], 'channel_list')
        self.assertEqual(result['channel_id'], '123')
        self.assertIn('/channel/list?', network.call_args.args[0].full_url)
        self.assertEqual(network.call_args.args[0].get_method(), 'GET')


# 本类验证后续付费版本的渠道机制；首版硬禁用由独立用例锁定。
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, KOOK_BOT_TOKEN='',
                   FIRST_RELEASE_EXTERNAL_CHANNELS_ENABLED=True)
class KookConfigTest(APITestCase):
    def setUp(self):
        self.staff = make_console_user(['dispatch_config:view', 'dispatch_config:edit', 'order:dispatch'])
        self.account = get_or_create_account_for_legacy_user(self.staff)
        membership = self.staff.admin_membership
        membership.account = self.account
        membership.save(update_fields=['account'])
        self.role = membership.roles.get()
        token, _ = issue_account_tokens(self.account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        self.game = GameCategory.objects.create(name='测试游戏')
        self.gameplay = Gameplay.objects.create(name='测试玩法', code='kook-test')
        self.service = make_service(game_category=self.game, gameplay=self.gameplay, platform='PC', security_level='ANY')
        self.order = make_order(make_user(), service=self.service, amount=8000, original_amount=10000, provider_income=6400,
            remark='内部原价100元老板实付80元', game_region='微信区',
            gameplay_snapshot={'id': self.gameplay.pk, 'name': '测试玩法', 'platform': 'PC', 'price_unit': '小时'})
        self.url = '/api/admin/config/kook-dispatch/'

    def payload(self, **changes):
        data = {'revision': 0, 'enabled': True, 'bot_token': 'test-only-secret',
            'auto_new_orders': True, 'auto_rejected_orders': True,
            'provider_order_url': 'https://provider.xaesports.club', 'routes': [self.route()]}
        data.update(changes)
        return data

    def route(self, **changes):
        route = {'id': 'main', 'name': '测试派单', 'enabled': True, 'channel_id': '123456',
            'game_category_id': None, 'gameplay_id': None, 'platform': '',
            'template': DEFAULT_TEMPLATE, 'mention_role_ids': ['123']}
        route.update(changes)
        return route

    def save(self, **changes):
        response = self.client.put(self.url, self.payload(**changes), format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']

    def test_save_encrypts_token_and_redacts_reads_and_audit(self):
        data = self.save()
        self.assertTrue(data['ready'])
        row = KookDispatchConfig.objects.get(pk=1)
        self.assertNotIn('test-only-secret', row.bot_token_ciphertext)
        self.assertEqual(decrypt_token(row.bot_token_ciphertext), 'test-only-secret')
        self.assertNotIn('test-only-secret', json.dumps(data, default=str))
        self.assertNotIn('bot_token_ciphertext', data)
        self.assertEqual(AdminAuditLog.objects.get(path=self.url).request_body['bot_token'], '***')
        self.assertNotIn('test-only-secret', repr(get_kook_config()))

    def test_blank_token_preserves_it_and_clear_requires_disabling(self):
        self.save()
        self.save(revision=1, bot_token='')
        self.assertEqual(get_kook_config().token, 'test-only-secret')
        response = self.client.put(self.url, self.payload(revision=2, bot_token='', clear_token=True), format='json')
        self.assertEqual(response.status_code, 400)
        self.save(revision=2, enabled=False, bot_token='', clear_token=True)
        self.assertFalse(get_kook_config().ready)
        self.assertEqual(get_kook_config().token, '')

    def test_stale_revision_cannot_overwrite_token_or_routes(self):
        self.save()
        response = self.client.put(self.url, self.payload(bot_token='stale-secret'), format='json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(get_kook_config().token, 'test-only-secret')

    def test_missing_token_rolls_back_first_save(self):
        response = self.client.put(self.url, self.payload(bot_token=''), format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(KookDispatchConfig.objects.exists())

    def test_view_permission_cannot_edit_check_preview_or_send(self):
        self.role.permissions = ['dispatch_config:view']
        self.role.save()
        self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertEqual(self.client.put(self.url, self.payload(), format='json').status_code, 403)
        for action in ['check', 'preview', 'test']:
            self.assertEqual(self.client.post(self.url + action + '/', {}, format='json').status_code, 403)
        self.role.permissions = ['order:dispatch']
        self.role.save()
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.credentials()
        self.assertEqual(self.client.get(self.url).status_code, 401)

    def test_template_forbids_internal_fields_attributes_and_missing_payout(self):
        for template in ['{order_no} {amount} {provider_income}', '{order_no} {remark} {provider_income}',
                '{order_no} {provider_income.__class__}', '{order_no} {provider_income!r}',
                '{order_no} {provider_income:1000}', '{order_no}', '{order_no} {provider_income',
                '{order_no} {provider_income}' + '{gameplay_requirements}' * 5]:
            with self.subTest(template=template):
                response = self.client.put(self.url, self.payload(routes=[self.route(template=template)]), format='json')
                self.assertEqual(response.status_code, 400)
        response = self.client.post(self.url + 'preview/', {'template': DEFAULT_TEMPLATE}, format='json')
        self.assertEqual(response.status_code, 200)
        self.assertIn('TEST-KOOK-001', response.data['data']['content'])

    def test_route_and_link_validation(self):
        for changes in [{'channel_id': 'not-channel'}, {'mention_role_ids': ['all']}, {'game_category_id': 999999}]:
            self.assertEqual(self.client.put(self.url, self.payload(routes=[self.route(**changes)]), format='json').status_code, 400)
        for url in ['http://provider.xaesports.club', 'https://name:password@example.com']:
            self.assertEqual(self.client.put(self.url, self.payload(provider_order_url=url), format='json').status_code, 400)

    def test_order_routes_use_first_match_and_skip_disabled_or_mismatching_rules(self):
        routes = [self.route(id='disabled', enabled=False), self.route(id='mobile', platform='MOBILE'),
            self.route(id='game', game_category_id=self.game.pk, gameplay_id=self.gameplay.pk, platform='PC', channel_id='222222'),
            self.route(id='default')]
        self.save(routes=routes)
        self.assertEqual(route_for_order(get_kook_config(), self.order)['id'], 'game')
        self.order.gameplay_snapshot['id'] = -1
        self.assertEqual(route_for_order(get_kook_config(), self.order)['id'], 'default')

    def test_preview_distinguishes_queued_snapshot_from_current_retry_configuration(self):
        old_template = '旧频道 {order_no} {original_amount}'
        new_template = '新频道 {order_no} {original_amount}'
        self.save(routes=[self.route(template=old_template)])
        url = f'/api/admin/orders/{self.order.pk}/dispatch-message/'
        key = self.client.get(url).data['data']['channels'][0]['confirmation_key']
        queued = self.client.post(url, {'channels': ['KOOK'], 'confirmation_keys': {'KOOK': key}}, format='json')
        self.assertEqual(queued.status_code, 200, queued.data)
        record = KookDispatchRecord.objects.get(order=self.order)
        self.assertEqual(record.status, 'PENDING')
        self.save(revision=1, routes=[self.route(name='新规则', channel_id='999999', template=new_template)])
        old = self.client.get(url).data['data']['channels'][0]
        self.assertEqual((old['status'], old['target_id'], old['target_source'], old['route_name']), ('PENDING', '123456', 'recorded', ''))
        self.assertEqual(old['content_source'], 'recorded')
        self.assertIn('旧频道', old['content'])

        # Target mismatch is rejected by the real delivery logic before any network call.
        self.assertEqual(deliver_dispatch('KOOK', record.pk), 'failed:configuration')
        retry = self.client.get(url).data['data']['channels'][0]
        self.assertEqual((retry['status'], retry['target_id'], retry['previous_target_id'], retry['route_name']), ('FAILED', '999999', '123456', '新规则'))
        self.assertEqual(retry['content_source'], 'retry')
        self.assertIn('新频道', retry['content'])

        # Synthetic historical states exercise display of records when the current channel is disabled.
        self.save(revision=2, enabled=False, routes=[self.route(name='新规则', channel_id='999999', template=new_template)])
        for state in ('PENDING', 'SENDING', 'SENT', 'UNKNOWN', 'SKIPPED'):
            KookDispatchRecord.objects.filter(pk=record.pk).update(status=state)
            item = self.client.get(url).data['data']['channels'][0]
            self.assertFalse(item['configured'])
            self.assertEqual((item['status'], item['target_id'], item['content_source']), (state, '123456', 'recorded'))
            self.assertIn('旧频道', item['content'])
        KookDispatchRecord.objects.filter(pk=record.pk).update(content='')
        item = self.client.get(url).data['data']['channels'][0]
        self.assertEqual((item['content_source'], item['content']), ('unavailable', ''))
        KookDispatchRecord.objects.filter(pk=record.pk).update(status='FAILED')
        self.save(revision=3, enabled=False, routes=[])
        item = self.client.get(url).data['data']['channels'][0]
        self.assertEqual((item['configured'], item['target_id'], item['content_source']), (False, '', 'fallback'))
        self.assertIn(self.order.order_no, item['content'])

    @override_settings(WECOM_DISPATCH_ENABLED=True, WECOM_DISPATCH_WEBHOOK='https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=isolated-test')
    def test_stale_multi_channel_confirmation_never_partially_queues(self):
        # 现行企微配置读门店 WecomDispatchConfig 行（非环境变量），须落库加密 webhook。
        from console.models import WecomDispatchConfig
        WecomDispatchConfig.objects.update_or_create(pk=1, defaults={
            'enabled': True,
            'webhook_ciphertext': encrypt_token('https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=isolated-test'),
        })
        self.save(routes=[self.route(template='旧规则 {order_no} {original_amount}')])
        url = f'/api/admin/orders/{self.order.pk}/dispatch-message/'
        def keys():
            return {item['channel']: item['confirmation_key'] for item in self.client.get(url).data['data']['channels']}
        old = keys()
        self.assertEqual(self.client.post(url, {'channels': ['KOOK']}, format='json').status_code, 400)
        self.save(revision=1, routes=[self.route(channel_id='999999', template='新规则 {order_no} {original_amount}')])
        rejected = self.client.post(url, {'channels': ['KOOK', 'WECOM'], 'confirmation_keys': old}, format='json')
        self.assertEqual((rejected.status_code, rejected.data['errorCode']), (409, 'DISPATCH_PREVIEW_CHANGED'))
        self.assertFalse(KookDispatchRecord.objects.filter(order=self.order).exists())
        self.assertFalse(WecomDispatchRecord.objects.filter(order=self.order).exists())

        fresh = keys()
        accepted = self.client.post(url, {'channels': ['KOOK', 'WECOM'], 'confirmation_keys': fresh}, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        record = KookDispatchRecord.objects.get(order=self.order)
        self.assertEqual(record.channel_id, '999999')
        self.assertIn('新规则', record.content)
        self.assertEqual(WecomDispatchRecord.objects.filter(order=self.order).count(), 1)

    def test_confirmation_detects_new_round_and_changed_channel_state(self):
        self.save()
        url = f'/api/admin/orders/{self.order.pk}/dispatch-message/'
        def key():
            return self.client.get(url).data['data']['channels'][0]['confirmation_key']
        old = key()
        Order.objects.filter(pk=self.order.pk).update(reject_count=1)
        rejected = self.client.post(url, {'channels': ['KOOK'], 'confirmation_keys': {'KOOK': old}}, format='json')
        self.assertEqual(rejected.status_code, 409)
        self.assertFalse(KookDispatchRecord.objects.filter(order=self.order).exists())
        fresh = key()
        self.order.refresh_from_db()
        record = queue_dispatch(self.order, 'KOOK')
        self.assertIsNotNone(record)
        rejected = self.client.post(url, {'channels': ['KOOK'], 'confirmation_keys': {'KOOK': fresh}}, format='json')
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(KookDispatchRecord.objects.filter(order=self.order).count(), 1)

    def test_confirmation_detects_template_link_and_mention_changes(self):
        self.save()
        url = f'/api/admin/orders/{self.order.pk}/dispatch-message/'
        def key():
            data = self.client.get(url).data['data']
            self.assertNotIn('test-only-secret', json.dumps(data, default=str))
            return data['channels'][0]['confirmation_key']
        changes = [
            {'routes': [self.route(template='改动 {order_no} {original_amount}')]},
            {'routes': [self.route(template='改动 {order_no} {original_amount}')], 'provider_order_url': 'https://example.test/new'},
            {'routes': [self.route(template='改动 {order_no} {original_amount}', mention_role_ids=['456'])], 'provider_order_url': 'https://example.test/new'},
        ]
        for revision, change in enumerate(changes, start=1):
            old = key()
            self.save(revision=revision, **change)
            result = self.client.post(url, {'channels': ['KOOK'], 'confirmation_keys': {'KOOK': old}}, format='json')
            self.assertEqual(result.status_code, 409, result.data)
            self.assertFalse(KookDispatchRecord.objects.filter(order=self.order).exists())

    def test_prepared_plan_is_queued_unchanged_if_configuration_changes_after_check(self):
        self.save(routes=[self.route(template='已确认 {order_no} {original_amount}')])
        _, plans = dispatch_preview(self.order, include_plans=True)
        self.save(revision=1, routes=[self.route(channel_id='999999', template='后改 {order_no} {original_amount}')])
        record = queue_dispatch(self.order, 'KOOK', manual=True, prepared=plans['KOOK'])
        self.assertEqual(record.channel_id, '123456')
        self.assertIn('已确认', record.content)
        self.assertIn('已确认', record.card_content)
        self.assertNotIn('后改', record.card_content)
        # The real delivery check rejects a now-different target before network access.
        self.assertEqual(deliver_dispatch('KOOK', record.pk), 'failed:configuration')

    def test_preview_card_effects_follow_actual_current_and_recorded_card(self):
        self.save(routes=[self.route(mention_role_ids=['123', '456'])], provider_order_url='https://example.test/private-path')
        url = f'/api/admin/orders/{self.order.pk}/dispatch-message/'
        data = self.client.get(url).data['data']
        channel = data['channels'][0]
        self.assertEqual(channel['card_details'], {'mention_role_ids': ['123', '456'], 'link_count': 1})
        self.assertNotIn('example.test/private-path', json.dumps(data, ensure_ascii=False))
        response = self.client.post(url, {'channels': ['KOOK'], 'confirmation_keys': {'KOOK': channel['confirmation_key']}}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        record = KookDispatchRecord.objects.get(order=self.order)
        self.save(revision=1, routes=[self.route(mention_role_ids=['789'])], provider_order_url='')
        historical = self.client.get(url).data['data']['channels'][0]
        self.assertEqual(historical['card_details'], {'mention_role_ids': ['123', '456'], 'link_count': 1})
        KookDispatchRecord.objects.filter(pk=record.pk).update(status='FAILED')
        retry = self.client.get(url).data['data']['channels'][0]
        self.assertEqual(retry['card_details'], {'mention_role_ids': ['789'], 'link_count': 0})
        KookDispatchRecord.objects.filter(pk=record.pk).update(status='PENDING', card_content='')
        self.assertIsNone(self.client.get(url).data['data']['channels'][0]['card_details'])
        KookDispatchRecord.objects.filter(pk=record.pk).update(card_content='[{"type":"card","modules":[{"type":"section","text":{"type":"kmarkdown","content":"(met)all(met)"}}]}]')
        self.assertIsNone(self.client.get(url).data['data']['channels'][0]['card_details'])
        # KOOK sections may include an accessory button; do not claim there are
        # no links when the historical card has unsupported extra structure.
        KookDispatchRecord.objects.filter(pk=record.pk).update(card_content=json.dumps([{
            'type': 'card', 'modules': [{'type': 'section', 'text': {'type': 'plain-text', 'content': '旧卡片'},
                'accessory': {'type': 'button', 'click': 'link', 'value': 'https://example.test'}}],
        }]))
        self.assertIsNone(self.client.get(url).data['data']['channels'][0]['card_details'])

    def test_preview_card_without_mentions_or_links(self):
        self.save(routes=[self.route(mention_role_ids=[])], provider_order_url='')
        item = self.client.get(f'/api/admin/orders/{self.order.pk}/dispatch-message/').data['data']['channels'][0]
        self.assertEqual(item['card_details'], {'mention_role_ids': [], 'link_count': 0})

    @patch('orders.kook_dispatch._send_task_safely')
    @patch('integrations.kook.KookClient.send_channel_message', return_value=KookMessageResult('msg-1'))
    def test_actual_queued_card_matches_preview_and_retains_template_snapshot(self, send, enqueue):
        self.save(routes=[self.route(template='指定频道\n{order_no}\n原价 {original_amount} {currency_name}')])
        preview = dispatch_preview(self.order)['channels'][0]
        self.assertEqual(preview['target_id'], '123456')
        self.assertIn('原价 1000 浪花', preview['content'])
        with self.captureOnCommitCallbacks(execute=True):
            record = queue_dispatch(self.order, 'KOOK')
            again = queue_dispatch(self.order, 'KOOK')
        self.assertEqual(record.pk, again.pk)
        enqueue.assert_called_once()
        self.assertEqual(record.content, preview['content'])
        self.save(revision=1, routes=[self.route(template='新文案 {order_no} {original_amount}')])
        self.assertEqual(deliver_dispatch('KOOK', record.pk), 'sent:msg-1')
        self.assertIn('指定频道', send.call_args.kwargs['content'])
        self.assertNotIn('test-only-secret', send.call_args.kwargs['content'])
        self.assertNotIn('内部原价', send.call_args.kwargs['content'])

    @patch('orders.kook_dispatch._send_task_safely')
    @patch('integrations.kook.KookClient.send_channel_message')
    def test_changed_target_or_disabled_rule_blocks_old_queued_message(self, send, enqueue):
        self.save()
        record = queue_dispatch(self.order, 'KOOK')
        self.save(revision=1, routes=[self.route(channel_id='999999')])
        self.assertEqual(deliver_dispatch('KOOK', record.pk), 'failed:configuration')
        send.assert_not_called()

    @patch('orders.kook_dispatch._send_task_safely')
    def test_auto_switches_and_unmatched_orders_do_not_enqueue(self, enqueue):
        self.save(auto_new_orders=False, auto_rejected_orders=False)
        for trigger in ['NEW_ORDER', 'PROVIDER_REJECTED']:
            self.assertIsNone(enqueue_kook_dispatch(self.order, trigger))
        self.save(revision=1, routes=[self.route(platform='MOBILE')])
        self.assertIsNone(queue_dispatch(self.order, 'KOOK'))
        enqueue.assert_not_called()

    @patch('integrations.kook.KookClient.get_channel', return_value={'name': '测试频道', 'channel_id': '123456', 'guild_id': '888'})
    def test_channel_check_is_read_only_even_when_dispatch_disabled(self, check):
        self.save(enabled=False)
        response = self.client.post(self.url + 'check/', {'route_id': 'main'}, format='json')
        self.assertEqual(response.status_code, 200)
        check.assert_called_once_with('123456', guild_id='')
        self.assertFalse(KookDispatchProbe.objects.exists())

    @patch('integrations.kook.KookClient.send_channel_message', return_value=KookMessageResult('test-message'))
    def test_probe_is_explicit_idempotent_and_creates_no_orders_or_transactions(self, send):
        self.save(enabled=False)
        before = (Order.objects.count(), Transaction.objects.count())
        body = {'route_id': 'main', 'request_id': str(uuid4())}
        self.assertEqual(self.client.post(self.url + 'test/', body, format='json').status_code, 400)
        body['confirm'] = True
        for _ in range(2):
            result = self.client.post(self.url + 'test/', body, format='json')
            self.assertEqual(result.data['data']['status'], 'SENT')
        send.assert_called_once()
        self.assertIn('联调测试', send.call_args.kwargs['content'])
        self.assertNotIn('(rol)', send.call_args.kwargs['content'])
        self.assertEqual((Order.objects.count(), Transaction.objects.count()), before)

    @patch('integrations.kook.KookClient.send_channel_message', side_effect=KookDeliveryUnknown('timeout'))
    def test_probe_unknown_result_is_not_automatically_repeated(self, send):
        self.save()
        body = {'route_id': 'main', 'request_id': str(uuid4()), 'confirm': True}
        for _ in range(2):
            response = self.client.post(self.url + 'test/', body, format='json')
            self.assertEqual(response.data['data']['status'], 'UNKNOWN')
        send.assert_called_once()

    @override_settings(KOOK_ENABLED=True, KOOK_BOT_TOKEN='legacy-token', KOOK_DISPATCH_CHANNEL_ID='777777')
    def test_first_admin_save_can_migrate_environment_token_without_echoing_it(self):
        data = self.save(bot_token='')
        self.assertTrue(data['token_saved'])
        self.assertEqual(get_kook_config().token, 'legacy-token')
        self.assertNotIn('legacy-token', json.dumps(data, default=str))
