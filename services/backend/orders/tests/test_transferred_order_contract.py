"""Real two-provider transfer fixture exercising PILOT_TRANSFERRED_ORDER_JSON."""
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.test import override_settings
from rest_framework.test import APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from engagement.models import ClubOperationConfig, RechargePackage
from orders.models import Order, OrderOriginalShareTransfer, OrderSegmentFinancialSnapshot
from orders.tests.factories import make_console_user, make_provider, make_service, make_user
from orders.tests.test_release_flow import screenshot
from support.models import SupportContactCard


@override_settings(
    ORIGINAL_ATTRIBUTION_ENABLED=True,
    SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    SEGMENT_STANDARD_TRANSFER_ENABLED=True,
    SEGMENT_REPORT_ENABLED=True,
    PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
    PRESTART_HANDOFF_ENABLED=True,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    REQUIRE_ORDER_EVIDENCE_IMAGES=True,
    REQUIRE_RECHARGE_PROOF=True,
    LEGACY_FORCE_AUTH_COMPAT=False,
    KOOK_ENABLED=False,
    WECOM_DISPATCH_ENABLED=False,
    CELERY_TASK_ALWAYS_EAGER=False,
    CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
)
class TransferredOrderContractTest(APITransactionTestCase):
    def setUp(self):
        media = tempfile.TemporaryDirectory(prefix='pilot-transferred-contract-')
        self.addCleanup(media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
        ClubOperationConfig.objects.get_or_create(pk=1)
        self.boss = make_user()
        self.staff = make_console_user(['order:view', 'order:dispatch', 'report:view', 'report:audit', 'wallet:recharge'])
        self.outgoing = make_provider(display_name='转出陪玩', deposit_mode='EARNINGS')
        self.retained = make_provider(display_name='留守陪玩', deposit_mode='EARNINGS')
        self.incoming = make_provider(display_name='转入陪玩', deposit_mode='EARNINGS')
        self.accounts = {}
        for user in (self.boss, self.staff, self.outgoing, self.retained, self.incoming):
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user, account)
            self.accounts[user.pk] = account
        self.staff.admin_membership.account = self.accounts[self.staff.pk]
        self.staff.admin_membership.save(update_fields=['account'])
        for user in (self.outgoing, self.retained, self.incoming):
            user.escort_profile.account = self.accounts[user.pk]
            user.escort_profile.save(update_fields=['account'])
        self.service = make_service(price=10000, billing_provider_count=2, fulfillment_provider_count=2, commission_rate=20)
        self.card = SupportContactCard.objects.create(
            name='负责客服',
            staff_account=self.accounts[self.staff.pk],
            wecom_corp_id='wwtest',
            wecom_service_url='https://work.weixin.qq.com/kfid/kf-test',
        )
        RechargePackage.objects.create(amount=20000, gift_amount=0, active=True)

    def login(self, user):
        token, _ = issue_account_tokens(self.accounts[user.pk])
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data.get('data')

    def test_transferred_provider_order_matches_frontend_contract(self):
        self.login(self.staff)
        self.ok(self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.accounts[self.boss.pk].pk,
            'amount': 20000,
            'gift_amount': 0,
            'trade_no': 'transferred-contract-recharge',
            'proof_image': screenshot(),
            'client_request_id': 'transferred-contract-recharge',
        }, format='multipart'))
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk,
            'provider_ids': [self.accounts[self.outgoing.pk].pk, self.accounts[self.retained.pk].pk],
            'support_contact_id': self.card.pk,
            'client_request_id': 'transferred-contract-order',
        }, format='json'))['id']
        for provider in (self.outgoing, self.retained):
            self.login(provider)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/', {
                'entry_image': screenshot(),
            }, format='multipart'))
        self.login(self.staff)
        self.ok(self.client.post(f'/api/admin/orders/{order_id}/transfer/', {
            'reason': '隔离转单契约验证',
            'transfers': [{
                'old_provider_id': self.accounts[self.outgoing.pk].pk,
                'new_provider_id': self.accounts[self.incoming.pk].pk,
                'split_type': 'PERCENT',
                'split_value': 0,
                'penalty_amount': 0,
                'original_share': {
                    'retained': 4000,
                    'transferred': 6000,
                    'agreement': '双方确认原价份额',
                },
            }],
        }, format='json'))
        transfer = OrderOriginalShareTransfer.objects.get(previous_segment__attribution__order_id=order_id)
        incoming_snapshot = OrderSegmentFinancialSnapshot.objects.get(segment=transfer.next_segment)
        self.assertEqual((incoming_snapshot.incoming_basis, incoming_snapshot.commission_rate), (6000, 20))
        self.assertEqual(Order.objects.get(pk=order_id).status, Order.Status.IN_SERVICE)
        self.login(self.outgoing)
        old_detail = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))
        self.assertTrue(old_detail['my_assignment_released'])
        self.assertFalse(old_detail['my_assignment_settled'])
        self.assertEqual(old_detail['settlement_mode'], 'REPORT_APPROVAL')
        self.assertEqual(old_detail['allowed_actions'], [])
        repo = Path(settings.BASE_DIR).parent.parent
        node = shutil.which('node')
        if not node or not (repo / 'fronted' / 'node_modules').exists():
            self.skipTest('Node runtime and fronted/node_modules are required for frontend contract verification')
        result = subprocess.run(
            [node, '--test', '--test-name-pattern=transferred provider sees',
             str(repo / 'scripts/fronted-order-contracts.test.mjs')],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding='utf-8',
            timeout=30,
            env={**os.environ, 'PILOT_TRANSFERRED_ORDER_JSON': json.dumps(old_detail, cls=DjangoJSONEncoder)},
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
