"""Exercise dispatch snapshot migrations against real MySQL row locks."""
from importlib import import_module
import json
from unittest import skipUnless

from django.apps import apps
from django.db import connection, transaction
from django.test import TransactionTestCase

from console.models import KookDispatchConfig
from orders.kook_dispatch import build_card
from orders.models import KookDispatchRecord, WecomDispatchRecord
from orders.tests.factories import make_order, make_service, make_user
from stores.links import store_url


@skipUnless(connection.vendor == 'mysql', 'Requires real MySQL')
class PendingDispatchMySQLTest(TransactionTestCase):
    def test_pending_snapshots_change_and_sent_history_stays_intact(self):
        kook = import_module('orders.migrations.0080_fix_pending_default_kook_text')
        wecom = import_module('orders.migrations.0079_fix_pending_wecom_settlement_text')
        old_template = import_module('console.migrations.0017_update_default_dispatch_settlement_text').OLD
        KookDispatchConfig.objects.create(pk=1, routes=[{'id': 'default', 'template': kook.DEFAULT_TEMPLATE}])
        boss = make_user()
        service = make_service(price=10000)
        sent_history = None
        for sequence, status in enumerate(('PENDING', 'SENT')):
            order = make_order(boss, service=service, amount=10000)
            # 当年的快照只能按历史模板还原，不能用现渲染器产出新格式再要求迁移替换。
            text = old_template.format(
                trigger='待接单', provider_income=9000, provider_income_yuan=900,
                order_no=order.order_no, service_name='陪玩服务', escort_mode='在线陪玩',
                game_rounds=1, price_unit='局', game_region='电信区', gameplay_requirements='无')
            self.assertTrue(kook.default_output(text))
            card = build_card(text, role_ids=['123'], provider_order_url='https://example.test/provider')
            record = KookDispatchRecord.objects.create(order=order, trigger='NEW_ORDER', channel_id='123',
                route_key='default', status=status, content=text, card_content=card)
            if status == 'PENDING':
                # 生成派单卡片时 build_card 会把接单链接换成本店域名，先留存迁移前的按钮值。
                pending_provider_value = json.loads(card)[0]['modules'][-1]['elements'][0]['value']
                self.assertEqual(pending_provider_value, store_url('https://example.test/provider'))
                self.assertNotIn('example.test', pending_provider_value)
            if status == 'SENT':
                sent_history = (record.content, record.card_content)
            WecomDispatchRecord.objects.create(order=order, trigger='NEW_ORDER', channel_id='fingerprint',
                status=status, content='订单内容' + wecom.OLD)
        with transaction.atomic():
            wecom.update_pending_wecom(apps, None)
            kook.repair(apps, None)
        pending = KookDispatchRecord.objects.get(status='PENDING')
        sent = KookDispatchRecord.objects.get(status='SENT')
        self.assertIn(kook.NEW_SENTENCE, pending.content)
        self.assertIn(kook.OLD_SENTENCE, sent.content)
        self.assertEqual((sent.content, sent.card_content), sent_history)
        modules = json.loads(pending.card_content)[0]['modules']
        self.assertEqual(next(module['text']['content'] for module in modules
                              if module.get('text', {}).get('type') == 'plain-text'), pending.content)
        self.assertEqual(modules[-1]['elements'][0]['value'], pending_provider_value)
        self.assertTrue(WecomDispatchRecord.objects.get(status='PENDING').content.endswith(wecom.NEW))
        self.assertTrue(WecomDispatchRecord.objects.get(status='SENT').content.endswith(wecom.OLD))
