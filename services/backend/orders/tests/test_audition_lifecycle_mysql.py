"""Exercise paid auditions through the store APIs and the real timeout task."""
from datetime import timedelta
from functools import partial
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import urlsplit

from celery.contrib.testing.worker import start_worker
from django.conf import settings
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from common.mysql_test_support import require_disposable_mysql
from engagement.models import DefaultPaymentSource, PointFundingLot
from orders.models import Order, OrderApplication, OrderStatusLog
from orders.tasks import auto_cancel_pending_order, check_pending_timeouts
from orders.tests import test_audition_recording, test_release_flow as release_flow
from orders.tests.factories import make_provider
from site_messages.models import Message
from stores.context import resolve_store, store_context
from stores.models import Store
from wallet.models import Wallet


@skipUnless(settings.ISOLATED_CONTROL_PLANE and 'store_a' in connections and 'store_b' in connections
            and connections['default'].vendor == 'mysql', 'Requires the isolated two-store MySQL runner')
@override_settings(REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False)
class AuditionLifecycleMySQLTest(TransactionTestCase):
    databases = {'default', *settings.STORE_DATABASE_ALIASES}
    login = release_flow.ReleaseFlowTest.login
    ok = release_flow.ReleaseFlowTest.ok
    recharge = release_flow.ReleaseFlowTest.recharge
    prepare = test_audition_recording.AuditionRecordingTests.prepare
    upload = test_audition_recording.AuditionRecordingTests.upload

    def test_single_paid_audition_selection(self):
        self.run_in_stores(count=1, expires=False)

    def test_double_paid_audition_selection(self):
        self.run_in_stores(count=2, expires=False)

    def test_single_paid_audition_timeout_refund(self):
        self.run_in_stores(count=1, expires=True)

    def test_double_paid_audition_timeout_refund(self):
        self.run_in_stores(count=2, expires=True)

    def run_in_stores(self, *, count, expires):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        for slug, host, alias in (('shenglang', 'sl.esports.club', 'store_a'),
                                  ('xinan', 'xa.esports.club', 'store_b')):
            with self.subTest(store=slug):
                Store.objects.update_or_create(slug=slug, defaults={
                    'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE,
                    'initialized_at': timezone.now(),
                })
                with store_context(resolve_store(slug)):
                    self.client = APIClient(HTTP_HOST=host)
                    release_flow.ReleaseFlowTest.setUp(self)
                    self.run_audition(slug, count=count, expires=expires)

    def run_audition(self, slug, *, count, expires):
        self.service.billing_provider_count = count
        self.service.fulfillment_provider_count = count
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count'])
        provider = self.prepare(self.provider)
        providers = [provider.pk]
        self.ok(self.recharge())
        wallet = Wallet.objects.get(account=self.accounts[self.boss.pk])
        lot = PointFundingLot.objects.get(account=wallet.account)
        original_balance = wallet.balance
        original_funding = (lot.remaining, lot.gift_remaining)
        self.assertEqual((original_balance, lot.remaining), (21000, 21000))

        branch = 'timeout' if expires else 'select'
        request_id = f'audition-{slug}-{count}-{branch}'
        purchase = {'service_id': self.service.pk, 'dispatch_route': 'PUBLIC',
                    'dispatch_mode': 'BOSS_SELECT', 'support_contact_id': self.card.pk,
                    'client_request_id': request_id}
        self.login(self.boss)
        created = self.ok(self.client.post('/api/orders/create/', purchase, format='json'))
        order = Order.objects.get(pk=created['id'])
        replay = self.client.post('/api/orders/create/', purchase, format='json').data
        self.assertEqual(replay['errorCode'], 'FUND_ALREADY_PROCESSED')
        self.assertEqual(replay['fundResult']['data']['id'], order.pk)
        self.assertEqual((order.status, order.payment_status), ('PENDING', 'PAID'))
        self.assertIsNotNone(order.auto_cancel_at)
        price = count * 10000
        self.assertEqual(order.amount, price)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, original_balance - price)
        self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -price)])

        path = f'/api/orders/orders/{order.pk}/'
        first = self.upload(self.provider, '甲试音')
        recordings = {provider.pk: first['id']}
        payload = {'recording_id': first['id']}
        if count == 2:
            partner = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
            partner_account = self.prepare(partner)
            providers.append(partner_account.pk)
            payload.update(team_size=2, partner_id=partner_account.pk)
        # 宿主墙钟可能回拨，抢单时点取当前时间与订单开放基准的较晚者
        open_at = order.pool_entered_at or order.created_at
        grab_at = max(timezone.now(), open_at)
        self.assertEqual(self.provider.escort_profile.order_visibility_delay_seconds, 0)
        if count == 2:
            self.assertEqual(partner.escort_profile.order_visibility_delay_seconds, 0)
        self.assertLess(grab_at, order.auto_cancel_at)
        with patch('django.utils.timezone.now', return_value=grab_at):
            self.ok(self.client.post(f'{path}grab/', payload, format='json'))
        application = OrderApplication.objects.get(order=order)
        selection = f'{path}applications/{application.pk}/select/'
        if count == 2:
            self.login(self.boss)
            self.assertNotEqual(self.client.post(selection, {}, format='json').data['code'], 0)
            second = self.upload(partner, '乙试音')
            recordings[partner_account.pk] = second['id']
            action = f'{path}applications/{application.pk}/action/'
            self.ok(self.client.post(action, {'action': 'CONFIRM_TEAM', 'recording_id': second['id']}, format='json'))

        self.login(self.boss)
        candidate = self.ok(self.client.get(path))['applications'][0]
        self.assertTrue(candidate['ready'])
        self.assertEqual(dict(application.voices.values_list('owner_id', 'recording_id')), recordings)
        self.assertEqual(len(candidate['members']), count)
        self.assertEqual({member['id']: member['recording']['id'] for member in candidate['members']}, recordings)
        for member in candidate['members']:
            url = urlsplit(member['recording']['audio_url'])
            response = self.client.get(f'{url.path}?{url.query}', HTTP_RANGE='bytes=0-43')
            self.assertEqual(response.status_code, 206)
            self.assertTrue(b''.join(response.streaming_content).startswith(b'RIFF'))

        if expires:
            self.assert_timeout(slug, order, selection, wallet, lot, original_funding, price)
        else:
            self.ok(self.client.post(selection, {}, format='json'))
            self.ok(self.client.post(selection, {}, format='json'))
            order.refresh_from_db()
            application.refresh_from_db()
            self.assertEqual((order.status, order.payment_status, application.status), ('GRABBED', 'PAID', 'SELECTED'))
            self.assertEqual(set(order.providers.values_list('provider_account_id', flat=True)), set(providers))
            self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -price)])
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance, original_balance - price)

        entries = list(order.transactions.order_by('pk').values_list('tx_type', 'amount'))
        print(f'audition store={slug} request={request_id} order={order.pk}/{order.order_no} '
              f'boss={wallet.account_id} providers={providers} application={application.pk} '
              f'status={order.status}/{order.payment_status} wallet={original_balance}/{wallet.balance} '
              f'ledger={entries}', flush=True)

    def assert_timeout(self, slug, order, selection, wallet, lot, original_funding, price):
        headers = {'store_slug': slug}
        app = auto_cancel_pending_order.app
        self.assertEqual(app.conf.broker_url, 'memory://')
        queue = f'audition-timeout-{slug}-{order.pk}'
        enqueue_cancel = partial(auto_cancel_pending_order.apply_async, queue=queue)
        with patch('django.utils.timezone.now', return_value=order.auto_cancel_at - timedelta(seconds=1)):
            self.assertEqual(check_pending_timeouts.apply(headers=headers, throw=True).get(), 0)
        with (patch('django.utils.timezone.now', return_value=order.auto_cancel_at + timedelta(seconds=1)),
              patch.object(auto_cancel_pending_order, 'apply_async', new=enqueue_cancel),
              start_worker(app, perform_ping_check=False, queues=[queue])):
            self.assertNotEqual(self.client.post(selection, {}, format='json').data['code'], 0)
            scan = check_pending_timeouts.apply_async(headers=headers, queue=queue)
            self.assertEqual(scan.get(timeout=10), 1)
            deadline = monotonic() + 10
            while order.status == Order.Status.PENDING and monotonic() < deadline:
                sleep(0.05)
                order.refresh_from_db()
            self.assertEqual(order.status, Order.Status.CANCELLED)
            self.assertEqual(check_pending_timeouts.apply(headers=headers, throw=True).get(), 0)
            replay = auto_cancel_pending_order.apply_async(args=[order.pk], headers=headers)
            self.assertEqual(replay.get(timeout=10), 'skip:status=CANCELLED')
        order.refresh_from_db()
        wallet.refresh_from_db()
        lot.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('CANCELLED', 'REFUNDED'))
        self.assertEqual(wallet.balance, original_funding[0])
        self.assertEqual((lot.remaining, lot.gift_remaining), original_funding)
        self.assertFalse(order.providers.exists())
        self.assertFalse(order.applications.filter(status='SELECTED').exists())
        self.assertEqual(order.status_logs.filter(action=OrderStatusLog.Action.AUTO_CANCEL).count(), 1)
        refund = order.refund_records.get()
        self.assertEqual((refund.amount, refund.customer_transaction.wallet_id), (price, wallet.pk))
        sources = list(DefaultPaymentSource.objects.filter(snapshot__order=order)
                       .values_list('kind', 'amount', 'refunded_amount'))
        self.assertEqual(sum(amount for _, amount, _ in sources), price)
        self.assertTrue(all(amount == returned for _, amount, returned in sources))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                         [('PAY', -price), ('REFUND', price)])
        self.assertEqual(Message.objects.filter(related_order_id=order.pk, recipient_account_id=wallet.account_id,
                                                title='订单超时已取消').count(), 1)
        print(f'audition refund={refund.pk} original_sources={sources}', flush=True)
