from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4
from django.db import close_old_connections, connections
from django.test import override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APITransactionTestCase, APIClient
from rest_framework.exceptions import ValidationError
from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from console.models import AdminMembership
from orders.models import ExperienceUse, Order
from orders.tests.factories import make_console_user
from orders.tests.test_release_flow import screenshot
from coupons.models import UserCoupon
from coupons.claims import claim
from coupons.benefits import grant_periodic
from . import test_benefit_automation as fixtures
from .models import ConsumptionConfirmation, MemberBenefitGrant
from .confirmation import process_order
from wallet.models import ProviderReport
from .services import config


@skipUnlessDBFeature('has_select_for_update')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, GRAB_SINGLE_WINDOW_ENABLED=True,
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True)
class BenefitConcurrencyTest(APITransactionTestCase):
    setUp = fixtures.BenefitAutomationTest.setUp
    service = fixtures.BenefitAutomationTest.service
    coupon = fixtures.BenefitAutomationTest.coupon
    tiers = fixtures.BenefitAutomationTest.tiers
    completed = fixtures.BenefitAutomationTest.completed

    def race(self, callback):
        config()
        barrier = Barrier(2)
        def work(index):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return callback(index)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(work, range(2), timeout=30))

    def paid_race(self, services):
        token,_ = issue_account_tokens(self.account)
        def buy(index):
            client=APIClient(); client.credentials(HTTP_AUTHORIZATION='Bearer '+token)
            return client.post('/api/orders/create/', {'service_id':services[index].pk,
                'client_request_id':f'concurrent-paid-{index}'}, format='json').data['code']
        with patch('orders.views._schedule_auto_cancel'), patch('orders.views.notify_order_update'), patch('orders.views.enqueue_kook_dispatch'), patch('orders.views.enqueue_wecom_dispatch'):
            result = self.race(buy)
        self.assertEqual(sorted(result),[0,400])
        self.assertEqual(ExperienceUse.objects.count(),1)
        self.assertEqual(Order.objects.count(),1)
        self.wallet.refresh_from_db(); self.assertEqual(self.wallet.balance,5000000-18800)

    def test_same_platform_daily_different_service_cannot_double_pay(self):
        self.paid_race([self.service('DAILY'),self.service('DAILY')])

    def test_new_first_cross_platforms_shares_one_qualification(self):
        self.paid_race([self.service('NEW_FIRST','PC'),self.service('NEW_FIRST','MOBILE')])

    def test_cloned_daily_templates_claim_once(self):
        service=self.service('DAILY_VALUE'); coupons=[self.coupon(service,'DAILY_VALUE') for _ in range(2)]
        def take(index):
            try:
                claim(ClubAccount.objects.get(pk=self.account.pk), self.boss, coupons[index].pk)
                return True
            except ValidationError:
                return False
        self.assertEqual(sorted(self.race(take)),[False,True])
        self.assertEqual(UserCoupon.objects.count(),1)

    def paid_completed(self, amount=300000):
        if not hasattr(self, '_reviewer'):
            reviewer = make_console_user(['report:audit', 'report:view', 'order:view', 'wallet:recharge'])
            account = get_or_create_account_for_legacy_user(reviewer)
            link_legacy_relations(reviewer, account)
            AdminMembership.objects.filter(user=reviewer).update(account=account)
            self._reviewer = account
        if not hasattr(self, '_media'):
            self._media = TemporaryDirectory(prefix='benefit-concurrency-')
            self.addCleanup(self._media.cleanup)
            override = override_settings(MEDIA_ROOT=self._media.name)
            override.enable()
            self.addCleanup(override.disable)
        profile = self.provider.escort_profile
        if profile.deposit_mode != 'EARNINGS':
            profile.deposit_mode = 'EARNINGS'
            profile.save(update_fields=['deposit_mode'])
        service = self.service(price=amount)
        boss = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.account)[0])
        created = boss.post('/api/orders/create/', {'service_id': service.pk,
            'provider_id': self.provider_account.pk,
            'client_request_id': 'benefit-paid-' + uuid4().hex}, format='json')
        self.assertEqual(created.data.get('code'), 0, created.data)
        order_id = created.data['data']['id']
        provider = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider_account)[0])
        started = provider.post(f'/api/orders/orders/{order_id}/start/',
            {'entry_image': screenshot()}, format='multipart')
        self.assertEqual(started.data.get('code'), 0, started.data)
        completed = provider.post(f'/api/orders/orders/{order_id}/complete/',
            {'completion_image': screenshot()}, format='multipart')
        self.assertEqual(completed.data.get('code'), 0, completed.data)
        report = ProviderReport.objects.get(order_id=order_id, provider=self.provider)
        uploaded = provider.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': screenshot()}, format='multipart')
        self.assertEqual(uploaded.data.get('code'), 0, uploaded.data)
        submitted = provider.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json')
        self.assertEqual(submitted.data.get('code'), 0, submitted.data)
        reviewer = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self._reviewer)[0])
        approved = reviewer.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json')
        self.assertEqual(approved.data.get('code'), 0, approved.data)
        return Order.objects.get(pk=order_id)

    def test_two_mature_orders_cross_threshold_grant_once(self):
        self.tiers(); orders=[self.paid_completed(amount=150000) for _ in range(2)]
        mature = timezone.now() + timedelta(hours=73)
        with patch('engagement.tasks.enqueue_broadcast'), patch('django.utils.timezone.now', return_value=mature):
            self.assertEqual(self.race(lambda i:process_order(orders[i].pk)),[True,True])
        self.account.refresh_from_db(); self.assertEqual(self.account.boss_type.vip_config.level,1)
        self.assertEqual(ConsumptionConfirmation.objects.count(),2)
        self.assertEqual(MemberBenefitGrant.objects.count(),1)
        self.assertEqual(UserCoupon.objects.filter(coupon__scope='COMPANION').count(),2)

    def test_same_mature_order_retry_is_idempotent(self):
        self.tiers(); order=self.paid_completed()
        mature = timezone.now() + timedelta(hours=73)
        with patch('engagement.tasks.enqueue_broadcast'), patch('django.utils.timezone.now', return_value=mature):
            self.assertEqual(sorted(self.race(lambda _:process_order(order.pk))),[False,True])
        self.assertEqual(ConsumptionConfirmation.objects.count(),1)
        self.assertEqual(UserCoupon.objects.filter(coupon__scope='SAFE_BOX').count(),1)

    def test_vip6_parallel_grants_keep_one_safety_allowance(self):
        tiers=self.tiers(); tiers[5].monthly_coupon_count=10; tiers[5].save(update_fields=['monthly_coupon_count']); self.account.boss_type=tiers[5].boss_type; self.account.save()
        self.race(lambda _:grant_periodic(ClubAccount.objects.get(pk=self.account.pk)))
        self.assertEqual(UserCoupon.objects.filter(coupon__scope='SAFE_BOX',status='UNUSED').count(),1)
        self.assertEqual(UserCoupon.objects.filter(coupon__grant_key__startswith='vip-month:').count(),10)
