"""Report entry follows real dispatch and transfer state for each participant."""
from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_provider, make_service, make_user, make_wallet
from orders.models import Order
from orders.tests.test_release_flow import screenshot
from users.models import EscortProfile
from wallet.models import ProviderReport


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_TEAM_WINDOW_ENABLED=True,
                   GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
                   ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                   SEGMENT_STANDARD_TRANSFER_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True)
class ReportEntryRealWorkflowTest(APITestCase):
    def setUp(self):
        from console.grab_config import save_grab_window
        from engagement.services import config as membership_config
        from orders.grab_config import current_rules
        membership_config()
        save_grab_window(30, current_rules()['version'], lambda *args: None)
        self.boss = make_user()
        self.staff = make_console_user(['order:view', 'order:dispatch', 'order:settle', 'report:view', 'report:audit'])
        self.boss_account = get_or_create_account_for_legacy_user(self.boss)
        self.staff_account = get_or_create_account_for_legacy_user(self.staff)
        self.staff.admin_membership.account = self.staff_account
        self.staff.admin_membership.save(update_fields=['account'])
        self.service = make_service(price=10000, billing_provider_count=1, commission_rate=20)
        make_wallet(self.boss, balance=100000)
        from engagement.models import PointFundingLot
        PointFundingLot.objects.create(account=self.boss_account, source_key='report-entry-prepaid',
                                       kind='PREPAID', remaining=100000)

    def login(self, account):
        token, _ = issue_account_tokens(account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)

    def selected_order(self, account):
        self.login(self.boss_account)
        created = self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_ids': [account.pk],
            'dispatch_mode': 'BOSS_SELECT', 'client_request_id': str(uuid4()),
        }, format='json')
        self.assertEqual(created.data['code'], 0, created.data)
        return created

    def entry(self, order_id):
        result = self.client.get('/api/orders/orders/')
        self.assertEqual(result.data['code'], 0, result.data)
        entry = next(item['report_entry'] for item in result.data['data'] if item['id'] == order_id)
        detail = self.client.get(f'/api/orders/orders/{order_id}/')
        self.assertEqual(detail.data['code'], 0, detail.data)
        self.assertEqual(detail.data['data']['report_entry'], entry)
        return entry

    def test_legacy_single_provider_can_create_report_from_owned_order(self):
        provider = make_provider(deposit_paid=40000)
        account = get_or_create_account_for_legacy_user(provider)
        EscortProfile.objects.filter(user=provider).update(account=account)
        created = self.selected_order(account)
        order_id = created.data['data']['id']
        # Existing rows created before account backfill retain their legacy IDs.
        Order.objects.filter(pk=order_id).update(provider_account=None)
        Order.objects.get(pk=order_id).providers.update(provider_account=None)
        self.login(account)
        self.assertEqual(self.entry(order_id), {'available': True, 'reason': ''})
        result = self.client.post('/api/wallet/reports/', {'order_id': order_id}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.assertEqual(result.data['data']['order_id'], order_id)
        report_id = result.data['data']['id']
        started = self.client.post(f'/api/orders/orders/{order_id}/start/', {'entry_image': screenshot()}, format='multipart')
        self.assertEqual(started.data['code'], 0, started.data)
        completed = self.client.post(f'/api/orders/orders/{order_id}/complete/', {'completion_image': screenshot()}, format='multipart')
        self.assertEqual(completed.data['code'], 0, completed.data)
        uploaded = self.client.post(f'/api/wallet/reports/{report_id}/images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart')
        self.assertEqual(uploaded.data['code'], 0, uploaded.data)
        submitted = self.client.post(f'/api/wallet/reports/{report_id}/submit/', {}, format='json')
        self.assertEqual(submitted.data['code'], 0, submitted.data)
        self.login(self.staff_account)
        approved = self.client.post(f'/api/admin/reports/{report_id}/approve/', {}, format='json')
        self.assertEqual(approved.data['code'], 0, approved.data)

    def test_explicit_assignment_account_cannot_be_overridden_by_legacy_user(self):
        provider, stale = make_provider(deposit_paid=40000), make_provider(deposit_paid=40000)
        account, stale_account = (get_or_create_account_for_legacy_user(user) for user in (provider, stale))
        EscortProfile.objects.filter(user=provider).update(account=account)
        EscortProfile.objects.filter(user=stale).update(account=stale_account)
        created = self.selected_order(account)
        order_id = created.data['data']['id']
        Order.objects.filter(pk=order_id).update(provider=stale)
        Order.objects.get(pk=order_id).providers.update(provider=stale)
        self.login(stale_account)
        self.assertNotEqual(self.client.get(f'/api/orders/orders/{order_id}/').data['code'], 0)
        self.assertNotEqual(self.client.post('/api/wallet/reports/', {'order_id': order_id}, format='json').data['code'], 0)

    def test_report_entry_tracks_real_transfer_and_preserves_history(self):
        for kept_percent in (0, 40):
            with self.subTest(kept_percent=kept_percent):
                providers = [make_provider(deposit_paid=40000), make_provider(deposit_paid=40000)]
                accounts = [get_or_create_account_for_legacy_user(user) for user in providers]
                for user, account in zip(providers, accounts):
                    EscortProfile.objects.filter(user=user).update(account=account)
                created = self.selected_order(accounts[0])
                order_id = created.data['data']['id']
                self.assertIsNone(created.data['data']['report_entry'])
                self.login(accounts[0])
                self.assertEqual(self.entry(order_id), {'available': True, 'reason': ''})
                draft = self.client.post('/api/wallet/reports/', {'order_id': order_id}, format='json')
                self.assertEqual(draft.data['code'], 0, draft.data)
                report_id = draft.data['data']['id']
                started = self.client.post(f'/api/orders/orders/{order_id}/start/',
                                           {'entry_image': screenshot()}, format='multipart')
                self.assertEqual(started.data['code'], 0, started.data)
                self.login(self.staff_account)
                transferred = self.client.post(f'/api/admin/orders/{order_id}/transfer/', {'reason': '双方协商转单',
                    'transfers': [{
                        'old_provider_id': accounts[0].pk, 'new_provider_id': accounts[1].pk,
                        'original_share': {'retained': kept_percent * 100, 'transferred': 10000 - kept_percent * 100,
                                           'agreement': '双方确认原价份额'},
                    }]}, format='json')
                self.assertEqual(transferred.data['code'], 0, transferred.data)
                self.login(accounts[0])
                entry = self.entry(order_id)
                opened = self.client.post('/api/wallet/reports/', {'order_id': order_id}, format='json')
                if kept_percent:
                    self.assertEqual(entry, {'available': True, 'reason': ''})
                    self.assertEqual(opened.data['code'], 0, opened.data)
                    self.assertEqual(opened.data['data']['id'], report_id)
                else:
                    self.assertEqual(entry, {'available': False, 'reason': '本人已退出且无结算份额，无需提交报单'})
                    self.assertEqual(opened.data['msg'], entry['reason'])
                history = self.client.get('/api/wallet/reports/').data['data']
                old_report = next(item for item in history if item['id'] == report_id)
                self.assertEqual(old_report['can_edit'], bool(kept_percent))
                self.login(accounts[1])
                self.assertEqual(self.entry(order_id), {'available': True, 'reason': ''})
                new_report = self.client.post('/api/wallet/reports/', {'order_id': order_id}, format='json')
                self.assertEqual(new_report.data['code'], 0, new_report.data)
                self.login(accounts[1])
                segments = self.client.get(f'/api/orders/orders/{order_id}/').data['data']['my_participation_segments']
                incoming_segment = next(row for row in segments if not row['released_at'])
                started_incoming = self.client.post(f'/api/orders/orders/{order_id}/participation-start/', {
                    'segment_id': incoming_segment['id'], 'entry_image': screenshot(),
                    'client_request_id': f'transfer-entry-{kept_percent}',
                }, format='multipart')
                self.assertEqual(started_incoming.data['code'], 0, started_incoming.data)
                self.login(self.staff_account)
                completed = self.client.post(f'/api/admin/orders/{order_id}/complete/', {}, format='json')
                self.assertEqual(completed.data['code'], 0, completed.data)
                self.login(accounts[0])
                self.assertEqual(self.entry(order_id)['available'], bool(kept_percent))
                self.login(accounts[1])
                self.assertEqual(self.entry(order_id), {'available': True, 'reason': ''})
                self.assertEqual(self.client.post('/api/wallet/reports/', {'order_id': order_id}, format='json').data['code'], 0)
                self.assertTrue(ProviderReport.objects.filter(order_id=order_id, provider_account=accounts[0]).exists())
