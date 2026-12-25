import copy
import hashlib

from django.test import override_settings
from rest_framework.test import APIClient, APITestCase

from chat.models import ChatMessage
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from common.compliance import (
    BUILTIN_RULES_V1, ComplianceUnavailable, RuleSnapshot,
    normalize_rules, rules_sha256,
)
from console.models import ContentComplianceReceipt
from orders.tests.factories import make_console_user, make_user
from stores.models import Store


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class ChatMessageContentComplianceTest(APITestCase):
    def setUp(self):
        super().setUp()
        self.boss_user = make_user()
        self.boss = get_or_create_account_for_legacy_user(self.boss_user)
        staff_user = make_console_user(['chat:view', 'chat:reply', 'chat:supervise', 'content:view'])
        self.staff = get_or_create_account_for_legacy_user(staff_user)
        staff_user.admin_membership.account = self.staff
        staff_user.admin_membership.save(update_fields=['account'])
        self.boss_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.boss)[0])
        self.staff_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.staff)[0])

    def session_id(self):
        response = self.boss_client.get('/api/chat/session/')
        self.assertEqual(response.status_code, 200, response.data)
        return response.data['data']['session']['id']

    def test_boss_chat_blocks_violating_text_without_side_effects_and_records_clean_receipt(self):
        session_id = self.session_id()
        for text in ('最终解释权归本店', '本店服务全网最低，绝对第一'):
            response = self.boss_client.post('/api/chat/send/', {
                'content': text, 'client_message_id': f'chat-bad-{len(text)}01',
            }, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertEqual(response.data['code'], 400)
            self.assertEqual(response.data['errorCode'], 'CONTENT_COMPLIANCE_VIOLATION')
        self.assertEqual(ChatMessage.objects.count(), 0)
        self.assertEqual(ContentComplianceReceipt.objects.count(), 0)
        session_messages = self.boss_client.get(f'/api/chat/session/').data['data']['messages']
        self.assertEqual(session_messages, [])
        from chat.models import ChatSession
        self.assertEqual(ChatSession.objects.get(pk=session_id).unread_support, 0)

        clean = '请问客服在吗，想找老板推荐今晚的服务'
        sent = self.boss_client.post('/api/chat/send/', {
            'content': clean, 'client_message_id': 'chat-clean-0001',
        }, format='json')
        self.assertEqual(sent.status_code, 200, sent.data)
        self.assertEqual(sent.data['code'], 0)
        message_id = sent.data['data']['id']
        receipt = ContentComplianceReceipt.objects.get()
        self.assertEqual((receipt.content_type, receipt.object_id, receipt.field_name),
                         ('chat_message', message_id, 'CHAT_MESSAGE_TEXT'))
        self.assertEqual(receipt.content_sha256, hashlib.sha256(clean.encode('utf-8')).hexdigest())
        self.assertEqual(receipt.matched_rule_codes, [])
        self.assertEqual(receipt.actor_account_id, self.boss.pk)
        self.assertNotIn(clean, str(receipt.__dict__))

        listed = self.staff_client.get('/api/admin/content-compliance-receipts/', {
            'content_type': 'chat_message', 'field_name': 'CHAT_MESSAGE_TEXT',
        })
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data['data']['count'], 1)
        row = listed.data['data']['results'][0]
        self.assertEqual((row['objectId'], row['fieldName'], row['contentSha256']),
                         (message_id, 'CHAT_MESSAGE_TEXT', receipt.content_sha256))

    def test_staff_reply_blocks_violating_text_and_records_clean_reply_receipt(self):
        session_id = self.session_id()
        blocked = self.staff_client.post(f'/api/admin/chat-sessions/{session_id}/reply/', {
            'content': '本店保留最终解释权', 'client_message_id': 'staff-bad-00001',
        }, format='json')
        self.assertEqual(blocked.status_code, 400, blocked.data)
        self.assertEqual(blocked.data.get('errorCode'), 'CONTENT_COMPLIANCE_VIOLATION')
        self.assertFalse(ChatMessage.objects.filter(is_from_support=True).exists())
        self.assertFalse(ContentComplianceReceipt.objects.exists())

        reply = self.staff_client.post(f'/api/admin/chat-sessions/{session_id}/reply/', {
            'content': '你好，已为你登记咨询', 'client_message_id': 'staff-ok-000001',
        }, format='json')
        self.assertEqual(reply.status_code, 200, reply.data)
        self.assertEqual(reply.data['code'], 0, reply.data)
        message = ChatMessage.objects.get(is_from_support=True)
        receipt = ContentComplianceReceipt.objects.get()
        self.assertEqual((receipt.content_type, receipt.object_id, receipt.field_name),
                         ('chat_message', message.pk, 'CHAT_MESSAGE_TEXT'))
        self.assertEqual(receipt.actor_account_id, self.staff.pk)

    def test_idempotent_replay_skips_recheck_and_rule_outage_fails_closed(self):
        self.session_id()
        sent = self.boss_client.post('/api/chat/send/', {
            'content': '今晚一起打游戏吗', 'client_message_id': 'chat-replay-0001',
        }, format='json')
        self.assertEqual(sent.status_code, 200, sent.data)
        original_id = sent.data['data']['id']
        self.assertEqual(ContentComplianceReceipt.objects.count(), 1)

        rules = copy.deepcopy(list(BUILTIN_RULES_V1))
        rules[0]['terms'] = [*rules[0]['terms'], '今晚一起打游戏吗']
        normalized = normalize_rules(rules)
        snapshot = RuleSnapshot(2, tuple(normalized), rules_sha256(normalized), 'DATABASE')
        from unittest.mock import patch
        with patch('common.compliance.current_rules', return_value=snapshot):
            blocked = self.boss_client.post('/api/chat/send/', {
                'content': '今晚一起打游戏吗', 'client_message_id': 'chat-replay-0002',
            }, format='json')
            self.assertEqual(blocked.status_code, 400, blocked.data)
            replay = self.boss_client.post('/api/chat/send/', {
                'content': '今晚一起打游戏吗', 'client_message_id': 'chat-replay-0001',
            }, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.data['data']['id'], original_id)

        with patch('common.compliance.current_rules', side_effect=ComplianceUnavailable()):
            unavailable = self.boss_client.post('/api/chat/send/', {
                'content': '另一条新消息', 'client_message_id': 'chat-replay-0003',
            }, format='json')
            self.assertEqual(unavailable.status_code, 503, unavailable.data)
            self.assertEqual(unavailable.data.get('errorCode'), 'COMPLIANCE_RULES_UNAVAILABLE')
            replay = self.boss_client.post('/api/chat/send/', {
                'content': '今晚一起打游戏吗', 'client_message_id': 'chat-replay-0001',
            }, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(ChatMessage.objects.count(), 1)
        self.assertEqual(ContentComplianceReceipt.objects.count(), 1)

    def test_store_opt_out_skips_check_and_receipt(self):
        Store.objects.filter(slug='shenglang').update(content_compliance_enabled=False)
        response = self.boss_client.post('/api/chat/send/', {
            'content': '最终解释权归本店', 'client_message_id': 'chat-optout-0001',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(ChatMessage.objects.count(), 1)
        self.assertEqual(ContentComplianceReceipt.objects.count(), 0)
