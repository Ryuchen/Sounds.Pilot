"""Real paid orders remain recoverable when the client loses an action response."""
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone
from PIL import Image
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from engagement.models import ClubOperationConfig, PointFundingLot
from orders.models import Order, OrderApplication
from orders.tests.factories import make_provider, make_service, make_user, make_wallet
from users.test_voice_recordings import audio_file
from wallet.models import ProviderReport, Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_TEAM_WINDOW_ENABLED=True,
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
                   PRESTART_SCOPE_SNAPSHOT_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True)
class ProviderFlowResponseLostTest(LiveServerTestCase):
    def setUp(self):
        from console.grab_config import save_grab_window
        from engagement.services import config as membership_config
        from orders.grab_config import current_rules
        from orders.capacity import current_capacity_rules
        from console.capacity_config import save_capacity
        membership_config()
        save_grab_window(1, current_rules()['version'], lambda *args: None)
        save_capacity(3, current_capacity_rules()['version'], lambda *args: None)
        from wallet.models import SystemConfig
        for tier in ('BLACK', 'GOLD', 'SILVER', 'BRONZE', 'NONE'):
            SystemConfig.objects.update_or_create(key='provider_pass_delay_seconds_' + tier, defaults={'value': '0'})
        # SQLite 无法获取生产 MySQL 生命周期行锁；保留真实抢单登记与落库。
        self.enterContext(patch('club_accounts.provider_lifecycle.lock_provider_operations'))

    def test_team_withdrawal_response_loss_is_readable_to_both_members(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required for the provider page')
        boss = make_user()
        boss_account = get_or_create_account_for_legacy_user(boss)
        link_legacy_relations(boss, boss_account)
        wallet = make_wallet(boss, balance=50000)
        wallet.account = boss_account
        wallet.save(update_fields=['account'])
        PointFundingLot.objects.get_or_create(account=boss_account, source_key='lost-flow-principal',
            defaults={'kind': PointFundingLot.Kind.PREPAID, 'remaining': 50000})
        service = make_service(price=10000, billing_provider_count=2, fulfillment_provider_count=2)
        accounts = []
        for _ in range(3):
            provider = make_provider(deposit_mode='EARNINGS', pass_tier='BLACK',
                                     pass_expires_at=timezone.now() + timedelta(days=1))
            account = get_or_create_account_for_legacy_user(provider)
            link_legacy_relations(provider, account)
            provider.escort_profile.account = account
            provider.escort_profile.save(update_fields=['account'])
            provider.escort_profile.service_items.add(service)
            accounts.append(account)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        response = client.post('/api/orders/create/', {'service_id': service.pk, 'dispatch_route': 'PUBLIC',
            'dispatch_mode': 'BOSS_SELECT', 'client_request_id': 'lost-team-withdraw'}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        Order.objects.filter(pk=order.pk).update(pool_entered_at=timezone.now() - timedelta(hours=1))
        recordings = []
        for account in accounts[:2]:
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            uploaded = client.post('/api/users/recordings/', {'audio': audio_file(), 'title': '报名录音',
                'client_request_id': uuid4().hex}, format='multipart')
            self.assertEqual(uploaded.data['code'], 0, uploaded.data)
            recordings.append(uploaded.data['data']['id'])
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(accounts[0])[0])
        response = client.post(f'/api/orders/orders/{order.pk}/grab/', {
            'team_size': 2, 'partner_id': accounts[1].pk, 'recording_id': recordings[0],
        }, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        invitation = OrderApplication.objects.get(order=order, applicant=accounts[0], partner=accounts[1])
        repo = Path(settings.BASE_DIR).parent.parent
        env = {**os.environ, 'PILOT_TEAM_DETAIL_WITHDRAW_LOST_HTTP': json.dumps({
            'base': self.live_server_url, 'partnerToken': issue_account_tokens(accounts[1])[0],
            'orderId': order.pk, 'applicationId': invitation.pk,
        })}
        result = subprocess.run([node, '--test', str(repo / 'scripts/fronted-application-contracts.test.mjs')],
                                env=env, cwd=repo, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'WITHDRAWN')
        path = f'/api/orders/orders/{order.pk}/applications/{invitation.pk}/mine/'
        for account in accounts[:2]:
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            detail = client.get(path)
            self.assertEqual(detail.data['data']['closed_reason'], '报名已撤回。')
            self.assertFalse(detail.data['data']['can_confirm'])
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(accounts[2])[0])
        self.assertEqual(client.get(path).status_code, 404)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        self.assertFalse(client.get(f'/api/orders/orders/{order.pk}/').data['data']['applications'])
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(accounts[0])[0])
        self.assertEqual(client.post(f'/api/orders/orders/{order.pk}/grab/', {
            'team_size': 2, 'partner_id': accounts[1].pk, 'recording_id': recordings[0],
        }, format='json').data['code'], 0)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'WITHDRAWN')
        current = OrderApplication.objects.get(order=order, applicant=accounts[0], status='PENDING')
        self.assertNotEqual(current.pk, invitation.pk)
        self.assertFalse(current.partner_confirmed)

    def test_team_application_and_confirmation_response_loss(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required for the provider page')
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        override = override_settings(MEDIA_ROOT=media.name)
        override.enable()
        self.addCleanup(override.disable)
        boss = make_user()
        boss_account = get_or_create_account_for_legacy_user(boss)
        link_legacy_relations(boss, boss_account)
        wallet = make_wallet(boss, balance=50000)
        wallet.account = boss_account
        wallet.save(update_fields=['account'])
        ClubOperationConfig.objects.get_or_create(pk=1)
        PointFundingLot.objects.create(account=boss_account, source_key='lost-team-application-prepaid',
            kind=PointFundingLot.Kind.PREPAID, remaining=wallet.balance)
        service = make_service(price=10000, billing_provider_count=2, fulfillment_provider_count=2)
        accounts = []
        for name in ('隔离申请人', '隔离队友'):
            provider = make_provider(display_name=name, deposit_mode='EARNINGS', pass_tier='BLACK',
                                     pass_expires_at=timezone.now() + timedelta(days=1))
            account = get_or_create_account_for_legacy_user(provider)
            link_legacy_relations(provider, account)
            provider.escort_profile.account = account
            provider.escort_profile.save(update_fields=['account'])
            provider.escort_profile.service_items.add(service)
            accounts.append(account)
        client = APIClient()
        recordings = []
        for account in accounts:
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            uploaded = client.post('/api/users/recordings/', {'audio': audio_file(), 'title': '报名录音',
                'client_request_id': uuid4().hex}, format='multipart')
            self.assertEqual(uploaded.data['code'], 0, uploaded.data)
            recordings.append(uploaded.data['data']['id'])
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        response = client.post('/api/orders/create/', {'service_id': service.pk, 'dispatch_route': 'PUBLIC',
            'dispatch_mode': 'BOSS_SELECT', 'client_request_id': 'lost-team-application'}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        Order.objects.filter(pk=order.pk).update(pool_entered_at=timezone.now() - timedelta(hours=1))
        repo = Path(settings.BASE_DIR).parent.parent
        env = {**os.environ, 'PILOT_TEAM_APPLICATION_LOST_HTTP': json.dumps({
            'base': self.live_server_url, 'providerToken': issue_account_tokens(accounts[0])[0],
            'partnerToken': issue_account_tokens(accounts[1])[0], 'bossToken': issue_account_tokens(boss_account)[0],
            'partnerName': '隔离队友', 'orderId': order.pk,
            'recordingId': recordings[0], 'partnerRecordingId': recordings[1],
        }, ensure_ascii=False)}
        result = subprocess.run([node, '--test', str(repo / 'scripts/fronted-order-contracts.test.mjs')],
                                env=env, cwd=repo, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        order.refresh_from_db()
        self.assertEqual(order.status, 'GRABBED')
        application = OrderApplication.objects.get(order=order, applicant=accounts[0], partner=accounts[1])
        self.assertTrue(application.partner_confirmed)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='PAY').count(), 1)
        self.assertEqual(Wallet.objects.get(pk=wallet.pk).balance, 50000 - order.amount)
        # A second real team application exercises the invitation-detail entry point.
        response = client.post('/api/orders/create/', {'service_id': service.pk, 'dispatch_route': 'PUBLIC',
            'dispatch_mode': 'BOSS_SELECT', 'client_request_id': 'lost-team-detail'}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        other = Order.objects.get(pk=response.data['data']['id'])
        Order.objects.filter(pk=other.pk).update(pool_entered_at=timezone.now() - timedelta(hours=1))
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(accounts[0])[0])
        response = client.post(f'/api/orders/orders/{other.pk}/grab/', {
            'team_size': 2, 'partner_id': accounts[1].pk, 'recording_id': recordings[0],
        }, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        invitation = OrderApplication.objects.get(order=other, applicant=accounts[0], partner=accounts[1])
        env = {**os.environ, 'PILOT_TEAM_DETAIL_LOST_HTTP': json.dumps({
            'base': self.live_server_url, 'partnerToken': issue_account_tokens(accounts[1])[0],
            'orderId': other.pk, 'applicationId': invitation.pk, 'recordingId': recordings[1],
        })}
        result = subprocess.run([node, '--test', str(repo / 'scripts/fronted-application-contracts.test.mjs')],
                                env=env, cwd=repo, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        invitation.refresh_from_db()
        self.assertTrue(invitation.partner_confirmed)
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        detail = client.get(f'/api/orders/orders/{other.pk}/')
        self.assertTrue(detail.data['data']['applications'][0]['ready'])
        selected = client.post(f'/api/orders/orders/{other.pk}/applications/{invitation.pk}/select/', {}, format='json')
        self.assertEqual(selected.data['code'], 0, selected.data)
        self.assertEqual(selected.data['data']['status'], 'GRABBED')

    def test_team_partial_evidence_response_loss(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required for the provider page')
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        override = override_settings(MEDIA_ROOT=media.name)
        override.enable()
        self.addCleanup(override.disable)
        boss = make_user()
        boss_account = get_or_create_account_for_legacy_user(boss)
        link_legacy_relations(boss, boss_account)
        wallet = make_wallet(boss, balance=50000)
        wallet.account = boss_account
        wallet.save(update_fields=['account'])
        PointFundingLot.objects.get_or_create(account=boss_account, source_key='lost-flow-principal',
            defaults={'kind': PointFundingLot.Kind.PREPAID, 'remaining': 50000})
        service = make_service(price=10000, billing_provider_count=2, fulfillment_provider_count=2)
        accounts = []
        for _ in range(2):
            provider = make_provider(deposit_mode='EARNINGS')
            account = get_or_create_account_for_legacy_user(provider)
            link_legacy_relations(provider, account)
            provider.escort_profile.account = account
            provider.escort_profile.save(update_fields=['account'])
            provider.escort_profile.service_items.add(service)
            accounts.append(account)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        response = client.post('/api/orders/create/', {'service_id': service.pk,
            'provider_ids': [account.pk for account in accounts], 'client_request_id': 'team-response-loss'}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        order = Order.objects.get(pk=response.data['data']['id'])
        self.assertEqual((order.status, order.escort_mode), ('GRABBED', 'DOUBLE'))
        image = BytesIO()
        Image.new('RGB', (2, 2), 'white').save(image, format='PNG')
        repo = Path(settings.BASE_DIR).parent.parent
        env = {**os.environ, 'PILOT_PROVIDER_TEAM_LOST_HTTP': json.dumps({
            'base': self.live_server_url, 'providerToken': issue_account_tokens(accounts[0])[0],
            'teammateToken': issue_account_tokens(accounts[1])[0], 'orderId': order.pk,
            'orderNo': order.order_no, 'image': base64.b64encode(image.getvalue()).decode(),
        })}
        result = subprocess.run([node, '--test', str(repo / 'scripts/fronted-order-contracts.test.mjs')],
                                env=env, cwd=repo, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        order.refresh_from_db()
        self.assertEqual(order.status, 'COMPLETED')
        reports = list(ProviderReport.objects.filter(order=order))
        self.assertEqual(len(reports), 2)
        self.assertTrue(all(report.entry_image and report.completion_image for report in reports))
        self.assertIsNone(order.settled_at)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='PAY').count(), 1)
        self.assertEqual(Transaction.objects.get(order=order, tx_type='PAY').amount, -order.amount)
        self.assertEqual(Wallet.objects.get(pk=wallet.pk).balance, 50000 - order.amount)

    def test_application_start_and_completion_response_loss(self):
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required for the provider page')
        media = tempfile.TemporaryDirectory()
        self.addCleanup(media.cleanup)
        override = override_settings(MEDIA_ROOT=media.name)
        override.enable()
        self.addCleanup(override.disable)
        boss = make_user()
        boss_account = get_or_create_account_for_legacy_user(boss)
        link_legacy_relations(boss, boss_account)
        wallet = make_wallet(boss, balance=50000)
        wallet.account = boss_account
        wallet.save(update_fields=['account'])
        PointFundingLot.objects.get_or_create(account=boss_account, source_key='lost-flow-principal',
            defaults={'kind': PointFundingLot.Kind.PREPAID, 'remaining': 50000})
        provider = make_provider(deposit_mode='EARNINGS')
        provider_account = get_or_create_account_for_legacy_user(provider)
        link_legacy_relations(provider, provider_account)
        provider_account.openid = 'lost-flow-provider'
        provider_account.is_openid_bound = True
        provider_account.save(update_fields=['openid', 'is_openid_bound'])
        provider.escort_profile.account = provider_account
        provider.escort_profile.wechat_avatar_verified_at = timezone.now()
        provider.escort_profile.save(update_fields=['account', 'wechat_avatar_verified_at'])
        service = make_service(price=10000, billing_provider_count=1)
        provider.escort_profile.service_items.add(service)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(boss_account)[0])
        def create(mode):
            response = client.post('/api/orders/create/', {'service_id': service.pk, 'dispatch_route': 'PUBLIC',
                'dispatch_mode': mode, 'client_request_id': 'lost-flow-' + mode}, format='json')
            self.assertEqual(response.data['code'], 0, response.data)
            order = Order.objects.get(pk=response.data['data']['id'])
            Order.objects.filter(pk=order.pk).update(pool_entered_at=timezone.now() - timedelta(hours=1))
            return order
        application = create('BOSS_SELECT')
        service_order = create('AUTO_GRAB')
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(provider_account)[0])
        response = client.post(f'/api/orders/orders/{service_order.pk}/grab/', {}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        time.sleep(1.05)
        from orders.grab_single_flow import resolve
        self.assertEqual(resolve(service_order.pk), 'ASSIGNED')
        service_order.refresh_from_db()
        self.assertEqual((service_order.status, service_order.provider_account_id),
                         ('GRABBED', provider_account.pk))
        image = BytesIO()
        Image.new('RGB', (2, 2), 'white').save(image, format='PNG')
        repo = Path(settings.BASE_DIR).parent.parent
        env = {**os.environ, 'PILOT_PROVIDER_FLOW_LOST_HTTP': json.dumps({
            'base': self.live_server_url, 'providerToken': issue_account_tokens(provider_account)[0],
            'serviceNo': service_order.order_no, 'image': base64.b64encode(image.getvalue()).decode(),
        })}
        from uuid import uuid4
        from users.test_voice_recordings import audio_file
        uploaded = client.post('/api/users/recordings/', {
            'audio': audio_file(), 'title': '报名录音', 'client_request_id': uuid4().hex,
        }, format='multipart')
        self.assertEqual(uploaded.data['code'], 0, uploaded.data)
        env_data = json.loads(env['PILOT_PROVIDER_FLOW_LOST_HTTP'])
        env_data['recordingId'] = uploaded.data['data']['id']
        env['PILOT_PROVIDER_FLOW_LOST_HTTP'] = json.dumps(env_data)
        result = subprocess.run([node, '--test', str(repo / 'scripts/fronted-order-contracts.test.mjs')],
                                env=env, cwd=repo, capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        service_order.refresh_from_db()
        application.refresh_from_db()
        self.assertEqual(application.status, 'PENDING')
        self.assertEqual(OrderApplication.objects.filter(order=application, applicant=provider_account, status='PENDING').count(), 1)
        self.assertEqual(service_order.status, 'COMPLETED')
        report = ProviderReport.objects.get(order=service_order, provider_account=provider_account)
        self.assertTrue(report.entry_image and report.completion_image)
        self.assertIsNone(service_order.settled_at)
        self.assertEqual(Transaction.objects.filter(order__in=[application, service_order], tx_type='PAY').count(), 2)
        self.assertEqual(Wallet.objects.get(pk=wallet.pk).balance, 30000)
