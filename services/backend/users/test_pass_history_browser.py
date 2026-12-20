"""Playwright drives the built provider page against two disposable store databases."""
from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from console.points_redemption_config import save_points_terms
from engagement.models import MemberProfile, PointLedger
from engagement.services import config
from stores.context import store_context
from users.models import ProviderPassPurchase, ProviderPassRefund
from users.pass_history import pass_purchase_data
from users.test_pass_history import ALIASES, PassHistoryFixtures
from wallet.models import IdempotencyKey, Transaction, get_platform_wallet


@skipUnless(os.environ.get('PILOT_PASS_HISTORY_BROWSER') == '1' and settings.ISOLATED_CONTROL_PLANE
            and ALIASES <= settings.DATABASES.keys(), '需要隔离双店、陪玩构建和 Playwright')
@override_settings(ALLOWED_HOSTS=['*'], LOGIN_OTP_REQUIRED=False, LEGACY_FORCE_AUTH_COMPAT=False,
                   STORE_HOST_BINDINGS={'sl.pilot.localhost': 'shenglang', 'xa.pilot.localhost': 'xinan'},
                   PROVIDER_PASS_POINTS_PAYMENT_ENABLED=True, POINTS_USAGE_SWITCHES_ENABLED=True)
class PassHistoryBrowserTests(PassHistoryFixtures, LiveServerTestCase):
    databases = ALIASES & settings.DATABASES.keys()
    host = '127.0.0.1'

    def actor(self, host, token):
        response = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token).get('/api/users/me/')
        self.assertEqual(response.data['code'], 0, response.data)
        return {'token': token, 'user': response.json()['data']}

    def test_mobile_and_desktop_original_receipts(self):
        self.seed_history()
        self.first.name = '声浪电竞'
        self.first.save(update_fields=['name'])
        self.second.name = '兴安电竞'
        self.second.currency_name = '星辉'
        self.second.save(update_fields=['name', 'currency_name'])
        legacy_payload = {'tier': 'BRONZE', 'days': 1, 'client_request_id': 'pass-historical-browser'}
        with store_context(self.first):
            shop = get_platform_wallet()
            shop.coin_units_per_coin = 100
            shop.save(update_fields=['coin_units_per_coin'])
            points = MemberProfile.objects.create(account=self.wallet.account, points_balance=30_000)
            config()
            save_points_terms(group_point_hundredths=10_000, group_coin_units=10, max_ratio_basis_points=5_000,
                              version=0, audit=lambda *_: None)
            sibling_client = APIClient(HTTP_HOST='sl.pilot.localhost', HTTP_AUTHORIZATION='Bearer ' + self.sibling_token)
            # Use the purchase-row response fields from before historical refunds (1c759b09).
            def legacy_row(purchase, **kwargs):
                row = pass_purchase_data(purchase, **kwargs)
                return {key: row[key] for key in ('id', 'tier', 'tier_display', 'days', 'paid_amount',
                                                  'starts_at', 'expires_at', 'created_at')}

            with patch('users.views_escort.pass_purchase_data', side_effect=legacy_row):
                bought = sibling_client.post('/api/users/provider-pass/', legacy_payload, format='json')
            self.assertEqual(bought.data['code'], 0, bought.data)
            queued = ProviderPassPurchase.objects.get(pk=bought.data['data']['history'][0]['id'])
            # A historical scheduled pass uses the same real original payment and shop income.
            queued.starts_at = timezone.now() + timedelta(hours=2)
            queued.expires_at = queued.starts_at + timedelta(days=1)
            queued.save(update_fields=['starts_at', 'expires_at'])
            profile = queued.provider.escort_profile
            profile.pass_expires_at = queued.expires_at
            profile.save(update_fields=['pass_expires_at'])
            shop.refresh_from_db()
            before = {'owner_wallet': self.wallet.balance, 'owner_points_hundredths': points.points_balance,
                      'store_wallet': shop.balance, 'sibling_wallet': queued.transaction.wallet.balance}
        actors = {'owner': self.actor('sl.pilot.localhost', self.token), 'sibling': self.actor('sl.pilot.localhost', self.sibling_token),
                  'neighbor': self.actor('xa.pilot.localhost', self.neighbor_token)}
        script = Path(__file__).resolve().parents[3] / 'scripts' / 'provider-pass-history-browser.cjs'
        check = subprocess.run(['node', str(script)], input=json.dumps({
            'backend': self.live_server_url, 'actors': actors, 'oldest': self.refunded.pk, 'queued': queued.pk,
            'legacy_payload': legacy_payload,
        }), text=True, capture_output=True, timeout=160)
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        proof = json.loads(check.stdout)
        with store_context(self.first):
            self.wallet.refresh_from_db()
            shop.refresh_from_db()
            points.refresh_from_db()
            self.assertEqual((self.wallet.balance, points.points_balance, shop.balance), (18_200, 10_000, 1_800))
            self.assertEqual(ProviderPassPurchase.objects.filter(account=self.wallet.account).count(), 22)
            owner_receipts = IdempotencyKey.objects.filter(account=self.wallet.account)
            self.assertEqual(list(owner_receipts.values_list('request_id', flat=True)), [proof['purchase_request']])
            new = ProviderPassPurchase.objects.get(pk=proof['purchase_id'], account=self.wallet.account)
            self.assertEqual((new.transaction.amount, new.point_redemption.points_hundredths), (-1800, 20_000))
            self.assertEqual(Transaction.objects.get(external_tx_id=new.transaction.tx_no, tx_type='PASS_INCOME').amount, 1800)
            self.assertEqual(PointLedger.objects.filter(event_key=f'pass:{new.pk}:points', amount=-20_000).count(), 1)
            self.assertEqual(Transaction.objects.filter(reversal_of=queued.transaction).count(), 1)
            refund = ProviderPassRefund.objects.get(purchase=queued)
            self.assertEqual(refund.provider_transaction.amount, 2000)
            self.assertEqual(IdempotencyKey.objects.get(scope='provider.pass.refund', account=queued.account).request_id,
                             proof['refund_request'])
            sibling_wallet = queued.transaction.wallet
            sibling_wallet.refresh_from_db()
            self.assertEqual(sibling_wallet.balance - before['sibling_wallet'], refund.provider_transaction.amount)
            proof['shenglang'] = {
                'owner': self.wallet.account_id, 'sibling': queued.account_id, 'coin_units_per_coin': self.wallet.coin_units_per_coin,
                'before': before, 'after': {'owner_wallet': self.wallet.balance, 'owner_points_hundredths': points.points_balance,
                                            'store_wallet': shop.balance, 'sibling_wallet': sibling_wallet.balance},
                'purchase_debit': new.transaction.amount, 'purchase_points_hundredths': new.point_redemption.points_hundredths,
                'refund_credit': refund.provider_transaction.amount,
            }
        with store_context(self.second):
            self.neighbor_wallet.refresh_from_db()
            self.assertEqual(self.neighbor_wallet.balance, 20_000)
            self.assertEqual(ProviderPassPurchase.objects.count(), 1)
            self.assertFalse(IdempotencyKey.objects.exists())
            proof['xinan'] = {'owner': self.neighbor_wallet.account_id, 'wallet': self.neighbor_wallet.balance,
                              'coin_units_per_coin': self.neighbor_wallet.coin_units_per_coin, 'new_receipts': 0}
        if evidence := os.environ.get('PILOT_PASS_BROWSER_EVIDENCE'):
            (Path(evidence) / 'requests.json').write_text(json.dumps(proof, indent=2) + '\n')
        print(json.dumps(proof))
