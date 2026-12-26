"""Page event handling against committed reservations on the real API."""
import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.tokens import issue_account_tokens
from console.reservation_deadlines import save_deadlines
from engagement.models import PointFundingLot
from engagement.services import config as membership_config
from orders.tests.factories import make_provider, make_service, make_user, make_wallet
from users.models import EscortProfile
from wallet.models import Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False)
class ReservationRefreshLiveTest(LiveServerTestCase):
    def test_provider_stale_reject_dialog_after_boss_cancels(self):
        membership_config()
        save_deadlines(30, 60, 0, lambda *_: None)
        boss, provider = make_user(), make_provider(deposit_paid=40000)
        boss_account = get_or_create_account_for_legacy_user(boss)
        provider_account = get_or_create_account_for_legacy_user(provider)
        for user, account in ((boss, boss_account), (provider, provider_account)):
            link_legacy_relations(user, account)
        EscortProfile.objects.filter(user=provider).update(account=provider_account)
        service = make_service(price=1000)
        boss_token, _ = issue_account_tokens(boss_account)
        provider_token, _ = issue_account_tokens(provider_account)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + boss_token)
        start = (timezone.now() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        response = client.post('/api/orders/reservations/', {
            'provider_account_id': provider_account.pk, 'service_id': service.pk,
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=1)).isoformat(),
            'game_rounds': 1,
        }, format='json').data
        self.assertEqual(response['code'], 0, response)
        node = shutil.which('node')
        if not node:
            self.skipTest('Node runtime required')
        repo = Path(settings.BASE_DIR).parent.parent
        args = {'base': self.live_server_url, 'bossToken': boss_token, 'token': provider_token,
                'providerId': provider_account.pk, 'firstId': response['data']['id'], 'staleActionMode': True}
        result = subprocess.run([node, str(repo / 'scripts/provider-reservations-live.cjs')],
                                input=json.dumps(args), text=True, encoding='utf-8',
                                capture_output=True, timeout=30, cwd=repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_real_counterparty_updates_while_pages_are_open(self):
        membership_config()
        save_deadlines(30, 60, 0, lambda *_: None)
        boss, provider = make_user(), make_provider(deposit_paid=40000)
        boss_account = get_or_create_account_for_legacy_user(boss)
        provider_account = get_or_create_account_for_legacy_user(provider)
        for user, account in ((boss, boss_account), (provider, provider_account)):
            link_legacy_relations(user, account)
        EscortProfile.objects.filter(user=provider).update(account=provider_account)
        wallet = make_wallet(boss, balance=50000)
        wallet.account = boss_account
        wallet.save(update_fields=['account'])
        PointFundingLot.objects.create(account=boss_account, source_key='reservation-refresh-live',
                                       kind=PointFundingLot.Kind.PREPAID, remaining=50000)
        service = make_service(price=1000)
        boss_token, _ = issue_account_tokens(boss_account)
        provider_token, _ = issue_account_tokens(provider_account)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + boss_token)
        ids = []
        for day in (1, 2, 3, 4, 5):
            start = (timezone.now() + timedelta(days=day)).replace(hour=10, minute=0, second=0, microsecond=0)
            response = client.post('/api/orders/reservations/', {
                'provider_account_id': provider_account.pk, 'service_id': service.pk,
                'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=1)).isoformat(),
                'game_rounds': 1,
            }, format='json').data
            self.assertEqual(response['code'], 0, response)
            ids.append(response['data']['id'])
        provider_client = APIClient()
        provider_client.credentials(HTTP_AUTHORIZATION='Bearer ' + provider_token)
        # Boss detail page (ids[0]): confirm, read quote, then provider cancels.
        self.assertEqual(client.get(f'/api/orders/reservations/{ids[0]}/').data['data']['status'], 'PENDING')
        self.assertEqual(provider_client.post(f'/api/orders/reservations/{ids[0]}/confirm/', {}, format='json').data['code'], 0)
        quote = client.get(f'/api/orders/reservations/{ids[0]}/quote/').data
        self.assertEqual(quote['code'], 0, quote)
        cancelled = provider_client.post(f'/api/orders/reservations/{ids[0]}/cancel/', {'reason': '陪玩改期'}, format='json').data
        self.assertEqual(cancelled['code'], 0, cancelled)
        detail = client.get(f'/api/orders/reservations/{ids[0]}/').data['data']
        self.assertEqual((detail['status'], detail['cancel_reason']), ('CANCELLED', '陪玩改期'))
        # A stale quote can no longer be quoted or converted once the counterparty cancelled.
        self.assertNotEqual(client.get(f'/api/orders/reservations/{ids[0]}/quote/').data['code'], 0)
        # Boss detail page (ids[4]): confirm + quote, then provider cancels before the boss conversion.
        self.assertEqual(client.get(f'/api/orders/reservations/{ids[4]}/').data['data']['status'], 'PENDING')
        self.assertEqual(provider_client.post(f'/api/orders/reservations/{ids[4]}/confirm/', {}, format='json').data['code'], 0)
        convert_quote = client.get(f'/api/orders/reservations/{ids[4]}/quote/').data
        self.assertEqual(convert_quote['code'], 0, convert_quote)
        self.assertEqual(provider_client.post(f'/api/orders/reservations/{ids[4]}/cancel/', {'reason': '陪玩改期'}, format='json').data['code'], 0)
        stale_convert = client.post(f'/api/orders/reservations/{ids[4]}/convert/', {
            'client_request_id': 'stale-convert-after-cancel',
            'expected_amount': convert_quote['data']['amount'],
            'expected_service': convert_quote['data']['service'],
        }, format='json').data
        self.assertNotEqual(stale_convert['code'], 0, stale_convert)
        self.assertEqual(client.get(f'/api/orders/reservations/{ids[4]}/').data['data']['status'], 'CANCELLED')
        # Boss list page (ids[2]): provider rejects; the list reflects the new state on refresh.
        self.assertEqual(client.get(f'/api/orders/reservations/{ids[2]}/').data['data']['status'], 'PENDING')
        self.assertEqual(provider_client.post(f'/api/orders/reservations/{ids[2]}/reject/', {'reason': '时间不合适'}, format='json').data['code'], 0)
        self.assertEqual(client.get(f'/api/orders/reservations/{ids[2]}/').data['data']['status'], 'REJECTED')
        node = shutil.which('node')
        if not node:
            self.skipTest('Node runtime required')
        repo = Path(settings.BASE_DIR).parent.parent
        common = {'base': self.live_server_url, 'bossToken': boss_token, 'token': provider_token,
                  'providerId': provider_account.pk}
        result = subprocess.run([node, str(repo / 'scripts/provider-reservations-live.cjs')],
                                input=json.dumps({**common, 'firstId': ids[1], 'listId': ids[3], 'eventMode': True}),
                                text=True, encoding='utf-8', capture_output=True, timeout=30, cwd=repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        from orders.models import Reservation
        from wallet.models import Transaction
        self.assertIsNone(Reservation.objects.get(pk=ids[4]).order_id)
        self.assertEqual(Wallet.objects.get(user=boss).balance, 50000)
        self.assertFalse(Transaction.objects.filter(wallet__user=boss, tx_type='PAY').exists())
