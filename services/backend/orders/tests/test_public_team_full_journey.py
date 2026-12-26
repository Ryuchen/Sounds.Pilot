"""A purchased public team order from applications through actual settlement."""
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from engagement.tasks import confirm_due_consumption
from orders.models import Order, OrderApplication
from orders.tests.factories import make_console_user, make_provider, make_service, make_user
from orders.tests.test_release_flow import screenshot
from users.test_voice_recordings import audio_file
from wallet.models import ProviderReport, Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL')
class PublicTeamFullJourneyTest(APITransactionTestCase):
    def setUp(self):
        from engagement.services import config as membership_config
        membership_config()

    def test_team_application_to_confirmed_settlement(self):
        media = TemporaryDirectory(prefix='pilot-public-team-')
        self.addCleanup(media.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=media.name))
        boss = make_user()
        providers = [make_provider(display_name=name, deposit_mode='EARNINGS', deposit_paid=80000,
                                   pass_tier='BLACK', pass_expires_at=timezone.now() + timedelta(days=7))
                     for name in ('双陪申请人', '双陪队友', '另一组申请人', '另一组队友', '撤回申请人', '撤回队友')]
        staff = make_console_user(['order:view', 'report:view', 'report:audit', 'wallet:recharge'])
        accounts = {}
        for user in (boss, *providers, staff):
            account = get_or_create_account_for_legacy_user(user)
            link_legacy_relations(user, account)
            accounts[user.pk] = account
        staff.admin_membership.account = accounts[staff.pk]
        staff.admin_membership.save(update_fields=['account'])
        service = make_service(price=10000, billing_provider_count=2, fulfillment_provider_count=2, commission_rate=20)
        for user in providers:
            user.escort_profile.account = accounts[user.pk]
            user.escort_profile.save(update_fields=['account'])
            user.escort_profile.service_items.add(service)

        def auth(user):
            self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(accounts[user.pk])[0])

        def ok(response):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data.get('data')

        recordings = {}
        for provider in providers:
            auth(provider)
            uploaded = ok(self.client.post('/api/users/recordings/', {'audio': audio_file(),
                'title': '报名录音', 'client_request_id': uuid4().hex}, format='multipart'))
            recordings[provider.pk] = uploaded['id']

        auth(staff)
        ok(self.client.post('/api/admin/wallets/recharge/', {'account_id': accounts[boss.pk].pk,
            'amount': 50000, 'gift_amount': 0, 'trade_no': 'public-team-recharge', 'proof_image': screenshot(),
            'client_request_id': 'public-team-recharge'}, format='multipart'))
        wallet = Wallet.objects.get(account=accounts[boss.pk])
        auth(boss)
        data = ok(self.client.post('/api/orders/create/', {'service_id': service.pk,
            'dispatch_route': 'PUBLIC', 'dispatch_mode': 'BOSS_SELECT',
            'client_request_id': 'public-team-full-journey'}, format='json'))
        order = Order.objects.get(pk=data['id'])
        self.assertEqual((order.status, order.required_provider_count), ('PENDING', 2))
        auth(staff)
        self.assertEqual(ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['application_progress'],
                         {'total': 0, 'waiting_partner': 0})
        Order.objects.filter(pk=order.pk).update(pool_entered_at=timezone.now() - timedelta(hours=1))

        auth(providers[0])
        ok(self.client.post(f'/api/orders/orders/{order.pk}/grab/', {'team_size': 2,
            'partner_id': accounts[providers[1].pk].pk, 'recording_id': recordings[providers[0].pk]}, format='json'))
        application = OrderApplication.objects.get(order=order, applicant=accounts[providers[0].pk])
        auth(boss)
        candidate = ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['applications'][0]
        self.assertFalse(candidate['ready'])
        auth(staff)
        self.assertEqual(ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['application_progress'],
                         {'total': 1, 'waiting_partner': 1})
        for applicant, partner in ((providers[2], providers[3]), (providers[4], providers[5])):
            auth(applicant)
            ok(self.client.post(f'/api/orders/orders/{order.pk}/grab/', {'team_size': 2,
                'partner_id': accounts[partner.pk].pk, 'recording_id': recordings[applicant.pk]}, format='json'))
        other = OrderApplication.objects.get(order=order, applicant=accounts[providers[2].pk])
        withdrawn = OrderApplication.objects.get(order=order, applicant=accounts[providers[4].pk])
        auth(providers[3])
        ok(self.client.post(f'/api/orders/orders/{order.pk}/applications/{other.pk}/action/',
                            {'action': 'CONFIRM_TEAM', 'recording_id': recordings[providers[3].pk]}, format='json'))
        auth(staff)
        self.assertEqual(ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['application_progress'],
                         {'total': 3, 'waiting_partner': 2})
        auth(providers[4])
        ok(self.client.post(f'/api/orders/orders/{order.pk}/applications/{withdrawn.pk}/action/',
                            {'action': 'WITHDRAW'}, format='json'))
        auth(staff)
        self.assertEqual(ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['application_progress'],
                         {'total': 2, 'waiting_partner': 1})
        auth(providers[1])
        ok(self.client.post(f'/api/orders/orders/{order.pk}/applications/{application.pk}/action/',
                            {'action': 'CONFIRM_TEAM', 'recording_id': recordings[providers[1].pk]}, format='json'))
        auth(boss)
        candidate = ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['applications'][0]
        self.assertTrue(candidate['ready'])
        auth(staff)
        self.assertEqual(ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['application_progress'],
                         {'total': 2, 'waiting_partner': 0})
        auth(boss)
        ok(self.client.post(f'/api/orders/orders/{order.pk}/applications/{application.pk}/select/', {}, format='json'))
        order.refresh_from_db()
        self.assertEqual(order.status, 'GRABBED')
        auth(staff)
        self.assertIsNone(ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['application_progress'])
        shares = {row.provider_account_id: row for row in order.providers.filter(released_at__isnull=True)}
        self.assertEqual(set(shares), {accounts[p.pk].pk for p in providers[:2]})
        other.refresh_from_db(); withdrawn.refresh_from_db()
        self.assertEqual((other.status, withdrawn.status), ('NOT_SELECTED', 'WITHDRAWN'))
        for user in providers[2:4]:
            auth(user)
            result = ok(self.client.get(f'/api/orders/orders/{order.pk}/applications/{other.pk}/mine/'))
            self.assertEqual(result['application']['status'], 'NOT_SELECTED')
            self.assertIn('已选择其他陪玩', result['closed_reason'])
            notices = ok(self.client.get('/api/messages/'))['messages']
            self.assertTrue(any(row['title'] == '报名结果已更新' and row['related_order_id'] == order.pk for row in notices))
        auth(providers[4])
        result = ok(self.client.get(f'/api/orders/orders/{order.pk}/applications/{withdrawn.pk}/mine/'))
        self.assertEqual(result['application']['status'], 'WITHDRAWN')
        self.assertEqual(sum(row.settlement_base for row in shares.values()), order.amount)

        for user in providers[:2]:
            auth(user)
            detail = ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertEqual(detail['status'], 'GRABBED')
            ok(self.client.post(f'/api/orders/orders/{order.pk}/start/', {'entry_image': screenshot()}, format='multipart'))
        for user in providers[:2]:
            auth(user)
            ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {'completion_image': screenshot()}, format='multipart'))
        order.refresh_from_db()
        self.assertEqual(order.status, 'COMPLETED')
        self.assertIsNone(order.settled_at)
        reports = []
        for user in providers[:2]:
            auth(user)
            report = ok(self.client.post('/api/wallet/reports/', {'order_id': order.pk}, format='json'))
            self.assertEqual(report['amount'], shares[accounts[user.pk].pk].settlement_base)
            ok(self.client.post(f"/api/wallet/reports/{report['id']}/images/", {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
            reports.append(report)
        completed = timezone.now() - timedelta(hours=74)
        first_submitted = completed + timedelta(minutes=10)
        Order.objects.filter(pk=order.pk).update(created_at=completed - timedelta(hours=1), completed_at=completed)
        with patch('django.utils.timezone.now', return_value=first_submitted):
            auth(providers[0])
            ok(self.client.post(f"/api/wallet/reports/{reports[0]['id']}/submit/"))
            auth(staff)
            ok(self.client.post(f"/api/admin/reports/{reports[0]['id']}/approve/"))
        with patch('django.utils.timezone.now', return_value=first_submitted + timedelta(minutes=10)):
            auth(providers[1])
            ok(self.client.post(f"/api/wallet/reports/{reports[1]['id']}/submit/"))
            auth(staff)
            self.assertEqual(ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['status'], 'COMPLETED')
            ok(self.client.post(f"/api/admin/reports/{reports[1]['id']}/approve/"))
        with patch('django.utils.timezone.now', return_value=completed + timedelta(hours=72, minutes=11)):
            self.assertEqual(confirm_due_consumption(), 0)
            order.refresh_from_db()
            settled = dict(order.providers.values_list('provider_account_id', 'settled_at'))
            self.assertIsNotNone(settled[accounts[providers[0].pk].pk])
            self.assertIsNone(settled[accounts[providers[1].pk].pk])
            self.assertIsNone(order.settled_at)
            self.assertIsNone(order.consumption_confirmed_at)
        with patch('django.utils.timezone.now', return_value=completed + timedelta(hours=72, minutes=30)):
            self.assertEqual(confirm_due_consumption(), 1)
            self.assertEqual(confirm_due_consumption(), 0)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertIsNotNone(order.consumption_confirmed_at)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, 50000 - order.amount)
        self.assertEqual(Transaction.objects.filter(order=order, tx_type='PAY').count(), 1)
        for user in providers[:2]:
            share = shares[accounts[user.pk].pk]
            self.assertEqual(Wallet.objects.get(account=accounts[user.pk]).balance, share.provider_income)
            self.assertEqual(Transaction.objects.filter(order=order, wallet__account=accounts[user.pk], tx_type='INCOME').count(), 1)
            auth(user)
            detail = ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            self.assertEqual(detail['settlement_status'], 'SETTLED')
            self.assertIsNotNone(detail['consumption_confirmed_at'])
        auth(boss)
        self.assertEqual(ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['settlement_status'], 'SETTLED')
        auth(staff)
        self.assertEqual(ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['settlement_status'], 'SETTLED')
        self.assertFalse(Transaction.objects.filter(order=order, wallet__account__in=[accounts[p.pk] for p in providers[2:]], tx_type='INCOME').exists())
