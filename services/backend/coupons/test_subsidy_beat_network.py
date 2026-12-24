"""Exercise the real scheduled retry against an isolated Redis and database."""
import os
import secrets
import socket
import subprocess
import sys
import time
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest import skipUnless

import redis
from django.conf import settings
from django.db import connection
from django.test import override_settings
from rest_framework.test import APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from coupons.benefits import grant_periodic
from coupons.models import UserCoupon
from coupons.test_coupon_availability_workflow import CouponAvailabilityWorkflowTest
from engagement.models import ConsumptionConfirmation, PointLedger, VipTier
from orders.models import Order, OrderPlatformSubsidyShare
from orders.tests.factories import make_boss_type, make_console_user, make_provider, make_service
from orders.tests.test_release_flow import screenshot
from wallet.models import SystemConfig, Transaction, Wallet, get_platform_wallet
from wallet.settlement_clocks import CONFIG_KEY


@skipUnless(os.environ.get('PILOT_SUBSIDY_BEAT_TEST') == '1', 'Requires isolated Redis and file database')
@override_settings(VIP_SAFE_BOX_SUBSIDY_ENABLED=True, VIP_SAFE_BOX_NEGOTIATION_ENABLED=True,
                   NEGOTIATION_PROPOSAL_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False)
class SubsidyBeatNetworkTest(APITransactionTestCase):
    setUp = CouponAvailabilityWorkflowTest.setUp
    client_for = staticmethod(CouponAvailabilityWorkflowTest.client_for)
    ok = CouponAvailabilityWorkflowTest.ok

    def test_scheduled_worker_retries_after_platform_topup(self):
        self._scheduled_retry(terminated=False)

    def test_scheduled_worker_pays_negotiated_termination_after_topup(self):
        self._scheduled_retry(terminated=True)

    def test_approved_report_waits_for_funds_then_scheduled_worker_settles(self):
        self._scheduled_retry(terminated=False, report_approval=True)

    def _scheduled_retry(self, *, terminated, report_approval=False):
        artifacts = TemporaryDirectory(prefix='pilot-subsidy-beat-')
        self.addCleanup(artifacts.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=artifacts.name))
        self.assertEqual(connection.settings_dict['NAME'], os.environ.get('PILOT_ASGI_NETWORK_TEST_DB'))
        SystemConfig.objects.update_or_create(key=CONFIG_KEY,
            defaults={'value': '{"aftersale_hours":0,"income_freeze_hours":0,"version":1}'})
        service = make_service(name='定时补贴安全箱', price=10000, benefit_kind='SAFEBOX_33',
                               platform='PC', commission_rate=20)
        tier = make_boss_type(name='定时补贴会员', discount_rate=90)
        VipTier.objects.create(boss_type=tier, level=6, recharge_threshold=0, season_discount=0, safe_box_service_ids=[service.pk])
        self.account.boss_type = tier
        self.account.save(update_fields=['boss_type'])
        grant_periodic(self.account)
        voucher = UserCoupon.objects.get(account=self.account, coupon__scope='SAFE_BOX')
        staff = make_console_user(['order:view', 'order:dispatch', 'order:refund', 'report:view', 'report:audit', 'wallet:adjust', 'support:edit'])
        staff_account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = staff_account
        staff.admin_membership.save(update_fields=['account'])
        provider = make_provider(display_name='定时补贴陪玩')
        account = get_or_create_account_for_legacy_user(provider)
        provider.escort_profile.account = account
        provider.escort_profile.deposit_paid = 40000
        provider.escort_profile.wechat_avatar_legacy_exempt = True
        provider.escort_profile.save(update_fields=['account', 'deposit_paid', 'wechat_avatar_legacy_exempt'])
        provider.escort_profile.service_items.add(service)
        order = self.ok(self.boss.post('/api/orders/create/', {
            'service_id': service.pk, 'user_coupon_id': voucher.pk,
            'provider_id': account.pk, 'client_request_id': 'vip-beat-retry',
        }, format='json'))
        self.assertEqual(Order.objects.get(pk=order['id']).provider_account_id, account.pk)
        player = self.client_for(account)
        self.ok(player.post(f"/api/orders/orders/{order['id']}/start/", {'entry_image': screenshot()}, format='multipart'))
        platform = get_platform_wallet()
        platform.balance = 7999
        platform.save(update_fields=['balance'])
        if terminated:
            operator = self.client_for(staff_account)
            case = self.ok(operator.post('/api/admin/aftersales/open-negotiation/', {
                'order_id': order['id'], 'reason': '客服核实已完成的安全箱陪玩服务',
                'client_request_id': 'qa-safe-case',
                'affected_provider_account_ids': [account.pk]}, format='json'))
            base = f"/api/admin/aftersales/{case['id']}/"
            terms = self.ok(operator.post(base + 'negotiation-proposal/', {
                'request_id': 'safe-terms', 'expected_version': 0, 'refund_units': 0,
                'provider_terms': [{'account_id': account.pk, 'retained_units': 8000}],
                'explanation': '已完成服务保留原预计补贴'}, format='json'))
            url = f"/api/orders/orders/{order['id']}/negotiation-proposal/"
            agree = {'proposal_id': terms['id'], 'accepted': True}
            self.ok(self.boss.post(url, agree, format='json'))
            self.ok(player.post(url, agree, format='json'))
            commit = {'proposal_id': terms['id'], 'client_request_id': 'safe-execute'}
            receipt = self.ok(operator.post(base + 'subsidy-negotiation-execution/', commit, format='json'))
            self.assertEqual(receipt,
                self.ok(operator.get(base + 'subsidy-negotiation-execution/', commit)))
        else:
            self.ok(player.post(f"/api/orders/orders/{order['id']}/complete/", {'completion_image': screenshot()}, format='multipart'))
        from engagement.confirmation import process_order
        from wallet.models import ProviderReport
        report = ProviderReport.objects.get(order_id=order['id'], provider_account=account)
        if terminated:
            self.ok(player.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'COMPLETION', 'image': screenshot()}, format='multipart'))
        self.ok(player.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        self.ok(player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        if report_approval:
            self.assertFalse(process_order(order['id']))
            self.assertFalse(Transaction.objects.filter(order_id=order['id'], tx_type='SUBSIDY_EXPENSE').exists())
        self.ok(self.client_for(staff_account).post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        current = Order.objects.get(pk=order['id'])
        self.assertEqual(current.status, 'COMPLETED')
        self.assertIsNone(current.settled_at)
        self.assertEqual(current.payment_status, 'PAID')
        self.assertEqual(current.amount, 0)
        self.assertFalse(current.refund_records.exists())
        self.assertFalse(process_order(order['id']))
        self.assertFalse(Transaction.objects.filter(order=current, tx_type='SUBSIDY_EXPENSE').exists())
        if terminated:
            self.assertFalse(UserCoupon.objects.filter(account=self.account, coupon__scope='SAFE_BOX', status='UNUSED').exists())

        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        password, token = secrets.token_hex(16), secrets.token_hex(10)
        name = 'pilot-subsidy-beat-' + token
        docker = ['wsl.exe', '-d', 'PILOT-Ubuntu-24.04', '-u', 'root', '--', 'docker']
        env = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'config.subsidy_beat_test_settings',
               'PILOT_RESERVATION_TEST_BROKER': f'redis://:{password}@127.0.0.1:{port}/0'}
        # Celery reads these environment variables ahead of Django settings.
        # Do not let the parent test process's in-memory transport override the
        # password-protected Redis shared by the two child processes.
        env.pop('CELERY_BROKER_URL', None)
        env.pop('CELERY_RESULT_BACKEND', None)
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        processes = []
        logs = []
        broker = redis.Redis(host='127.0.0.1', port=port, password=password, socket_timeout=.2)
        try:
            subprocess.run(docker + ['run', '-d', '--rm', '--name', name, '-p', f'127.0.0.1:{port}:6379',
                'redis:alpine', 'redis-server', '--save', '', '--appendonly', 'no', '--requirepass', password],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
            for _ in range(150):
                try:
                    if broker.ping():
                        break
                except redis.RedisError:
                    time.sleep(.1)
            else:
                self.fail('isolated Redis did not start')
            for index, command in enumerate(([sys.executable, '-m', 'celery', '-A', 'config', 'worker', '-P', 'solo', '-l', 'INFO'],
                            [sys.executable, '-m', 'celery', '-A', 'config', 'beat', '-l', 'INFO',
                             '--schedule', str(Path(artifacts.name) / ('schedule-' + token))])):
                log = open(Path(artifacts.name) / f'celery-{index}.log', 'w+', encoding='utf-8')
                logs.append(log)
                processes.append(subprocess.Popen(command, cwd=settings.BASE_DIR, env=env,
                    stdout=log, stderr=subprocess.STDOUT, creationflags=flags))
            self.ok(self.client_for(staff_account).post('/api/admin/wallets/platform-topup/', {
                'amount': 2001, 'reference': 'report-beat-offline-001',
                'client_request_id': 'report-beat-offline-001'}, format='json'))
            deadline = time.monotonic() + 100
            while time.monotonic() < deadline:
                if any(process.poll() is not None for process in processes):
                    self.fail('isolated worker or beat exited early')
                current.refresh_from_db()
                if current.settled_at:
                    break
                time.sleep(.25)
            else:
                self.fail('scheduled retry did not settle the order')
            platform.refresh_from_db()
            self.assertEqual(platform.balance, 2000)
            self.assertEqual(Wallet.objects.get(account=account).balance, 8000)
            self.assertIsNotNone(OrderPlatformSubsidyShare.objects.get(subsidy__order=current).paid_at)
            self.assertEqual(Transaction.objects.filter(order=current, tx_type='SUBSIDY_EXPENSE').count(), 1)
            self.assertIsNone(current.consumption_confirmed_at)
            self.assertFalse(ConsumptionConfirmation.objects.filter(order=current).exists())
            self.assertFalse(PointLedger.objects.filter(account=self.account).exists())
            if terminated:
                voucher.refresh_from_db()
                self.assertEqual(voucher.status, 'USED')
                self.assertEqual(current.payment_status, 'PAID')
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not UserCoupon.objects.filter(
                    account=self.account, coupon__scope='SAFE_BOX', status='UNUSED'
                ).exists():
                    time.sleep(0.1)
                self.assertEqual(UserCoupon.objects.filter(
                    account=self.account, coupon__scope='SAFE_BOX', status='UNUSED'
                ).count(), 1)
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
            for log in logs:
                log.close()
            try:
                broker.shutdown(nosave=True)
            except redis.RedisError:
                pass
            broker.close()
            subprocess.run(docker + ['stop', name], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=flags)


del CouponAvailabilityWorkflowTest
