import json
from io import StringIO
from unittest import skipUnless

from django.conf import settings
from django.core.management import CommandError, call_command
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from club_accounts.models import ClubAccount
from common.mysql_test_support import require_disposable_mysql
from engagement.models import PointFundingLot
from stores.context import resolve_store, store_context
from stores.models import Store
from stores.tests_hosts import xinan_store
from wallet.models import IncomeHold, Transaction, Wallet, WithdrawRequest
from common.mysql_test_support import skip_unless_isolated_store_topology


@skipUnless('store_b' in settings.DATABASES and connections['store_b'].vendor == 'mysql',
            'Requires two disposable MySQL stores')
@override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
@skip_unless_isolated_store_topology()
@skip_unless_isolated_store_topology()
class WalletPrecisionCutoverAuditTests(TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        self.stores = WalletPrecisionAuditTests.make_stores(self)

    def seed(self, store, *, damaged=False):
        with store_context(store):
            boss = ClubAccount.objects.create_account(username='wallet-cutover-boss', password='test-only', account_type='BOSS')
            provider = ClubAccount.objects.create_account(username='wallet-cutover-provider', password='test-only', account_type='PROVIDER')
            Wallet.objects.create(pk=61001, account=boss, balance=79)
            PointFundingLot.objects.create(pk=62001, account=boss, source_key='wallet-cutover-batch',
                kind=PointFundingLot.Kind.RECHARGE, remaining=79, gift_remaining=None if damaged else 3)
            Wallet.objects.create(pk=61002, account=provider, coin_units_per_coin=100,
                                  balance=1999, frozen_amount=1110 if damaged else 1111)
            income = Transaction.objects.create(wallet_id=61002, tx_type=Transaction.TxType.INCOME,
                                                amount=150, balance_before=0, balance_after=150)
            freeze = Transaction.objects.create(wallet_id=61002, tx_type=Transaction.TxType.EARNINGS_FREEZE,
                                                amount=-11, balance_before=150, balance_after=139)
            IncomeHold.objects.create(wallet_id=61002, income_transaction=income, freeze_transaction=freeze,
                amount=11, release_at=timezone.now(), account_business_cycle=provider.business_cycle)
            debit = Transaction.objects.create(wallet_id=61002, tx_type=Transaction.TxType.WITHDRAW,
                amount=-1001, coin_units_per_coin=100, balance_before=3000, balance_after=1999,
                status=Transaction.Status.PENDING)
            WithdrawRequest.objects.create(account=provider, amount=1001, actual_amount=1001, coin_units_per_coin=100,
                payee_method='WECHAT', payee_account='test', payee_name='隔离用例', transaction=debit,
                account_business_cycle=provider.business_cycle, workflow_version=2)

    def audit(self, store):
        stdout = StringIO()
        call_command('audit_wallet_precision', store=store.slug, cutover_preflight=True, include_review_ids=True, stdout=stdout)
        return json.loads(stdout.getvalue())

    def _pass_book_providers(self, names):
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from console.points_redemption_config import save_points_terms
        from engagement.models import MemberProfile
        from orders.tests.factories import make_provider
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.services import get_wallet

        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            PROVIDER_PASS_POINTS_PAYMENT_ENABLED=True, POINTS_USAGE_SWITCHES_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        result = {}
        for store, host in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                save_points_terms(group_point_hundredths=10000, group_coin_units=10,
                                  max_ratio_basis_points=5000, version=0, audit=lambda *_: None)
                owners = {}
                for name in names:
                    user = make_provider(deposit_mode='EARNINGS')
                    account = get_or_create_account_for_legacy_user(user)
                    profile = user.escort_profile
                    profile.account = account
                    profile.save(update_fields=['account'])
                    wallet = get_wallet(account=account, user=user)
                    wallet.balance = 1000
                    wallet.save(update_fields=['balance'])
                    points = MemberProfile.objects.create(account=account, points_balance=30000)
                    token, _ = issue_account_tokens(account)
                    owners[name] = SimpleNamespace(account=account, profile=profile, wallet=wallet, points=points,
                        client=APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}'))
                result[store.slug] = owners
        return result

    def test_pass_writes_keep_original_receipts_during_wallet_book_cutover(self):
        from datetime import timedelta

        from engagement.models import PointLedger
        from users.models import ProviderPassPurchase, ProviderPassRefund
        from wallet.models import IdempotencyKey, get_platform_wallet
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        owners = self._pass_book_providers(('buyer', 'queued'))
        path = '/api/users/provider-pass/'
        quote_body = {'tier': 'BRONZE', 'selected_point_hundredths': 20000}
        buy = {'tier': 'BRONZE', 'days': 1, 'expected_daily_price': 200, 'coin_units_per_coin': 10,
               'client_request_id': 'pass-wallet-purchase'}
        refund = {'client_request_id': 'pass-wallet-refund'}
        old_purchase = {**buy, 'client_request_id': 'pass-wallet-original'}
        refund_paths = {}
        old_receipts = {}
        for store in self.stores:
            owner = owners[store.slug]['queued']
            quoted = owner.client.post(f'{path}points-quote/', quote_body, format='json')
            self.assertEqual(quoted.data['code'], 0, quoted.data)
            old_receipts[store.slug] = {**old_purchase, 'points_quote_token': quoted.data['data']['quote_token']}
            bought = owner.client.post(path, old_receipts[store.slug], format='json')
            self.assertEqual(bought.data['code'], 0, bought.data)
            with store_context(store):
                purchase = ProviderPassPurchase.objects.get(account=owner.account)
                start = timezone.now() + timedelta(hours=2)
                # First-release purchases activate now. Preserve the actual old
                # payment and points, then represent one imported queued right.
                purchase.starts_at, purchase.expires_at = start, start + timedelta(days=1)
                purchase.save(update_fields=['starts_at', 'expires_at'])
                owner.profile.pass_expires_at = purchase.expires_at
                owner.profile.save(update_fields=['pass_expires_at'])
                refund_paths[store.slug] = f'{path}{purchase.pk}/refund/'

        buyer, queued = (owners[left.slug][name] for name in ('buyer', 'queued'))
        buyer_quote = buyer.client.post(f'{path}points-quote/', quote_body, format='json')
        self.assertEqual(buyer_quote.data['code'], 0, buyer_quote.data)
        buy['points_quote_token'] = buyer_quote.data['data']['quote_token']
        with store_context(left):
            self.assertTrue(pause_wallet_writes('pass-book-cutover'))
        left_buy = buyer.client.post(path, buy, format='json')
        left_refund = queued.client.post(refund_paths[left.slug], refund, format='json')
        for blocked in (left_buy, left_refund):
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'),
                             (left_buy.data, left_refund.data))
        restored = queued.client.post(path, old_receipts[left.slug], format='json')
        self.assertEqual(restored.data['errorCode'], 'FUND_ALREADY_PROCESSED')
        self.assertEqual(restored.data['fundResult']['data']['balance'], 820)
        self.assertNotIn('coin_units_per_coin', restored.data['fundResult']['data'])
        second = owners[right.slug]
        other_buy = second['buyer'].client.post(path, {k: v for k, v in buy.items() if k != 'points_quote_token'}, format='json')
        other_refund = second['queued'].client.post(refund_paths[right.slug], refund, format='json')
        self.assertEqual((other_buy.data['code'], other_refund.data['code']), (0, 0))
        with store_context(left):
            self.assertFalse(IdempotencyKey.objects.filter(request_id__in=(buy['client_request_id'], refund['client_request_id'])).exists())
            self.assertFalse(ProviderPassRefund.objects.exists())
            buyer.wallet.refresh_from_db()
            queued.wallet.refresh_from_db()
            self.assertEqual((buyer.wallet.balance, queued.wallet.balance, get_platform_wallet().balance), (1000, 820, 180))
            self.assertTrue(convert_live_wallets(pause_request_id='pass-book-cutover')['changed'])
            self.assertTrue(resume_wallet_writes('pass-book-cutover', expected_coin_units=100))
        stale = buyer.client.post(path, buy, format='json')
        self.assertEqual((stale.status_code, stale.data.get('errorCode')), (409, 'WALLET_UNIT_CHANGED'))
        confirmed = {**buy, 'expected_daily_price': 2000, 'coin_units_per_coin': 100}
        paid = buyer.client.post(path, confirmed, format='json')
        returned = queued.client.post(refund_paths[left.slug], refund, format='json')
        self.assertEqual((paid.data['code'], returned.data['code']), (0, 0), (paid.data, returned.data))
        self.assertEqual((paid.data['data']['balance'], returned.data['data']['refunded_amount'],
                          returned.data['data']['coin_units_per_coin'], returned.data['data']['points_returned']),
                         (8200, 1800, 100, 20000))
        with store_context(left):
            self.assertTrue(pause_wallet_writes('pass-book-replay'))
        old_after_cutover = queued.client.post(path, old_receipts[left.slug], format='json')
        self.assertEqual(old_after_cutover.data, restored.data)
        for client, route, body, applied in ((buyer.client, path, confirmed, paid),
                                             (queued.client, refund_paths[left.slug], refund, returned)):
            replayed = client.post(route, body, format='json')
            self.assertEqual(replayed.data['errorCode'], 'FUND_ALREADY_PROCESSED', replayed.data)
            self.assertEqual(replayed.data['fundResult'], applied.data)
        conflict = queued.client.post(path, {**confirmed, 'client_request_id': refund['client_request_id']}, format='json')
        self.assertEqual(conflict.data.get('errorCode'), 'REQUEST_ID_CONFLICT')
        with store_context(left):
            original = ProviderPassPurchase.objects.get(account=queued.account).transaction
            posted = ProviderPassRefund.objects.get(purchase__account=queued.account)
            self.assertEqual((original.amount, original.coin_units_per_coin), (-180, 10))
            self.assertEqual((posted.provider_transaction.reversal_of_id, posted.provider_transaction.amount,
                              posted.shop_transaction.amount, posted.shop_transaction.coin_units_per_coin),
                             (original.pk, 1800, -1800, 100))
            self.assertEqual((ProviderPassPurchase.objects.count(), ProviderPassRefund.objects.count()), (2, 1))
            self.assertEqual(PointLedger.objects.filter(kind='PASS_POINTS_RETURN').count(), 1)
            self.assertEqual(get_platform_wallet().balance, 1800)
            self.assertTrue(resume_wallet_writes('pass-book-replay', expected_coin_units=100))

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                       RECEIPT_USAGE_LEDGER_ENABLED=True)
    def test_pass_shortfall_allocation_respects_wallet_book_pause(self):
        from datetime import timedelta
        from unittest.mock import patch
        from uuid import uuid4

        from django.db import DatabaseError
        from rest_framework.test import APIClient

        from stores import platform_pass_repayment
        from stores.db import transaction as tenant_transaction
        from stores.models import (PlatformAccount, PlatformAuditEvent, PlatformPassRepaymentOperation,
                                  PlatformRoleGrant)
        from stores.platform_auth import issue_tokens
        from users.models import (PassReceiptUsageEvent, PassRefundRepaymentAction, PassRefundRepaymentAllocation,
                                  PassRefundRepaymentReceipt, ProviderPassPurchase, ProviderPassRefund)
        from users.receipt_usage_guard import used_allocation_units_locked
        from wallet.models import get_platform_wallet
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        owners = self._pass_book_providers(('queued',))
        finance = PlatformAccount(username='pass-cutover-finance', phone='13800001112', is_phone_verified=True)
        finance.set_password('test-only')
        finance.save()
        PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug='*')
        token, _ = issue_tokens(finance, 'SMS', finance.phone)
        self.enterContext(override_settings(ALLOWED_HOSTS=[*settings.ALLOWED_HOSTS, 'admin.esports.club']))
        client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION=f'Bearer {token}')
        endpoints = {}
        for store in self.stores:
            owner = owners[store.slug]['queued']
            path = '/api/users/provider-pass/'
            quote = owner.client.post(f'{path}points-quote/', {'tier': 'BRONZE',
                                     'selected_point_hundredths': 20000}, format='json')
            self.assertEqual(quote.status_code, 200, quote.data)
            paid = owner.client.post(path, {'tier': 'BRONZE', 'days': 1, 'expected_daily_price': 200,
                                     'coin_units_per_coin': 10, 'client_request_id': 'recoverable-pass',
                                     'points_quote_token': quote.data['data']['quote_token']}, format='json')
            self.assertEqual(paid.data['code'], 0, paid.data)
            with store_context(store):
                purchase = ProviderPassPurchase.objects.get(account=owner.account)
                start = timezone.now() + timedelta(hours=2)
                purchase.starts_at, purchase.expires_at = start, start + timedelta(days=1)
                purchase.save(update_fields=['starts_at', 'expires_at'])
                owner.profile.pass_expires_at = purchase.expires_at
                owner.profile.save(update_fields=['pass_expires_at'])
                self.assertTrue(pause_wallet_writes('convert-pass-funding'))
                self.assertTrue(convert_live_wallets(pause_request_id='convert-pass-funding')['changed'])
                self.assertTrue(resume_wallet_writes('convert-pass-funding', expected_coin_units=100))
                # Start the refund with only part of the merchant's proceeds available.
                shop = get_platform_wallet()
                shop.balance = 1001
                shop.save(update_fields=['balance'])
            refunded = owner.client.post(f'{path}{purchase.pk}/refund/',
                                         {'client_request_id': 'pass-with-shop-shortfall'}, format='json')
            self.assertEqual(refunded.data['code'], 0, refunded.data)
            with store_context(store):
                refund = ProviderPassRefund.objects.get(purchase=purchase)
                self.assertEqual((refund.funded_amount, refund.funded_tail_hundredths, refund.shortfall_amount,
                                  refund.provider_transaction.amount, refund.shop_transaction.amount),
                                 (100, 1, 79, 1800, -1001))
            base = f'/api/admin/platform/pass-refund-repayments/{store.slug}/'
            received = client.post(base + 'register', {'request_id': str(uuid4()),
                                   'external_reference': f'pass-shortfall-{store.slug}', 'amount': 80,
                                   'received_at': timezone.now().isoformat(), 'evidence': '隔离到账凭证'}, format='json')
            self.assertEqual(received.status_code, 200, received.data)
            claim = base + received.data['data']['claim_id']
            verified = client.post(claim + '/verify', {'request_id': str(uuid4())}, format='json')
            self.assertEqual(verified.status_code, 200, verified.data)
            endpoints[store.slug] = (claim + '/allocate', base + 'reconciliation',
                                     {'request_id': str(uuid4()), 'refund_id': refund.pk, 'amount': 79})

        route, reconciliation, body = endpoints[left.slug]
        with store_context(left):
            self.assertTrue(pause_wallet_writes('pass-allocation-paused'))
        blocked = client.post(route, body, format='json')
        self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        self.assertFalse(PlatformPassRepaymentOperation.objects.filter(request_id=body['request_id']).exists())
        with store_context(left), tenant_transaction.atomic():
            self.assertFalse(PassRefundRepaymentAllocation.objects.exists())
            self.assertFalse(PassRefundRepaymentAction.objects.filter(kind='ALLOCATE').exists())
            receipt = PassRefundRepaymentReceipt.objects.select_for_update().get()
            self.assertEqual(used_allocation_units_locked(receipt), (0, 0))
        other_route, _, other_body = endpoints[right.slug]
        other = client.post(other_route, other_body, format='json')
        self.assertEqual(other.status_code, 200, other.data)
        with store_context(left):
            self.assertTrue(resume_wallet_writes('pass-allocation-paused', expected_coin_units=100))

        lock_finance = platform_pass_repayment._locked_finance
        phase = 0

        def pause_before_tenant_write(token, slug):
            nonlocal phase
            phase += 1
            if phase == 2:
                with store_context(left):
                    self.assertTrue(pause_wallet_writes('pass-allocation-in-flight'))
            return lock_finance(token, slug)

        with patch('stores.platform_pass_repayment._locked_finance', side_effect=pause_before_tenant_write):
            in_flight = client.post(route, body, format='json')
        self.assertEqual((in_flight.status_code, in_flight.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), in_flight.data)
        operation = PlatformPassRepaymentOperation.objects.get(request_id=body['request_id'])
        self.assertIsNone(operation.tenant_action_id)
        self.assertIsNone(operation.rejected_at)
        with store_context(left):
            self.assertFalse(PassRefundRepaymentAllocation.objects.exists())
            self.assertTrue(resume_wallet_writes('pass-allocation-in-flight', expected_coin_units=100))

        create_audit = PlatformAuditEvent.objects.create

        def lose_control_completion(**fields):
            if fields['action'] == 'pass_repayment.allocate_completed':
                raise DatabaseError('isolated control completion failure')
            return create_audit(**fields)

        with patch('stores.platform_pass_repayment.PlatformAuditEvent.objects.create', side_effect=lose_control_completion):
            uncertain = client.post(route, body, format='json')
        self.assertEqual((uncertain.status_code, uncertain.data.get('errorCode')),
                         (503, 'REPAYMENT_RESULT_UNCERTAIN'), uncertain.data)
        operation.refresh_from_db()
        self.assertIsNone(operation.tenant_action_id)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('pass-allocation-replay'))
        replay = client.post(route, body, format='json')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(replay.data['data']['operation_id'], str(operation.pk))
        self.assertEqual(client.post(route, body, format='json').data, replay.data)
        self.assertEqual(client.post(route, {**body, 'amount': 78}, format='json').data['errorCode'], 'REQUEST_CONFLICT')
        with store_context(left):
            receipt = PassRefundRepaymentReceipt.objects.get()
        for field, value in (('usage_version', None), ('verified_at', timezone.now() + timedelta(hours=1))):
            with store_context(left):
                PassRefundRepaymentReceipt.objects.filter(pk=receipt.pk).update(**{field: value})
            try:
                damaged = client.post(route, body, format='json')
                self.assertEqual((damaged.status_code, damaged.data.get('errorCode')),
                                 (409, 'REPAYMENT_REVIEW'), damaged.data)
            finally:
                with store_context(left):
                    PassRefundRepaymentReceipt.objects.filter(pk=receipt.pk).update(**{field: getattr(receipt, field)})
        summary = client.get(reconciliation).data['data']
        self.assertEqual(summary['status'], 'OK')
        self.assertEqual(summary['refunds'][0]['remaining_coin_hundredths'], 9)
        self.assertEqual(summary['claims'][0]['receipt']['unallocated_amount'], 1)
        operation.refresh_from_db()
        with store_context(left):
            allocation = PassRefundRepaymentAllocation.objects.get()
            action = PassRefundRepaymentAction.objects.get(kind='ALLOCATE')
            self.assertEqual((allocation.amount, allocation.pk, action.allocation_id, action.pk),
                             (79, replay.data['data']['allocation_id'], allocation.pk, operation.tenant_action_id))
            self.assertEqual(list(PassReceiptUsageEvent.objects.values_list('kind', 'allocation_key', 'amount')),
                             [('PASS', f'pass:{allocation.pk}', 79)])
            self.assertTrue(resume_wallet_writes('pass-allocation-replay', expected_coin_units=100))

    def test_pass_reads_keep_one_snapshot_and_do_not_bind_the_wallet(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch

        from stores.context import current_store
        from users import pass_points
        from users.views import ProviderPassView
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        owners = self._pass_book_providers(('reader',))
        reader = owners[left.slug]['reader']
        other = owners[right.slug]['reader']
        path = '/api/users/provider-pass/'
        quote_path = f'{path}points-quote/'
        quote_body = {'tier': 'BRONZE', 'selected_point_hundredths': 20000}

        may_continue, page_read, quote_read = Event(), Event(), Event()
        original_profile = ProviderPassView._profile
        original_preview = pass_points.preview

        def pause_before_wallet(seen):
            if current_store().slug == left.slug:
                seen.set()
                if not may_continue.wait(12):
                    raise TimeoutError('通行证钱包快照等待超时')

        def profile(view, request):
            result = original_profile(view, request)
            pause_before_wallet(page_read)
            return result

        def preview(*args):
            result = original_preview(*args)
            pause_before_wallet(quote_read)
            return result

        def call(operation, *args, **kwargs):
            try:
                return operation(*args, **kwargs)
            finally:
                connections.close_all()

        with (patch.object(ProviderPassView, '_profile', autospec=True, side_effect=profile),
              patch('users.pass_points.preview', side_effect=preview),
              ThreadPoolExecutor(max_workers=2) as pool):
            pending_page = pool.submit(call, reader.client.get, path)
            pending_quote = pool.submit(call, reader.client.post, quote_path, quote_body, format='json')
            try:
                self.assertTrue(page_read.wait(10) and quote_read.wait(10))
                self.assertEqual(other.client.get(path).data['data']['balance'], 1000)
                with store_context(left):
                    self.assertTrue(pause_wallet_writes('pass-book-read'))
                    self.assertTrue(convert_live_wallets(pause_request_id='pass-book-read')['changed'])
                    self.assertTrue(resume_wallet_writes('pass-book-read', expected_coin_units=100))
            finally:
                may_continue.set()
            historical_page = pending_page.result(timeout=12).data['data']
            historical_quote = pending_quote.result(timeout=12).data['data']
        self.assertEqual((historical_page['balance'], historical_page.get('coin_units_per_coin', 10)), (1000, 10))
        self.assertEqual((historical_quote['wallet_balance'], historical_quote['payable_units'],
                          historical_quote.get('coin_units_per_coin', 10)), (1000, 180, 10))
        current_page = reader.client.get(path).data['data']
        current_quote = reader.client.post(quote_path, quote_body, format='json').data['data']
        self.assertEqual((current_page['balance'], current_page['coin_units_per_coin']), (10000, 100))
        self.assertEqual((current_quote['wallet_balance'], current_quote['payable_units'],
                          current_quote['coin_units_per_coin']), (10000, 1800, 100))
        # Isolate this read case from the conversion administrator's stricter
        # prerequisite that every non-empty wallet already has its owner link.
        with store_context(left):
            Wallet.objects.filter(pk=reader.wallet.pk).update(account_id=None)
        self.assertEqual(reader.client.get(path).data['data']['balance'], 10000)
        self.assertEqual(reader.client.post(quote_path, quote_body, format='json').data['data']['wallet_balance'], 10000)
        with store_context(left):
            wallet = Wallet.objects.get(pk=reader.wallet.pk)
            self.assertIsNone(wallet.account_id)

    def test_queued_order_update_uses_the_receiving_stores_book_unit(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import AsyncMock, patch

        from asgiref.sync import async_to_sync
        from channels.db import database_sync_to_async
        from channels.layers import get_channel_layer
        from channels.testing import WebsocketCommunicator
        from django.test import override_settings

        from club_accounts.tokens import issue_account_tokens
        from config.asgi import application
        from orders.notifier import _notify_order_update
        from orders.tests.factories import make_order, make_user
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        self.enterContext(override_settings(WALLET_HUNDREDTHS_API_ENABLED=True, WALLET_BOOK_WRITE_GATE_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False,
            CHANNEL_LAYERS={'default': {'BACKEND': 'stores.channels.StoreChannelLayer'}},
            STORE_CHANNEL_LAYER={'BACKEND': 'channels.layers.InMemoryChannelLayer'}))
        left, right = self.stores
        orders, sockets = {}, {}
        for store, host, amount in ((left, 'sl.esports.club', 1270), (right, 'xa.esports.club', 2910)):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                account = ClubAccount.objects.create_account(id=63001, username='socket-cutover-boss', account_type='BOSS')
                orders[store.slug] = make_order(make_user(), pk=64001, customer_account=account,
                    business_cycle=account.business_cycle, amount=amount)
                token, _ = issue_account_tokens(account)
            sockets[store.slug] = WebsocketCommunicator(application, f'/ws/orders/?token={token}',
                headers=[(b'host', host.encode('ascii'))])

        def capture(store):
            with store_context(store), patch('orders.notifier.get_channel_layer') as get_layer:
                send = get_layer.return_value.group_send = AsyncMock()
                _notify_order_update(orders[store.slug])
            return next(call.args for call in send.await_args_list if call.args[0] == 'account_63001')

        def cutover():
            with store_context(left):
                self.assertTrue(pause_wallet_writes('socket-cutover'))
                self.assertTrue(convert_live_wallets(pause_request_id='socket-cutover')['changed'])
                self.assertTrue(resume_wallet_writes('socket-cutover', expected_coin_units=100))

        async def verify():
            left_socket, right_socket = sockets[left.slug], sockets[right.slug]
            for socket in sockets.values():
                self.assertTrue((await socket.connect())[0])
            try:
                layer = get_channel_layer()
                left_before, right_before = [await database_sync_to_async(capture)(store) for store in (left, right)]
                await database_sync_to_async(cutover)()
                with store_context(left):
                    await layer.group_send(*left_before)
                self.assertEqual(await left_socket.receive_json_from(), {
                    'type': 'order_status_update', 'data': {'id': 64001, 'status': 'PENDING'},
                })
                self.assertTrue(await right_socket.receive_nothing(timeout=0.1))
                with store_context(right):
                    await layer.group_send(*right_before)
                right_packet = (await right_socket.receive_json_from())['data']
                self.assertEqual(right_packet['amount'], 2910)
                self.assertNotIn('coin_units_per_coin', right_packet)
                self.assertTrue(await left_socket.receive_nothing(timeout=0.1))
                left_after = await database_sync_to_async(capture)(left)
                with store_context(left):
                    await layer.group_send(*left_after)
                left_packet = (await left_socket.receive_json_from())['data']
                self.assertEqual((left_packet['amount'], left_packet['coin_units_per_coin']), (12700, 100))
            finally:
                for socket in sockets.values():
                    await socket.disconnect()

        async_to_sync(verify)()

    def test_cutover_preflight_reads_original_sources_in_one_store_snapshot(self):
        left, right = self.stores
        self.seed(left)
        self.seed(right, damaged=True)
        good = self.audit(left)
        self.assertEqual((good['store'], good['snapshot']), (left.slug, 'MYSQL_REPEATABLE_READ'))
        self.assertTrue(good['balances_verified'])
        self.assertEqual(good['frozen_coin_hundredths'], {'income_holds': 110, 'withdrawals': 1001, 'closure_returns': 0})
        self.assertEqual(good['wallet_totals']['balance'], 2789)
        self.assertEqual(good['lot_balance_coin_hundredths'], 790)
        bad = self.audit(right)
        self.assertFalse(bad['balances_verified'])
        self.assertEqual(bad['review_reasons'], {'FUNDING_LOT_GIFT_UNKNOWN': 1, 'WALLET_FROZEN_MISMATCH': 1})
        self.assertEqual({(item['kind'], item['id']) for item in bad['review']}, {('LOT', 62001), ('WALLET', 61002)})
        for store, frozen in ((left, 1111), (right, 1110)):
            with store_context(store):
                self.assertEqual(Wallet.objects.get(pk=61002).frozen_amount, frozen)
                self.assertEqual(Wallet.objects.get(pk=61001).coin_units_per_coin, 10)
                self.assertEqual(PointFundingLot.objects.get(pk=62001).coin_units_per_coin, 10)

    def test_cutover_preflight_keeps_the_original_view_during_a_committed_freeze(self):
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        from stores.db import transaction
        from wallet.income import valid_freeze_transaction

        left, _ = self.stores
        self.seed(left)

        def freeze_more():
            with store_context(left):
                try:
                    with transaction.atomic():
                        wallet = Wallet.objects.select_for_update().get(pk=61002)
                        debit = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.WITHDRAW,
                            amount=-101, coin_units_per_coin=100, balance_before=wallet.balance,
                            balance_after=wallet.balance - 101, status=Transaction.Status.PENDING)
                        WithdrawRequest.objects.create(account=wallet.account, amount=101, actual_amount=101,
                            coin_units_per_coin=100, payee_method='WECHAT', payee_account='test', payee_name='隔离用例',
                            transaction=debit, account_business_cycle=wallet.account.business_cycle, workflow_version=2)
                        wallet.balance -= 101
                        wallet.frozen_amount += 101
                        wallet.save(update_fields=['balance', 'frozen_amount'])
                finally:
                    connections[left.database_alias].close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            def check_after_freeze(hold, *, reversals):
                executor.submit(freeze_more).result(timeout=10)
                return valid_freeze_transaction(hold, reversals=reversals)

            with patch('wallet.precision_preflight.valid_freeze_transaction', side_effect=check_after_freeze):
                original = self.audit(left)
        current = self.audit(left)
        self.assertTrue(original['balances_verified'])
        self.assertTrue(current['balances_verified'])
        self.assertEqual((original['frozen_coin_hundredths']['withdrawals'], current['frozen_coin_hundredths']['withdrawals']),
                         (1001, 1102))
        self.assertEqual((original['wallet_totals']['balance'], current['wallet_totals']['balance']), (2789, 2688))

    def test_cutover_preflight_rejects_a_write_in_the_snapshot_connection(self):
        from unittest.mock import patch

        left, _ = self.stores
        self.seed(left)

        def unexpected_write(_review_limit):
            Wallet.objects.filter(pk=61001).update(balance=0)
            self.fail('MySQL accepted a write in the preflight snapshot')

        with patch('wallet.precision_preflight._snapshot_balances', side_effect=unexpected_write):
            with self.assertRaisesMessage(CommandError, '无法取得门店钱包只读一致快照'):
                self.audit(left)
        with store_context(left):
            self.assertEqual(Wallet.objects.get(pk=61001).balance, 79)
        self.assertTrue(self.audit(left)['balances_verified'])

    def test_cutover_preflight_reconciles_closure_freeze_with_original_lot(self):
        from uuid import uuid4
        from wallet.models import ClosureReturnCase, ClosureReturnLot

        left, _ = self.stores
        self.seed(left)
        with store_context(left):
            wallet = Wallet.objects.get(pk=61001)
            lot = PointFundingLot.objects.get(pk=62001)
            freeze = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.CLOSURE_FREEZE,
                amount=-21, balance_before=100, balance_after=79)
            case = ClosureReturnCase.objects.create(account=wallet.account, business_cycle=wallet.account.business_cycle,
                wallet=wallet, principal_units=21, freeze_transaction=freeze, prepared_by=uuid4())
            ClosureReturnLot.objects.create(case=case, source_lot=lot, source_key=lot.source_key,
                source_kind=lot.kind, remaining_units=21, principal_units=21)
            Wallet.objects.filter(pk=wallet.pk).update(frozen_amount=21)
        snapshot = self.audit(left)
        self.assertTrue(snapshot['balances_verified'])
        self.assertEqual(snapshot['frozen_coin_hundredths']['closure_returns'], 210)
        with store_context(left):
            ClosureReturnCase.objects.filter(pk=case.pk).update(business_cycle=case.business_cycle + 1)
        stale_cycle = self.audit(left)
        self.assertFalse(stale_cycle['balances_verified'])
        self.assertEqual(stale_cycle['review_reasons']['CLOSURE_FREEZE_SOURCE_UNKNOWN'], 1)
        self.assertIsNone(stale_cycle['frozen_coin_hundredths']['closure_returns'])
        with store_context(left):
            ClosureReturnCase.objects.filter(pk=case.pk).update(business_cycle=case.business_cycle)
            PointFundingLot.objects.filter(pk=lot.pk).update(source_key='different-cutover-source')
        damaged = self.audit(left)
        self.assertFalse(damaged['balances_verified'])
        self.assertEqual(damaged['review_reasons']['CLOSURE_FREEZE_LOT_UNKNOWN'], 1)
        self.assertIsNone(damaged['frozen_coin_hundredths']['closure_returns'])

    def test_new_wallets_observe_their_physical_stores_currency_version(self):
        from django.contrib.auth import get_user_model
        from django.test import override_settings
        from wallet.models import SystemConfig, get_platform_wallet
        from wallet.services import get_wallet

        left, right = self.stores
        user_model = get_user_model()
        with store_context(left):
            old_account = ClubAccount.objects.create_account(username='preexisting-precision-wallet', password='test-only', account_type='BOSS')
            old = get_wallet(account=old_account)
            SystemConfig.objects.create(key='wallet_coin_units_per_coin', value='100')
            left_account = ClubAccount.objects.create_account(username='new-precision-wallet', password='test-only', account_type='BOSS')
            self.assertEqual(get_wallet(account=left_account).coin_units_per_coin, 100)
            self.assertEqual(get_wallet(account=old_account).coin_units_per_coin, 10)
            person = user_model.objects.create(username='native-signal-precision-wallet', boss_no='PILOT998001')
            self.assertEqual(Wallet.objects.get(user=person).coin_units_per_coin, 100)
            with override_settings(PLATFORM_SYSTEM_USERNAME='__precision_tenant_test__'):
                self.assertEqual(get_platform_wallet().coin_units_per_coin, 100)
            user_model.objects.bulk_create([user_model(username='__imported_precision_platform__',
                boss_no='PILOT998003', role=user_model.Role.ADMIN, is_active=False)])
            with override_settings(PLATFORM_SYSTEM_USERNAME='__imported_precision_platform__'):
                self.assertEqual(get_platform_wallet().coin_units_per_coin, 100)

            other = user_model.objects.using(right.database_alias).create(username='legacy-signal-precision-wallet',
                                                                         boss_no='PILOT998002')
            self.assertFalse(Wallet.objects.filter(user__username=other.username).exists())
        with store_context(right):
            self.assertEqual(Wallet.objects.get(user_id=other.pk).coin_units_per_coin, 10)
            right_account = ClubAccount.objects.create_account(username='new-precision-wallet', password='test-only', account_type='BOSS')
            self.assertEqual(get_wallet(account=right_account).coin_units_per_coin, 10)
        with store_context(left):
            old.refresh_from_db()
            self.assertEqual(old.coin_units_per_coin, 10)
            SystemConfig.objects.filter(key='wallet_coin_units_per_coin').update(value='unknown')
            account = ClubAccount.objects.create_account(username='unknown-precision-wallet', password='test-only', account_type='BOSS')
            with self.assertRaisesMessage(ValueError, '店币金额单位无效'):
                get_wallet(account=account)
            self.assertFalse(Wallet.objects.filter(account=account).exists())

    def test_live_wallet_conversion_preserves_old_postings_and_restores_the_same_freeze(self):
        from tempfile import TemporaryDirectory
        from django.test import override_settings
        from rest_framework.test import APIClient
        from club_accounts.tokens import issue_account_tokens
        from stores.models import StoreDomain
        from wallet.models import SystemConfig, WALLET_COIN_UNITS_KEY, WithdrawalRelease
        from wallet.precision_upgrade import convert_live_wallets

        left, right = self.stores
        self.seed(left)
        self.seed(right, damaged=True)
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory())))
        StoreDomain.objects.update_or_create(hostname='sl.esports.club', defaults={'store': left, 'active': True})
        with store_context(left):
            account = ClubAccount.objects.create_account(username='before-unit-upgrade', password='test-only', account_type='PROVIDER')
            provider_wallet = Wallet.objects.create(pk=61003, account=account, balance=2999, frozen_amount=1001)
            original = Transaction.objects.create(wallet=provider_wallet, tx_type=Transaction.TxType.WITHDRAW,
                amount=-1001, balance_before=4000, balance_after=2999, status=Transaction.Status.PENDING)
            withdrawal = WithdrawRequest.objects.create(account=account, amount=1001, actual_amount=1001,
                payee_method='WECHAT', payee_account='test', payee_name='隔离用例', transaction=original,
                account_business_cycle=account.business_cycle, workflow_version=2)
            Wallet.objects.filter(pk=61001).update(total_recharge=85, total_gift=5)
            empty_lot = PointFundingLot.objects.create(account_id=Wallet.objects.get(pk=61001).account_id,
                source_key='empty-old-lot', kind=PointFundingLot.Kind.RECHARGE, remaining=0, gift_remaining=None)
            observed = self.audit(left)
            self.assertTrue(observed['balances_verified'])
            result = convert_live_wallets()
            self.assertTrue(result['changed'])
            self.assertEqual(self.audit(left)['wallet_totals'], observed['wallet_totals'])
            self.assertEqual(SystemConfig.objects.get(key=WALLET_COIN_UNITS_KEY).value, '100')
            owner_wallet = Wallet.objects.get(pk=61001)
            lot = PointFundingLot.objects.get(pk=62001)
            self.assertEqual((owner_wallet.balance, owner_wallet.total_recharge, owner_wallet.total_gift,
                              lot.remaining, lot.gift_remaining, lot.coin_units_per_coin), (790, 850, 50, 790, 30, 100))
            empty_lot.refresh_from_db()
            self.assertEqual((empty_lot.remaining, empty_lot.gift_remaining, empty_lot.coin_units_per_coin), (0, None, 100))
            self.assertEqual(Wallet.objects.get(pk=61002).balance, 1999)
            original.refresh_from_db(); withdrawal.refresh_from_db()
            self.assertEqual((original.amount, original.balance_before, original.balance_after, original.coin_units_per_coin,
                              withdrawal.amount, withdrawal.coin_units_per_coin), (-1001, 4000, 2999, 10, 1001, 10))
            self.assertFalse(convert_live_wallets()['changed'])
            token, _ = issue_account_tokens(account)
            client = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {token}')
            path = f'/api/wallet/withdraw/{withdrawal.pk}/cancel/'
            body = {'client_request_id': 'cancel-original-after-wallet-conversion'}
            with override_settings(ALLOWED_HOSTS=['sl.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
                                   LEGACY_FORCE_AUTH_COMPAT=False):
                response = client.post(path, body, format='json')
                self.assertEqual(response.data['code'], 0, response.data)
                replay = client.post(path, body, format='json')
                self.assertEqual(replay.data['errorCode'], 'FUND_ALREADY_PROCESSED')
                self.assertEqual(replay.data['fundResult']['data'], response.data['data'])
            released = WithdrawalRelease.objects.get(withdrawal=withdrawal)
            provider_wallet.refresh_from_db()
            self.assertEqual((released.amount, released.coin_units_per_coin, provider_wallet.balance, provider_wallet.frozen_amount),
                             (10010, 100, 40000, 0))
            self.assertTrue(self.audit(left)['balances_verified'])
        with store_context(right):
            with self.assertRaisesMessage(ValueError, '门店资金余额待核对'):
                convert_live_wallets()
            self.assertFalse(SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY).exists())
            self.assertEqual(Wallet.objects.get(pk=61001).coin_units_per_coin, 10)
            self.assertEqual(PointFundingLot.objects.get(pk=62001).coin_units_per_coin, 10)

    def test_live_wallet_conversion_rolls_back_after_post_write_failure(self):
        from unittest.mock import patch
        from wallet.models import SystemConfig, WALLET_COIN_UNITS_KEY
        from wallet.precision_preflight import _snapshot_balances
        from wallet.precision_upgrade import convert_live_wallets

        left, _ = self.stores
        self.seed(left)
        with store_context(left):
            def check(review_limit):
                observed = _snapshot_balances(review_limit)
                if not observed['wallet_counts_by_unit'].get(10):
                    raise ValueError('测试转换后异常')
                return observed

            with patch('wallet.precision_upgrade._snapshot_balances', side_effect=check):
                with self.assertRaisesMessage(ValueError, '测试转换后异常'):
                    convert_live_wallets()
            self.assertFalse(SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY).exists())
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(pk=61001), (79, 10))
            self.assertEqual(PointFundingLot.objects.values_list('remaining', 'gift_remaining', 'coin_units_per_coin')
                             .get(pk=62001), (79, 3, 10))

    def test_concurrent_wallet_conversions_apply_the_amount_factor_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        from wallet.precision_upgrade import convert_live_wallets

        left, _ = self.stores
        self.seed(left)
        ready = Barrier(2, timeout=10)

        def convert():
            with store_context(left):
                try:
                    ready.wait()
                    return convert_live_wallets()
                finally:
                    connections[left.database_alias].close()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = [future.result(timeout=15) for future in (executor.submit(convert), executor.submit(convert))]
        self.assertEqual(sorted(item['changed'] for item in results), [False, True])
        with store_context(left):
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(pk=61001), (790, 100))
            self.assertEqual(PointFundingLot.objects.values_list('remaining', 'gift_remaining', 'coin_units_per_coin')
                             .get(pk=62001), (790, 30, 100))

    def test_live_wallet_conversion_checks_the_supported_balance_range(self):
        from wallet.models import SystemConfig, WALLET_COIN_UNITS_KEY
        from wallet.precision_upgrade import convert_live_wallets

        left, _ = self.stores
        self.seed(left)
        too_large = 2_147_483_648
        with store_context(left):
            Wallet.objects.filter(pk=61001).update(balance=too_large)
            PointFundingLot.objects.filter(pk=62001).update(remaining=too_large)
            with self.assertRaisesMessage(ValueError, '钱包或批次余额超出百分位业务范围'):
                convert_live_wallets()
            self.assertFalse(SystemConfig.objects.filter(key=WALLET_COIN_UNITS_KEY).exists())
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(pk=61001), (too_large, 10))

    def test_order_api_only_switches_for_the_store_with_a_converted_book(self):
        from tempfile import TemporaryDirectory
        from django.test import override_settings
        from rest_framework.test import APIClient
        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.tests.factories import make_order, make_user
        from stores.models import StoreDomain
        from wallet.precision_upgrade import convert_live_wallets

        left, right = self.stores
        self.seed(left)
        self.seed(right)
        with store_context(left):
            convert_live_wallets()
        self.enterContext(override_settings(WALLET_HUNDREDTHS_API_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False))
        for store, hostname, expected in ((left, 'sl.esports.club', 1500), (right, 'xa.esports.club', 150)):
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                boss = make_user()
                account = get_or_create_account_for_legacy_user(boss)
                row = make_order(boss, customer_account=account, amount=150, original_amount=150, payment_status='UNPAID')
                token, _ = issue_account_tokens(account)
            client = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {token}')
            response = client.get(f'/api/orders/orders/{row.pk}/')
            self.assertEqual(response.data['code'], 0, response.data)
            data = response.data['data']
            self.assertEqual(data['amount'], expected)
            self.assertEqual(data.get('coin_units_per_coin'), 100 if store == left else None)

    def test_paused_book_drains_adjustment_and_protects_wallet_conversion(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event
        from time import monotonic
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_locking_sessions
        from engagement.services import record_wallet_adjustment
        from orders.tests.factories import make_console_user
        from stores.models import StoreDomain
        from wallet.models import WalletBookPause, WalletBookWriteGate, new_wallet_coin_units
        from wallet.precision_preflight import _snapshot_balances
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False))
        control_tables = connections['default'].introspection.table_names()
        self.assertNotIn(WalletBookWriteGate._meta.db_table, control_tables)
        self.assertNotIn(WalletBookPause._meta.db_table, control_tables)
        clients = {}
        for store, hostname in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            self.seed(store)
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                user = make_console_user(['wallet:adjust'])
                staff = get_or_create_account_for_legacy_user(user)
                user.admin_membership.account = staff
                user.admin_membership.save(update_fields=['account'])
                token, _ = issue_account_tokens(staff)
                provider = Wallet.objects.get(pk=61002).account
                provider_token, _ = issue_account_tokens(provider)
                withdrawal = WithdrawRequest.objects.get(account=provider).pk
            clients[store.slug] = (hostname, token, provider_token, withdrawal)

        def client(store, *, provider=False):
            hostname, token, provider_token, _ = clients[store.slug]
            return APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {provider_token if provider else token}')

        path = '/api/admin/wallets/61001/adjust/'
        original = {'amount': 2, 'coin_units_per_coin': 10, 'balance_kind': 'PREPAID',
                    'remark': '隔离门店单位切换调账', 'client_request_id': 'book-inflight-adjustment'}
        next_adjustment = {**original, 'client_request_id': 'book-retry-adjustment'}
        pause_id = 'isolated-book-write-pause'
        entered, release, pause_started, paused = (Event() for _ in range(4))

        def hold_adjustment(**kwargs):
            if kwargs['tx'].remark == original['remark'] and kwargs['tx']._state.db == left.database_alias:
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('调账测试等待提交超时')
            return record_wallet_adjustment(**kwargs)

        def first_adjustment():
            try:
                return client(left).post(path, original, format='json')
            finally:
                connections.close_all()

        def pause():
            try:
                with store_context(left):
                    pause_started.set()
                    result = pause_wallet_writes(pause_id)
                    paused.set()
                    return result
            finally:
                connections.close_all()

        with patch('engagement.services.record_wallet_adjustment', side_effect=hold_adjustment):
            with ThreadPoolExecutor(max_workers=2) as pool:
                writing = pool.submit(first_adjustment)
                try:
                    self.assertTrue(entered.wait(10))
                    pausing = pool.submit(pause)
                    self.assertTrue(pause_started.wait(10))
                    observed = connections[left.database_alias]
                    deadline = monotonic() + 5
                    while not mysql_locking_sessions(observed, WalletBookWriteGate._meta.db_table):
                        self.assertFalse(paused.wait(0.03), '停写必须等待在途调账提交')
                        self.assertLess(monotonic(), deadline, '未观察到停写事务等待本店行锁')
                    second_store = client(right).post(path, original, format='json')
                    self.assertEqual(second_store.data['code'], 0, second_store.data)
                finally:
                    release.set()
                first = writing.result(timeout=10).data
                self.assertEqual(first['code'], 0, first)
                self.assertTrue(pausing.result(timeout=10))

        def assert_original_receipt():
            replay = client(left).post(path, original, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertTrue(replay.data['replayed'])
            self.assertEqual(replay.data['data']['transaction_id'], first['data']['transaction_id'])
            self.assertEqual(replay.data['data']['coin_units_per_coin'], 10)
            self.assertEqual(replay.data['data']['balance'], 81)

        assert_original_receipt()
        for changed_amount in ({'amount': 3}, {'amount': 20, 'coin_units_per_coin': 100}):
            conflict = client(left).post(path, {**original, **changed_amount}, format='json')
            self.assertEqual(conflict.status_code, 409, conflict.data)

        withdrawal = clients[left.slug][3]
        cancel_path = f'/api/wallet/withdraw/{withdrawal}/cancel/'
        cancel = {'client_request_id': 'book-retry-original-withdrawal'}
        for result in (client(left).post(path, next_adjustment, format='json'),
                       client(left, provider=True).post(cancel_path, cancel, format='json')):
            self.assertEqual(result.status_code, 503, result.data)
            self.assertEqual(str(result.data['errorCode']), 'WALLET_BOOK_WRITE_PAUSED')

        def fail_after_conversion(review_limit):
            observation = _snapshot_balances(review_limit)
            if not observation['wallet_counts_by_unit'].get(10):
                raise ValueError('隔离转换写入后复核失败')
            return observation

        with store_context(left):
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(pk=61001), (81, 10))
            self.assertEqual(WithdrawRequest.objects.get(pk=withdrawal).status, WithdrawRequest.Status.PENDING)
            with self.assertRaisesMessage(ValueError, '原停写编号'):
                convert_live_wallets(pause_request_id='another-pause')
            with self.assertRaisesMessage(ValueError, '恢复预期不一致'):
                resume_wallet_writes(pause_id, expected_coin_units=100)
            with patch('wallet.precision_upgrade._snapshot_balances', side_effect=fail_after_conversion):
                with self.assertRaisesMessage(ValueError, '隔离转换写入后复核失败'):
                    convert_live_wallets(pause_request_id=pause_id)
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(pk=61001), (81, 10))
            self.assertEqual(new_wallet_coin_units(), 10)
            self.assertIsNone(WalletBookPause.objects.get(pk=pause_id).conversion_result)
            self.assertTrue(pause_wallet_writes(pause_id))
            converted = convert_live_wallets(pause_request_id=pause_id)
            self.assertTrue(converted['changed'])
        still_paused = client(left).post(path, {**next_adjustment, 'amount': 23, 'coin_units_per_coin': 100}, format='json')
        self.assertEqual(still_paused.status_code, 503, still_paused.data)
        assert_original_receipt()
        with store_context(left):
            self.assertTrue(resume_wallet_writes(pause_id, expected_coin_units=100))
            self.assertFalse(resume_wallet_writes(pause_id, expected_coin_units=100))
            self.assertFalse(pause_wallet_writes(pause_id))
            self.assertEqual(convert_live_wallets(pause_request_id=pause_id), converted)
        changed = client(left).post(path, {**next_adjustment, 'amount': 23, 'coin_units_per_coin': 100}, format='json')
        self.assertEqual(changed.data['code'], 0, changed.data)
        assert_original_receipt()
        cancellation = client(left, provider=True).post(cancel_path, cancel, format='json')
        self.assertEqual(cancellation.data['code'], 0, cancellation.data)
        with store_context(left):
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(pk=61001), (833, 100))
            self.assertEqual(list(Transaction.objects.filter(wallet_id=61001).order_by('pk')
                                  .values_list('amount', 'coin_units_per_coin')), [(2, 10), (23, 100)])
            self.assertTrue(self.audit(left)['balances_verified'])
            later_pause = 'isolated-book-write-pause-later'
            self.assertTrue(pause_wallet_writes(later_pause))
            self.assertFalse(pause_wallet_writes(pause_id))
            self.assertFalse(resume_wallet_writes(pause_id, expected_coin_units=100))
            self.assertTrue(resume_wallet_writes(later_pause, expected_coin_units=100))
            self.assertFalse(pause_wallet_writes(pause_id))
        with store_context(right):
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(pk=61001), (81, 10))

    def test_pause_preserves_original_recharge_and_defers_new_receipt_and_gift(self):
        from tempfile import TemporaryDirectory
        from urllib.parse import urlsplit

        from django.core import signing
        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from common.private_media import MAX_AGE, SALT
        from console.payroll_models import PayrollEventBarrier
        from engagement.models import RechargePackage
        from orders.tests.factories import make_console_user
        from orders.tests.test_release_flow import screenshot
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, RechargeGiftApproval, RechargeRecord, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, REQUIRE_RECHARGE_PROOF=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), MEDIA_ROOT=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False))
        def operator(hostname, permissions):
            user = make_console_user(permissions)
            staff = get_or_create_account_for_legacy_user(user)
            membership = user.admin_membership
            membership.account = staff
            membership.save(update_fields=['account'])
            token, _ = issue_account_tokens(staff)
            return APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {token}'), membership

        clients, managers, bosses = {}, {}, {}
        for store, hostname in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            self.seed(store)
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                PayrollEventBarrier.objects.get_or_create(pk=1)
                clients[store.slug], _ = operator(hostname, ['wallet:recharge'])
                managers[store.slug], _ = operator(hostname, ['recharge:view', 'recharge:gift_approve'])
                if store == left:
                    second_client, second_membership = operator(hostname, ['wallet:recharge'])
                bosses[store.slug] = Wallet.objects.get(pk=61001).account_id
                RechargePackage.objects.create(amount=100, gift_amount=5, active=True)

        original = {'amount': 100, 'gift_amount': 7, 'coin_units_per_coin': 10,
                    'trade_no': 'isolated-book-recharge-1', 'client_request_id': 'isolated-book-recharge-1'}
        pending = {**original, 'trade_no': 'isolated-book-recharge-2', 'client_request_id': 'isolated-book-recharge-2'}
        alias = {**original, 'client_request_id': 'isolated-book-new-receipt-alias'}
        handover = {**original, 'client_request_id': 'isolated-book-second-operator'}
        decision = {'decision': 'APPROVED', 'reason': '隔离收款凭证和原档位已核对'}

        def recharge(store, body, *, client=None):
            return (client or clients[store.slug]).post('/api/admin/wallets/recharge/', {
                **body, 'account_id': bosses[store.slug], 'proof_image': screenshot(),
            }, format='multipart')

        source = recharge(left, original)
        self.assertEqual(source.data['code'], 0, source.data)
        handed_over = recharge(left, handover, client=second_client)
        self.assertEqual(handed_over.status_code, 200, handed_over.data)
        self.assertTrue(handed_over.data['data']['replayed'], handed_over.data)
        self.assertEqual(handed_over.data['data']['record']['id'], source.data['data']['record']['id'])
        with store_context(left):
            old = RechargeRecord.objects.get(trade_no=original['trade_no'])
            self.assertEqual(old.gift_approval.status, RechargeGiftApproval.Status.PENDING)
            self.assertNotEqual(old.operator_account_id, second_membership.account_id)
            handover_key = IdempotencyKey.objects.get(
                account_id=second_membership.account_id, request_id=handover['client_request_id'])
            self.assertTrue(pause_wallet_writes('isolated-book-recharge-pause'))
        gift_path = f'/api/admin/recharge-records/{old.pk}/gift-decision/'
        replay = recharge(left, original)
        self.assertTrue(replay.data['data']['replayed'], replay.data)
        recovered_by_second = recharge(left, handover, client=second_client)
        self.assertEqual(recovered_by_second.status_code, 200, recovered_by_second.data)
        self.assertTrue(recovered_by_second.data['data']['replayed'], recovered_by_second.data)
        record = recovered_by_second.data['data']['record']
        self.assertEqual((record['id'], record['trade_no'], record['paid_fen']), (old.pk, original['trade_no'], 100))
        for change in ({'amount': 101}, {'trade_no': pending['trade_no']}):
            contradicts = recharge(left, {**handover, **change}, client=second_client)
            self.assertEqual(contradicts.status_code, 409, contradicts.data)
        for stopped in (recharge(left, pending, client=second_client), recharge(left, alias),
                        managers[left.slug].post(gift_path, decision, format='json')):
            self.assertEqual((stopped.status_code, stopped.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), stopped.data)
        with store_context(left):
            second_membership.is_active = False
            second_membership.save(update_fields=['is_active'])
        revoked = recharge(left, handover, client=second_client)
        self.assertEqual(revoked.status_code, 403, revoked.data)
        denied = clients[left.slug].post(gift_path, decision, format='json')
        self.assertEqual(denied.status_code, 403, denied.data)
        another = recharge(right, original)
        self.assertEqual(another.data['code'], 0, another.data)
        with store_context(left):
            self.assertEqual(IdempotencyKey.objects.get(pk=handover_key.pk).response, handover_key.response)
            self.assertFalse(IdempotencyKey.objects.filter(request_id__in=[pending['client_request_id'], alias['client_request_id']]).exists())
            self.assertEqual(list(RechargeRecord.objects.values_list('pk', 'operator_account_id')),
                             [(old.pk, old.operator_account_id)])
            self.assertEqual(list(Transaction.objects.filter(wallet_id=61001)
                                  .values_list('pk', 'tx_type', 'amount', 'balance_before', 'balance_after')),
                             [(old.recharge_tx_id, Transaction.TxType.TOPUP, 100, 79, 179)])
            self.assertEqual(Wallet.objects.get(pk=61001).balance, 179)
            self.assertTrue(convert_live_wallets(pause_request_id='isolated-book-recharge-pause')['changed'])
            self.assertTrue(resume_wallet_writes('isolated-book-recharge-pause', expected_coin_units=100))

        # The two original deposit receipts retain their raw amounts while new wallet credits use U100.
        recovered = recharge(left, alias)
        self.assertTrue(recovered.data['data']['replayed'], recovered.data)
        decided = managers[left.slug].post(gift_path, decision, format='json')
        self.assertEqual(decided.data['code'], 0, decided.data)
        new = recharge(left, {**pending, 'amount': 1000, 'gift_amount': 50, 'coin_units_per_coin': 100})
        self.assertEqual(new.data['code'], 0, new.data)
        with store_context(left):
            old.refresh_from_db()
            self.assertEqual((old.amount, old.coin_units_per_coin, old.gift_amount, old.paid_fen), (100, 10, 7, 100))
            self.assertEqual((old.gift_tx.amount, old.gift_tx.coin_units_per_coin), (70, 100))
            self.assertEqual(Wallet.objects.get(pk=61001).balance, 2910)
            self.assertTrue(self.audit(left)['balances_verified'])
            self.assertTrue(pause_wallet_writes('isolated-book-recharge-replay-pause'))
        replayed_gift = managers[left.slug].post(gift_path, decision, format='json')

        def verified_response(response):
            # The download ticket is minted on each authorized read. Compare its verified grant.
            record = dict(response.data['data'])
            proof = urlsplit(record['proof_image_url'])
            self.assertTrue(proof.path.startswith('/api/media/private/'))
            ticket = proof.path.removeprefix('/api/media/private/').removesuffix('/')
            grant = signing.loads(ticket, salt=SALT, max_age=MAX_AGE)
            self.assertEqual((grant['model'], grant['pk'], grant['field'], grant['store_slug']),
                             ('wallet.rechargerecord', old.pk, 'proof_image', left.slug))
            record['proof_image_url'] = (proof.scheme, proof.netloc, proof.query, grant)
            return {**response.data, 'data': record}

        self.assertEqual(verified_response(replayed_gift), verified_response(decided))
        with store_context(left):
            self.assertTrue(resume_wallet_writes('isolated-book-recharge-replay-pause', expected_coin_units=100))
        with store_context(right):
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(pk=61001), (179, 10))

    def test_shop_cash_topup_replays_original_receipt_during_book_pause(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.tests.factories import make_console_user
        from stores.db import transaction
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, WalletBookWriteGate, get_platform_wallet
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, VIP_SAFE_BOX_SUBSIDY_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False))
        clients = {}
        for store, hostname in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            self.seed(store)
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                user = make_console_user(['wallet:adjust'])
                staff = get_or_create_account_for_legacy_user(user)
                user.admin_membership.account = staff
                user.admin_membership.save(update_fields=['account'])
                token, _ = issue_account_tokens(staff)
            clients[store.slug] = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {token}')

        path = '/api/admin/wallets/platform-topup/'
        receipt = {'amount': 20, 'coin_units_per_coin': 10, 'reference': 'isolation-book-shop-receipt',
                   'client_request_id': 'isolation-book-shop-topup'}
        with store_context(left):
            self.assertTrue(pause_wallet_writes('isolation-book-shop-upgrade'))
        blocked = clients[left.slug].post(path, receipt, format='json')
        self.assertEqual((blocked.status_code, blocked.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        other = clients[right.slug].post(path, receipt, format='json')
        self.assertEqual(other.data['code'], 0, other.data)
        with store_context(left):
            self.assertFalse(IdempotencyKey.objects.filter(request_id=receipt['client_request_id']).exists())
            self.assertEqual(get_platform_wallet().balance, 0)
            self.assertTrue(convert_live_wallets(pause_request_id='isolation-book-shop-upgrade')['changed'])
            self.assertTrue(resume_wallet_writes('isolation-book-shop-upgrade', expected_coin_units=100))

        current = {**receipt, 'amount': 200, 'coin_units_per_coin': 100}
        actual = clients[left.slug].post(path, current, format='json')
        self.assertEqual(actual.data['code'], 0, actual.data)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('isolation-book-shop-replay'))
        with patch('console.views_wallet.get_platform_wallet', side_effect=AssertionError('回读无需创建店铺钱包')):
            restored = clients[left.slug].post(path, current, format='json')
            self.assertEqual(restored.data, actual.data)
        with store_context(left), transaction.atomic():
            Transaction.objects.filter(pk=actual.data['data']['transaction_id']).update(wallet_id=61001)
            invalid = clients[left.slug].post(path, current, format='json')
            self.assertEqual(invalid.status_code, 409, invalid.data)
            transaction.set_rollback(True)
        changed = clients[left.slug].post(path, {**current, 'amount': 300}, format='json')
        self.assertEqual(changed.status_code, 409, changed.data)
        fresh = clients[left.slug].post(path, {**current, 'reference': 'isolation-book-shop-new-receipt',
            'client_request_id': 'isolation-book-shop-new-topup'}, format='json')
        self.assertEqual((fresh.status_code, fresh.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), fresh.data)
        with store_context(left):
            self.assertFalse(IdempotencyKey.objects.filter(request_id='isolation-book-shop-new-topup').exists())
            wallet = get_platform_wallet()
            self.assertEqual((wallet.balance, wallet.coin_units_per_coin), (200, 100))
            self.assertEqual(list(wallet.transactions.values_list('amount', 'coin_units_per_coin')), [(200, 100)])
            self.assertTrue(resume_wallet_writes('isolation-book-shop-replay', expected_coin_units=100))
        with store_context(right):
            wallet = get_platform_wallet()
            self.assertEqual((wallet.balance, wallet.coin_units_per_coin), (20, 10))
            self.assertTrue(pause_wallet_writes('isolation-book-legacy-shop-replay'))
        self.assertEqual(clients[right.slug].post(path, receipt, format='json').data, other.data)
        with override_settings(VIP_SAFE_BOX_SUBSIDY_ENABLED=False):
            legacy = clients[right.slug].post(path, receipt, format='json')
            self.assertEqual(legacy.data, other.data)
        with store_context(right):
            self.assertTrue(convert_live_wallets(pause_request_id='isolation-book-legacy-shop-replay')['changed'])
            self.assertTrue(resume_wallet_writes('isolation-book-legacy-shop-replay', expected_coin_units=100))
        self.assertEqual(clients[right.slug].post(path, receipt, format='json').data, other.data)
        with store_context(right):
            wallet.refresh_from_db()
            self.assertEqual((wallet.balance, wallet.coin_units_per_coin), (200, 100))
            self.assertEqual(list(wallet.transactions.values_list('amount', 'coin_units_per_coin')), [(20, 10)])

    def test_order_payment_and_request_resolution_respect_store_book_pause(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.models import Order
        from orders.tests.factories import make_console_user, make_provider, make_service, make_user
        from stores.models import StoreDomain
        from support.models import SupportContactCard
        from wallet.models import IdempotencyKey, WalletBookPause, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False, REQUIRE_RECHARGE_PROOF=False,
            BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=True,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False))
        clients, readers, buyers, checkout = {}, {}, {}, {}
        create_path = '/api/orders/create/'
        for store, hostname in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                boss = get_or_create_account_for_legacy_user(make_user())
                buyers[store.slug] = boss
                staff_user = make_console_user(['wallet:recharge', 'order:view', 'dashboard:view'])
                staff = get_or_create_account_for_legacy_user(staff_user)
                staff_user.admin_membership.account = staff
                staff_user.admin_membership.save(update_fields=['account'])
                card = SupportContactCard.objects.create(name='隔离钱包客服', staff_account=staff,
                    wecom_corp_id='wwtest', wecom_service_url='https://work.weixin.qq.com/kfid/kf-test')
                service = make_service(price=150, commission_rate=7)
                choices, provider_tokens = [], []
                for _ in range(2):
                    provider = make_provider(deposit_mode='CASH', deposit_paid=40000, wechat_avatar_legacy_exempt=True)
                    account = get_or_create_account_for_legacy_user(provider)
                    profile = provider.escort_profile
                    profile.account = account
                    profile.save(update_fields=['account'])
                    choices.append({'service_id': service.pk, 'support_contact_id': card.pk, 'provider_id': account.pk,
                                    'client_request_id': f'book-order-payment-{len(choices)}'})
                    provider_tokens.append(issue_account_tokens(account)[0])
                checkout[store.slug] = choices
                staff_token, _ = issue_account_tokens(staff)
                buyer_token, _ = issue_account_tokens(boss)
            operator = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {staff_token}')
            charged = operator.post('/api/admin/wallets/recharge/', {'account_id': boss.pk, 'amount': 1000,
                'gift_amount': 0, 'trade_no': 'book-order-initial-recharge', 'client_request_id': 'book-order-recharge'}, format='json')
            self.assertEqual(charged.data['code'], 0, charged.data)
            clients[store.slug] = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {buyer_token}')
            provider_token = provider_tokens[0 if store == left else 1]
            provider_client = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {provider_token}')
            readers[store.slug] = ((clients[store.slug], '/api/orders/orders/'),
                                   (provider_client, '/api/orders/orders/'), (operator, '/api/admin/orders/'))

        original, fresh = checkout[left.slug]
        owner = clients[left.slug]
        old = owner.post(create_path, original, format='json')
        self.assertEqual(old.data['code'], 0, old.data)
        resolve = create_path + 'resolve/'
        sealed = {**fresh, 'client_request_id': 'book-order-sealed'}
        seal_request = {'client_request_id': sealed['client_request_id'], 'payload': sealed}
        seal = owner.post(resolve, seal_request, format='json')
        self.assertEqual(seal.data['data']['status'], 'SEALED')
        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-order-cutover'))
        pending = owner.post(create_path, fresh, format='json')
        self.assertEqual((pending.status_code, pending.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), pending.data)
        replay = owner.post(create_path, original, format='json')
        self.assertEqual((replay.data.get('errorCode'), replay.data.get('fundResult')), ('FUND_ALREADY_PROCESSED', old.data))
        with patch('orders.views.get_wallet', side_effect=AssertionError('原回执核对不能打开或改绑钱包')):
            recovered = owner.post(resolve, {'client_request_id': original['client_request_id'], 'payload': original}, format='json')
            restored_seal = owner.post(resolve, seal_request, format='json')
        self.assertEqual((recovered.data['data']['status'], recovered.data['data']['fundResult']), ('COMMITTED', old.data))
        self.assertEqual(restored_seal.data, seal.data)
        conflict = owner.post(resolve, {'client_request_id': original['client_request_id'],
            'payload': {**original, 'provider_id': fresh['provider_id']}}, format='json')
        self.assertEqual((conflict.status_code, conflict.data.get('errorCode')), (409, 'REQUEST_ID_CONFLICT'), conflict.data)
        unsealed = owner.post(resolve, {'client_request_id': fresh['client_request_id'], 'payload': fresh}, format='json')
        self.assertEqual((unsealed.status_code, unsealed.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), unsealed.data)
        other = clients[right.slug].post(create_path, checkout[right.slug][1], format='json')
        self.assertEqual(other.data['code'], 0, other.data)

        with store_context(left):
            self.assertFalse(IdempotencyKey.objects.filter(account=buyers[left.slug], request_id=fresh['client_request_id']).exists())
            self.assertEqual(Order.objects.count(), 1)
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(account=buyers[left.slug]), (850, 10))
            self.assertTrue(convert_live_wallets(pause_request_id='book-order-cutover')['changed'])
            self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(account=buyers[left.slug]), (8500, 100))
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
            with store_context(left):
                with self.assertRaisesMessage(ValueError, '三端金额契约尚未切换'):
                    resume_wallet_writes('book-order-cutover', expected_coin_units=100)
                self.assertTrue(WalletBookWriteGate.objects.get(pk=1).paused)
                self.assertIsNone(WalletBookPause.objects.get(pk='book-order-cutover').resumed_at)
            with store_context(right):
                self.assertTrue(pause_wallet_writes('legacy-book-recovery'))
                self.assertTrue(resume_wallet_writes('legacy-book-recovery', expected_coin_units=10))
            denied = owner.post(create_path, fresh, format='json')
            self.assertEqual((denied.status_code, denied.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), denied.data)
            replay = owner.post(create_path, original, format='json')
            self.assertEqual(replay.data.get('fundResult'), old.data)
        for store, order_response, expected in ((left, old, (1500, 100)), (right, other, (150, 10))):
            order_id = order_response.data['data']['id']
            for reader, route in readers[store.slug]:
                loaded = reader.get(f'{route}{order_id}/')
                self.assertEqual(loaded.data['code'], 0, loaded.data)
                detail = loaded.data['data']
                self.assertEqual((detail['amount'], detail.get('coin_units_per_coin', 10)), expected)
            dashboard = readers[store.slug][-1][0].get('/api/admin/dashboard/stats')
            self.assertEqual(dashboard.data['code'], 0, dashboard.data)
            stats = dashboard.data['data']
            self.assertEqual((stats['order_amount_total'], stats['order_coin_units_per_coin']), expected)
            self.assertEqual(stats['paid_amount_total'], expected[0])
            self.assertEqual(stats['daily_new_orders'][-1]['net_amount'], expected[0])
            self.assertEqual(stats['recent_orders'][0]['amount'], expected[0])
        with store_context(left):
            self.assertTrue(resume_wallet_writes('book-order-cutover', expected_coin_units=100))
            with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
                self.assertFalse(resume_wallet_writes('book-order-cutover', expected_coin_units=100))
        current = owner.post(create_path, {**fresh, 'expected_amount': 1500, 'coin_units_per_coin': 100}, format='json')
        self.assertEqual(current.data['code'], 0, current.data)
        for store, expected, ending in ((left, [(-150, 10), (-1500, 100)], (7000, 100)),
                                         (right, [(-150, 10)], (850, 10))):
            with store_context(store):
                paid = Transaction.objects.filter(wallet__account=buyers[store.slug], tx_type='PAY').order_by('pk')
                self.assertEqual(list(paid.values_list('amount', 'coin_units_per_coin')), expected)
                self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(account=buyers[store.slug]), ending)
                self.assertEqual(PointFundingLot.objects.values_list('remaining', 'coin_units_per_coin').get(account=buyers[store.slug]), ending)

    def test_staff_paid_prestart_reassignment_respects_store_pause_and_keeps_original_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.db import close_old_connections, connections
        from rest_framework.test import APIClient

        from orders.tests.test_prestart_handoff import PrestartHandoffTest
        from site_messages.models import PrestartHandoffNotice
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            PRESTART_HANDOFF_ENABLED=True, PRESTART_HANDOFF_NOTICE_RECOVERY_ENABLED=True,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT=False,
            BOSS_FUNDING_SELECTION_ENABLED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
            CELERY_TASK_ALWAYS_EAGER=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club']))
        for store, host in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        for store, host in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            with self.subTest(store=store.slug), store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                self.assertTrue(pause_wallet_writes('prestart-handoff-prepare'))
                self.assertTrue(convert_live_wallets(pause_request_id='prestart-handoff-prepare')['changed'])
                self.assertTrue(resume_wallet_writes('prestart-handoff-prepare', expected_coin_units=100))
                fixture = PrestartHandoffTest(
                    methodName='test_precise_reassignment_can_return_to_original_provider_without_rewriting_the_original_split')
                self.addCleanup(fixture.doCleanups)
                fixture.client = APIClient(HTTP_HOST=host)
                fixture.setUp()

                def observe(execute, sql, params, many, context):
                    self.assertNotIn(sql.lstrip().split(maxsplit=1)[0].upper(), ('INSERT', 'UPDATE', 'DELETE', 'REPLACE'))
                    self.assertFalse(sql.rstrip().upper().endswith('FOR UPDATE'))
                    return execute(sql, params, many, context)

                def denied_after_revocation(path, payload, target, action):
                    role = fixture.admin.admin_membership.roles.get()
                    permissions = role.permissions

                    def revoke():
                        close_old_connections()
                        try:
                            with store_context(store):
                                type(role).objects.filter(pk=role.pk).update(
                                    permissions=[permission for permission in permissions if permission != 'order:dispatch'])
                        finally:
                            close_old_connections()

                    with ThreadPoolExecutor(max_workers=1) as worker:
                        def act_then_revoke(*args, **kwargs):
                            result = action(*args, **kwargs)
                            worker.submit(revoke).result(timeout=10)
                            return result

                        try:
                            with patch(target, side_effect=act_then_revoke):
                                denied = fixture.client.post(path, payload, format='json')
                            self.assertEqual(denied.status_code, 403, denied.data)
                        finally:
                            type(role).objects.filter(pk=role.pk).update(permissions=permissions)

                def check_pause(order, path, pending, *, original=None):
                    other = next(item for item in self.stores if item.slug != store.slug)
                    state = (order.prestart_handoffs.count(), order.transactions.count(), order.precise_settlement.shares.count(),
                             PrestartHandoffNotice.objects.filter(status_log__order=order).count())
                    pause_id = pending['client_request_id']
                    self.assertTrue(pause_wallet_writes(pause_id))
                    try:
                        with store_context(other):
                            self.assertFalse(WalletBookWriteGate.objects.filter(pk=1, paused=True).exists())
                        with connections[store.database_alias].execute_wrapper(observe):
                            denied = fixture.client.post(path, pending, format='json')
                            self.assertEqual((denied.status_code, denied.data.get('errorCode')),
                                             (503, 'WALLET_BOOK_WRITE_PAUSED'), denied.data)
                            if original:
                                payload, receipt = original
                                replay = fixture.ok(fixture.client.post(path, payload, format='json'))
                                self.assertEqual(replay['prestart_handoff_receipt'], receipt)
                                conflict = fixture.client.post(path, {**payload, 'reason': '变更原改派原因'}, format='json')
                                self.assertEqual((conflict.status_code, conflict.data.get('errorCode')),
                                                 (409, 'PRESTART_HANDOFF_REQUEST_CONFLICT'), conflict.data)
                        if original and store == self.stores[0]:
                            from orders.precise_prestart_handoff import replay
                            denied_after_revocation(path, payload, 'orders.precise_prestart_handoff.replay', replay)
                        self.assertEqual((order.prestart_handoffs.count(), order.transactions.count(),
                                          order.precise_settlement.shares.count(),
                                          PrestartHandoffNotice.objects.filter(status_log__order=order).count()), state)
                    finally:
                        self.assertTrue(resume_wallet_writes(pause_id, expected_coin_units=100))
                    if not original and store == self.stores[0]:
                        from orders.financial_lock import lock_order_money
                        denied_after_revocation(path, pending, 'orders.financial_lock.lock_order_money', lock_order_money)
                        self.assertFalse(order.prestart_handoffs.exists())

                fixture.exercise_precise_prestart_handoff(return_initial=True, check_book_pause=check_pause)

    def test_staff_prestart_refund_respects_store_pause_and_keeps_original_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from console.models import AdminMembership
        from engagement.models import DefaultPaymentSource
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.models import Order, OrderRefund
        from stores.db import transaction
        from stores.models import StoreDomain
        from wallet.book_write_gate import admit_wallet_write, lock_wallet_book_gate
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=True, REQUIRE_RECHARGE_PROOF=True,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))

        def create_order(fixture, key):
            fixture.login(fixture.boss)
            result = fixture.ok(fixture.client.post('/api/orders/create/', {
                'service_id': fixture.service.pk, 'provider_id': fixture.accounts[fixture.provider.pk].pk,
                'support_contact_id': fixture.card.pk, 'client_request_id': key,
            }, format='json'))
            fixture.login(fixture.admin)
            return result['id']

        def refund_request(fixture, order_id, key):
            quote = fixture.ok(fixture.client.get(f'/api/admin/orders/{order_id}/refund-preview/'))
            return {'reason': '隔离开工前原路全退', 'client_request_id': key, 'plan_token': quote['plan_token'],
                    'refund_amount': quote['refund_amount'], 'coin_units_per_coin': quote.get('coin_units_per_coin', 10)}

        tenants = {}
        original_id = original_body = original_receipt = None
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_order_matures_once_and_all_roles_see_settlement')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                fixture.setUp()
                role = fixture.admin.admin_membership.roles.get()
                role.permissions = [*role.permissions, 'dashboard:view']
                role.save(update_fields=['permissions'])
                fixture.ok(fixture.recharge(trade_no='book-refund-recharge', request_id='book-refund-recharge'))
                if store == left:
                    original_id = create_order(fixture, 'book-refund-old-order')
                    original_body = refund_request(fixture, original_id, 'book-refund-original')
                    fixture.ok(fixture.client.post(f'/api/admin/orders/{original_id}/refund/', original_body, format='json'))
                    original_receipt = OrderRefund.objects.get(order_id=original_id).customer_transaction_id
                pending_id = create_order(fixture, 'book-refund-next-order')
                pending_body = refund_request(fixture, pending_id, 'book-refund-next')
                tenants[store.slug] = (fixture, pending_id, pending_body)

        fixture, order_id, pending = tenants[left.slug]
        admin_path = f'/api/admin/orders/{order_id}/refund/'
        legacy_path = f'/api/orders/orders/{order_id}/refund/'
        old_path = f'/api/admin/orders/{original_id}/refund/'
        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-refund-cutover'))
        blocked = fixture.client.post(admin_path, pending, format='json')
        self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        with override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=False):
            blocked = fixture.client.post(legacy_path, pending, format='json')
        self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        self.assertEqual(fixture.client.post(old_path, original_body, format='json').data.get('code'), 0)
        wrong = fixture.client.post(old_path, {**original_body, 'reason': '隔离变更原退款原因'}, format='json')
        self.assertEqual((wrong.data.get('code'), wrong.data.get('errorCode')), (409, 'REFUND_REQUEST_CONFLICT'))

        other, other_id, other_body = tenants[right.slug]
        other.ok(other.client.post(f'/api/orders/orders/{other_id}/refund/', other_body, format='json'))
        with store_context(left):
            self.assertFalse(OrderRefund.objects.filter(order_id=order_id).exists())
            self.assertEqual(Order.objects.get(pk=order_id).status, 'GRABBED')
            source = DefaultPaymentSource.objects.get(snapshot__order_id=original_id)
            DefaultPaymentSource.objects.filter(pk=source.pk).update(refunded_amount=0)
        damaged = fixture.client.post(old_path, original_body, format='json')
        self.assertEqual((damaged.status_code, damaged.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'), damaged.data)
        with store_context(left):
            DefaultPaymentSource.objects.filter(pk=source.pk).update(refunded_amount=source.amount)
            OrderRefund.objects.filter(order_id=original_id).update(amount=9990)
        damaged = fixture.client.post(old_path, original_body, format='json')
        self.assertEqual((damaged.status_code, damaged.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'), damaged.data)
        with store_context(left):
            OrderRefund.objects.filter(order_id=original_id).update(amount=10000)
            self.assertTrue(convert_live_wallets(pause_request_id='book-refund-cutover')['changed'])
            self.assertTrue(resume_wallet_writes('book-refund-cutover', expected_coin_units=100))

        current = refund_request(fixture, order_id, pending['client_request_id'])
        self.assertEqual((current['refund_amount'], current['coin_units_per_coin']), (100000, 100))
        entered = Event()

        def observe_admission():
            entered.set()
            admit_wallet_write()

        def request_while_waiting():
            try:
                return fixture.client.post(admin_path, current, format='json')
            finally:
                connections.close_all()

        with patch('wallet.book_write_gate.admit_wallet_write', side_effect=observe_admission):
            with ThreadPoolExecutor(max_workers=1) as worker:
                with store_context(left), transaction.atomic():
                    lock_wallet_book_gate(exclusive=True)
                    waiting = worker.submit(request_while_waiting)
                    self.assertTrue(entered.wait(10), '退款请求未到达钱包门禁')
                    self.assertFalse(waiting.done())
                    AdminMembership.objects.filter(user=fixture.admin).update(is_active=False)
                revoked = waiting.result(timeout=10)
        self.assertEqual(revoked.status_code, 403, revoked.data)
        with store_context(left):
            self.assertFalse(OrderRefund.objects.filter(order_id=order_id).exists())
            AdminMembership.objects.filter(user=fixture.admin).update(is_active=True)
        fixture.ok(fixture.client.post(admin_path, current, format='json'))
        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-refund-recovery'))
        fixture.ok(fixture.client.post(old_path, original_body, format='json'))
        fixture.ok(fixture.client.post(admin_path, current, format='json'))
        for reader, expected in ((fixture, (200000, 100)), (other, (10000, 10))):
            dashboard = reader.ok(reader.client.get('/api/admin/dashboard/stats'))
            self.assertEqual((dashboard['today_refund_amount'], dashboard['order_coin_units_per_coin']), expected)
        for store, paid_order, refund_amount, units in ((left, order_id, 100000, 100), (right, other_id, 10000, 10)):
            with store_context(store):
                order = Order.objects.get(pk=paid_order)
                refund = OrderRefund.objects.get(order=order)
                old_debit = order.transactions.get(tx_type='PAY')
                source = DefaultPaymentSource.objects.get(snapshot__order=order)
                self.assertEqual((old_debit.amount, old_debit.coin_units_per_coin), (-10000, 10))
                self.assertEqual((refund.amount, refund.customer_transaction.amount,
                                  refund.customer_transaction.coin_units_per_coin), (10000, refund_amount, units))
                self.assertEqual((source.amount, source.refunded_amount, source.snapshot.coin_units_per_coin), (10000, 10000, 10))
                self.assertEqual(refund.customer_transaction.wallet.balance, 21000 * (units // 10))
                self.assertEqual(order.status_logs.filter(action='REFUND', to_status='CANCELLED').count(), 1)
                if store == left:
                    old_tx = OrderRefund.objects.get(order_id=original_id).customer_transaction
                    self.assertEqual((old_tx.pk, old_tx.amount, old_tx.coin_units_per_coin), (original_receipt, 10000, 10))

    def test_staff_dispatch_waits_for_wallet_book_resume_and_preserves_receipt(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from engagement.services import config
        from orders.models import Order
        from orders.tests.factories import make_console_user, make_service
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=True,
            PRESTART_SCOPE_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_COMMITTED_OPENING_ENABLED=True,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False))
        path = '/api/admin/orders/dispatch/'
        tenants = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            buyer = GiftLifecycleMySQLTest._store(self, store, host)['boss']
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                config()
                user = make_console_user(['order:view', 'order:dispatch'])
                staff = get_or_create_account_for_legacy_user(user)
                user.admin_membership.account = staff
                user.admin_membership.save(update_fields=['account'])
                token, _ = issue_account_tokens(staff)
                service = make_service(price=150, commission_rate=7)
            tenants[store.slug] = (APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}'), buyer, staff,
                                   {'service_id': service.pk, 'customer_id': buyer.pk})
        operator, buyer, actor, selection = tenants[left.slug]
        original = {**selection, 'client_request_id': 'book-staff-order-original', 'expected_amount': 150,
                    'coin_units_per_coin': 10}
        fresh = {**original, 'client_request_id': 'book-staff-order-next'}
        old = operator.post(path, original, format='json')
        self.assertEqual(old.data['code'], 0, old.data)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-staff-checkout'))
        paused = operator.post(path, fresh, format='json')
        self.assertEqual((paused.status_code, paused.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
        replayed = operator.post(path, original, format='json')
        self.assertEqual((replayed.data.get('errorCode'), replayed.data.get('fundResult')), ('FUND_ALREADY_PROCESSED', old.data))
        other, other_buyer, _, other_selection = tenants[right.slug]
        other_result = other.post(path, {**fresh, **other_selection}, format='json')
        self.assertEqual(other_result.data['code'], 0, other_result.data)
        with store_context(left):
            self.assertFalse(IdempotencyKey.objects.filter(account=actor, request_id=fresh['client_request_id']).exists())
            self.assertEqual(Order.objects.filter(customer_account=buyer).count(), 1)
            self.assertTrue(convert_live_wallets(pause_request_id='book-staff-checkout')['changed'])
            self.assertTrue(resume_wallet_writes('book-staff-checkout', expected_coin_units=100))
        accepted = operator.post(path, {**fresh, 'expected_amount': 1500, 'coin_units_per_coin': 100}, format='json')
        self.assertEqual(accepted.data['code'], 0, accepted.data)
        for store, account, expected, ending in ((left, buyer, [(-150, 10), (-1500, 100)], (997000, 100)),
                                                  (right, other_buyer, [(-150, 10)], (99850, 10))):
            with store_context(store):
                paid = Transaction.objects.filter(wallet__account=account, tx_type='PAY').order_by('pk')
                self.assertEqual(list(paid.values_list('amount', 'coin_units_per_coin')), expected)
                self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(account=account), ending)
                self.assertEqual(PointFundingLot.objects.values_list('remaining', 'coin_units_per_coin').get(account=account), ending)

    def test_reservation_conversion_waits_for_wallet_book_and_preserves_receipt(self):
        from concurrent.futures import ThreadPoolExecutor
        from datetime import timedelta
        from tempfile import TemporaryDirectory
        from threading import Event, current_thread
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from console.reservation_deadlines import save_deadlines
        from engagement.default_funding_refunds import verified_sources
        from engagement.funding_wallet import funding_quote
        from engagement.models import DefaultPaymentPointsSnapshot
        from engagement.services import config
        from orders.models import Order, Reservation
        from orders.tests.factories import make_console_user, make_provider, make_service, make_user, make_wallet
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=True,
            PRESTART_SCOPE_SNAPSHOT_ENABLED=True, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        path = '/api/orders/reservations/'
        start = (timezone.now() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        tenants = {}
        for store, host, booking_count in ((left, 'sl.esports.club', 2), (right, 'xa.esports.club', 1)):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                config()
                save_deadlines(30, 60, 0, lambda *_: None)
                boss_user = make_user()
                boss = get_or_create_account_for_legacy_user(boss_user)
                wallet = make_wallet(boss_user, balance=100000)
                wallet.account = boss
                wallet.save(update_fields=['account'])
                PointFundingLot.objects.create(account=boss, source_key='reservation-book-principal', kind='PREPAID', remaining=100000)
                provider_user = make_provider(deposit_mode='EARNINGS')
                provider = get_or_create_account_for_legacy_user(provider_user)
                profile = provider_user.escort_profile
                profile.account = provider
                profile.save(update_fields=['account'])
                make_wallet(provider_user, balance=0)
                staff_user = make_console_user(['order:view', 'order:dispatch'])
                staff = get_or_create_account_for_legacy_user(staff_user)
                staff_user.admin_membership.account = staff
                staff_user.admin_membership.save(update_fields=['account'])
                owner, companion, operator = [APIClient(HTTP_HOST=host,
                    HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0]) for account in (boss, provider, staff)]
                service = make_service(price=150, price_unit='小时', commission_rate=7)
            bookings = []
            for index in range(booking_count):
                begins = start + timedelta(hours=index * 2)
                created = owner.post(path, {'service_id': service.pk, 'provider_account_id': provider.pk,
                    'start_time': begins.isoformat(), 'end_time': (begins + timedelta(hours=1)).isoformat()}, format='json')
                self.assertEqual(created.data['code'], 0, created.data)
                booking_path = f"{path}{created.data['data']['id']}/"
                confirmed = companion.post(booking_path + 'confirm/', {}, format='json')
                self.assertEqual(confirmed.data['code'], 0, confirmed.data)
                bookings.append(booking_path)
            tenants[store.slug] = (owner, operator, boss, staff, bookings)

        def payload(client, booking, key):
            quote = client.get(booking + 'quote/')
            self.assertEqual(quote.data.get('code'), 0, quote.data)
            data = quote.data['data']
            return {'client_request_id': key, 'expected_amount': data['amount'], 'expected_service': data['service'],
                    'coin_units_per_coin': data.get('coin_units_per_coin', 10)}

        owner, operator, boss, staff, (original_booking, next_booking) = tenants[left.slug]
        original = payload(owner, original_booking, 'book-reservation-original')
        accepted = owner.post(original_booking + 'convert/', original, format='json')
        self.assertEqual(accepted.data['code'], 0, accepted.data)
        fresh = payload(operator, next_booking, 'book-reservation-next')
        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-reservation-checkout'))
        for client in (operator, owner):
            blocked = client.post(next_booking + 'convert/', fresh, format='json')
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        recovered = owner.post(original_booking + 'convert/', original, format='json')
        self.assertEqual((recovered.data.get('errorCode'), recovered.data.get('fundResult')),
                         ('FUND_ALREADY_PROCESSED', accepted.data))

        _, other_operator, other_boss, _, (other_booking,) = tenants[right.slug]
        other = other_operator.post(other_booking + 'convert/', payload(other_operator, other_booking, fresh['client_request_id']),
                                    format='json')
        self.assertEqual(other.data.get('code'), 0, other.data)
        with store_context(left):
            self.assertEqual(Order.objects.filter(customer_account=boss).count(), 1)
            pending = Reservation.objects.get(customer_account=boss, status='CONFIRMED')
            self.assertFalse(pending.clock_receipts.filter(action='CONVERT_CHECK').exists())
            self.assertFalse(IdempotencyKey.objects.filter(account=staff, request_id=fresh['client_request_id']).exists())

        wallet_read, continue_reading = Event(), Event()

        def before_funding(wallet, *args, **kwargs):
            if current_thread().name.startswith('reservation-quote'):
                wallet_read.set()
                if not continue_reading.wait(10):
                    raise TimeoutError('预约报价本金读取等待超时')
            return funding_quote(wallet, *args, **kwargs)

        def fetch_original_quote():
            try:
                return operator.get(next_booking + 'quote/')
            finally:
                connections.close_all()

        with patch('engagement.funding_wallet.funding_quote', side_effect=before_funding):
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix='reservation-quote') as worker:
                read_pending = worker.submit(fetch_original_quote)
                try:
                    self.assertTrue(wallet_read.wait(10))
                    with store_context(left):
                        self.assertTrue(convert_live_wallets(pause_request_id='book-reservation-checkout')['changed'])
                        self.assertTrue(resume_wallet_writes('book-reservation-checkout', expected_coin_units=100))
                finally:
                    continue_reading.set()
                original_quote = read_pending.result(timeout=10)
        self.assertEqual(original_quote.data.get('code'), 0, original_quote.data)
        old_amounts = original_quote.data['data']
        self.assertEqual((old_amounts['wallet_balance'], old_amounts['prepaid_balance'], old_amounts['amount'],
                          old_amounts.get('coin_units_per_coin', 10)), (99850, 99850, 150, 10))

        with store_context(left):
            buyer_wallet_id = Wallet.objects.get(account=boss).pk
            Wallet.objects.filter(pk=buyer_wallet_id).update(account=None)
        owner_quote = owner.get(next_booking + 'quote/')
        self.assertEqual(owner_quote.data.get('code'), 0, owner_quote.data)
        amounts = owner_quote.data['data']
        self.assertEqual((amounts['wallet_balance'], amounts['prepaid_balance'], amounts['amount'],
                          amounts['coin_units_per_coin']), (998500, 998500, 1500, 100))
        with store_context(left):
            self.assertIsNone(Wallet.objects.get(pk=buyer_wallet_id).account_id)

        stale = operator.post(next_booking + 'convert/', fresh, format='json')
        self.assertEqual((stale.status_code, stale.data.get('errorCode')), (409, 'WALLET_UNIT_CHANGED'), stale.data)
        current = payload(operator, next_booking, fresh['client_request_id'])
        self.assertEqual((current['expected_amount'], current['coin_units_per_coin']), (1500, 100))
        self.assertEqual(current['expected_service'], fresh['expected_service'])
        paid = operator.post(next_booking + 'convert/', current, format='json')
        self.assertEqual(paid.data.get('code'), 0, paid.data)
        with store_context(left):
            order = Order.objects.get(pk=paid.data['data']['order']['id'])
            snapshot = DefaultPaymentPointsSnapshot.objects.get(order=order)
            sources = verified_sources(order, snapshot, lock=False)
            self.assertEqual([(row.amount, row.allocation.lot.coin_units_per_coin) for row in sources], [(1500, 100)])
            self.assertTrue(pause_wallet_writes('book-reservation-recovery'))
        recovered = operator.post(next_booking + 'convert/', current, format='json')
        self.assertEqual(recovered.data.get('fundResult'), paid.data)
        different = operator.post(next_booking + 'convert/', {**current, 'expected_amount': 1600}, format='json')
        self.assertEqual(different.data.get('errorCode'), 'REQUEST_ID_CONFLICT')

        for store, account, expected, ending in ((left, boss, [(-150, 10), (-1500, 100)], (997000, 100)),
                                                  (right, other_boss, [(-150, 10)], (99850, 10))):
            with store_context(store):
                debits = Transaction.objects.filter(wallet__account=account, tx_type='PAY').order_by('pk')
                self.assertEqual(list(debits.values_list('amount', 'coin_units_per_coin')), expected)
                self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(account=account), ending)
                self.assertEqual(PointFundingLot.objects.values_list('remaining', 'coin_units_per_coin').get(account=account), ending)

    def test_ordinary_addon_completion_replays_under_the_wallet_gate_in_two_stores(self):
        self._exercise_ordinary_addon_cutover()

    def test_ordinary_handover_after_main_refund_replays_under_the_wallet_gate_in_two_stores(self):
        self._exercise_ordinary_addon_cutover(handover=True)

    def test_ordinary_handover_after_main_refund_settles_into_converted_wallets_in_two_stores(self):
        self._exercise_ordinary_addon_cutover(handover=True, settle_after_cutover=True)

    def test_two_ordinary_addons_with_one_handover_settle_after_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, mixed_addons=True)

    def test_two_ordinary_addons_keep_paid_first_seat_across_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, mixed_addons=True, cutover_after_first=True)

    def test_two_ordinary_addons_with_separate_handovers_settle_after_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, both_handovers=True)

    def test_two_separate_ordinary_handovers_keep_paid_first_seat_across_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, both_handovers=True, cutover_after_first=True)

    def test_pending_second_ordinary_addon_handover_resumes_after_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, both_handovers=True, pending_at_cutover=True)

    def test_same_paid_addon_can_return_to_its_original_provider_across_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, pending_at_cutover=True, return_same_addon=True)

    def test_ordinary_handover_settles_remaining_seat_after_wallet_cutover_in_two_stores(self):
        self._exercise_ordinary_addon_cutover(handover=True, cutover_after_first=True)

    def test_ordinary_handover_keeps_first_seat_earnings_deposit_across_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, cutover_after_first=True, first_earnings_deposit=True)

    def test_ordinary_handover_keeps_first_seat_refund_gap_repayment_across_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, cutover_after_first=True, prior_gap_amounts=(1000,))

    def test_ordinary_handover_keeps_multi_gap_partial_repayment_across_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, cutover_after_first=True, prior_gap_amounts=(500, 3900, 3900))

    def test_ordinary_handover_keeps_gap_repayment_and_earnings_deposit_across_wallet_cutover(self):
        self._exercise_ordinary_addon_cutover(handover=True, cutover_after_first=True,
                                             first_earnings_deposit=True, prior_gap_amounts=(1000,))

    def _exercise_ordinary_addon_cutover(self, *, handover=False, settle_after_cutover=False, cutover_after_first=False,
                                        first_earnings_deposit=False, prior_gap_amounts=(), mixed_addons=False,
                                        both_handovers=False, pending_at_cutover=False, return_same_addon=False):
        from contextlib import contextmanager, nullcontext
        from datetime import timedelta
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from uuid import uuid4

        from django.db import transaction
        from rest_framework.test import APIClient

        from console.models import AdminAuditLog
        from orders.models import OrderAddonCompletion, OrderAddonHandover, OrderAddonFundingReleaseRun
        from orders.tests.test_ordinary_addon_production_refund import OrdinaryAddonProductionRefundMySQLRaceTest
        from orders.tests.test_ordinary_refund_without_addon_funding import OrdinaryRefundWithoutAddonFundingTest
        from stores.models import StoreDomain
        from stores.test_platform_pass_repayment import PlatformPassRepaymentTests
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        scenario = {**OrdinaryRefundWithoutAddonFundingTest._overridden_settings,
            'ORDINARY_SERVICE_FUNDING_ENABLED': True, 'SERVICE_POINTS_CHECKOUT_TESTING': False,
            'ORDINARY_FOLLOWUP_MYSQL_ENABLED': True, 'NEGOTIATION_FOLLOWUP_ENABLED': True,
            'SERVICE_ORDINARY_FUNDING_TESTING': False, 'SERVICE_POINTS_FUNDING_TESTING': False,
            'ADDON_PAYMENT_INTERNAL_TESTING': False, 'ADDON_ORDER_FUNDING_INTERNAL_TESTING': False,
            'ADDON_SETTLEMENT_INTERNAL_TESTING': False, 'ADDON_REFUND_EXECUTION_INTERNAL_TESTING': False,
            'ADDON_HANDOVER_INTERNAL_TESTING': False, 'ADDON_COMPLETION_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_FUNDING_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_NO_ADDON_FUNDING_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_SETTLEMENT_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_PERSON_POSTING_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_FINALIZE_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_RELEASE_INTERNAL_TESTING': False,
            'ORDINARY_REFUNDED_ADDON_COMPLETION_INTERNAL_TESTING': False,
            'STORE_DOMAIN_INDEX_DIR': self.enterContext(TemporaryDirectory()),
            'ALLOWED_HOSTS': ['sl.esports.club', 'xa.esports.club', 'admin.esports.club'],
            'WALLET_HUNDREDTHS_API_ENABLED': True, 'WALLET_BOOK_WRITE_GATE_ENABLED': False}
        if handover:
            scenario['RECEIPT_USAGE_LEDGER_ENABLED'] = True
        two_payments = mixed_addons or both_handovers
        if two_payments or return_same_addon:
            scenario['ORDINARY_REFUNDED_ADDON_HANDOVER_FUNDING_INTERNAL_TESTING'] = False
        self.enterContext(override_settings(**scenario))
        self.enterContext(patch('engagement.confirmation.notify_order_update'))

        def reject_writes(execute, sql, params, many, context):
            self.assertNotIn(sql.lstrip().split(maxsplit=1)[0].upper(), ('INSERT', 'UPDATE', 'DELETE', 'REPLACE'))
            return execute(sql, params, many, context)

        def replay(staff_path, body, decision_path, completion_id):
            record = OrderAddonCompletion.objects.get(pk=completion_id)
            order = record.payment.intent.order
            entries = list(order.transactions.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin'))
            self.assertIsNotNone(order.settled_at)
            WalletBookWriteGate.objects.get_or_create(pk=1)
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                pause = f'ordinary-completion-cutover-{record.pk}'
                self.assertTrue(pause_wallet_writes(pause))
                self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
                with (connections[store.database_alias].execute_wrapper(reject_writes),
                      connections['default'].execute_wrapper(reject_writes)):
                    fixture.login(fixture.admin)
                    original = fixture.ok(fixture.client.post(staff_path, body, format='json'))
                    self.assertEqual((original['id'], original['status'], original['completed_basis_raw'],
                                      original['coin_units_per_coin']), (record.pk, 'ACCEPTED', 1000, 10))
                    for actor in (fixture.boss, fixture.provider):
                        fixture.login(actor)
                        self.assertEqual(fixture.ok(fixture.client.post(decision_path, {'accepted': True}, format='json')), original)
                self.assertEqual(fixture.client.post(decision_path, {'accepted': False}, format='json').status_code, 400)
                with transaction.atomic(using=store.database_alias):
                    order.transactions.filter(tx_type='PAY').update(coin_units_per_coin=100)
                    self.assertEqual(fixture.client.post(decision_path, {'accepted': True}, format='json').status_code, 400)
                    transaction.set_rollback(True, using=store.database_alias)
                fixture.login(fixture.admin)
                changed = fixture.client.post(staff_path, {**body, 'completed_work': '变更原确认'}, format='json')
                self.assertEqual(changed.status_code, 400)
                new = fixture.client.post(staff_path, {**body, 'request_id': 'different-completion'}, format='json')
                self.assertEqual((new.status_code, new.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), new.data)
                self.assertEqual(list(order.transactions.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin')), entries)
                self.assertEqual(record.payment.completion_requests.count(), 1)
                self.assertEqual(AdminAuditLog.objects.filter(resource='addon-completion', object_id=str(record.pk)).count(), 1)
                self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
                print(f'{store.slug} order={order.pk} addon={record.payment_id} completion={record.pk}', flush=True)

        def verify_handover_creation(path, body, order_id):
            from club_accounts.models import ProviderLifecycleLock
            from engagement.settlement_lifecycle import provider_ids

            for account_id in provider_ids(order_id):
                ProviderLifecycleLock.objects.get_or_create(account_id=account_id)
            WalletBookWriteGate.objects.get_or_create(pk=1)
            pause = 'ordinary-handover-create-pause'
            ledger = Transaction.objects.count()
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                self.assertTrue(pause_wallet_writes(pause))
                for lifecycle in (False, True):
                    with (override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=lifecycle),
                          connections[store.database_alias].execute_wrapper(reject_writes),
                          connections['default'].execute_wrapper(reject_writes)):
                        response = fixture.client.post(path, body, format='json')
                    self.assertEqual((response.status_code, response.data.get('errorCode')),
                                     (503, 'WALLET_BOOK_WRITE_PAUSED'), response.data)
                self.assertFalse(OrderAddonHandover.objects.filter(request_id=body['request_id']).exists())
                self.assertEqual(Transaction.objects.count(), ledger)
                if settle_after_cutover:
                    self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
                self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100 if settle_after_cutover else 10))
                with override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True):
                    if settle_after_cutover:
                        stale = fixture.client.post(path, body, format='json')
                        self.assertEqual((stale.status_code, stale.data.get('errorCode')), (409, 'WALLET_UNIT_CHANGED'))
                        body = {**body, 'coin_units_per_coin': 100, 'retained_basis_raw': 4000}
                        inexact = fixture.client.post(path, {**body, 'retained_basis_raw': 4001}, format='json')
                        self.assertEqual(inexact.status_code, 400, inexact.data)
                        self.assertFalse(OrderAddonHandover.objects.filter(request_id=body['request_id']).exists())
                        from club_accounts.models import LegacyAccountMap

                        with (transaction.atomic(using=store.database_alias),
                              override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=False)):
                            LegacyAccountMap.objects.filter(account_id=body['target_provider_account_id']).delete()
                            unavailable = fixture.client.post(path, body, format='json')
                            self.assertEqual(unavailable.status_code, 400, unavailable.data)
                            self.assertFalse(OrderAddonHandover.objects.filter(request_id=body['request_id']).exists())
                            transaction.set_rollback(True, using=store.database_alias)
                        created = fixture.client.post(path, body, format='json')
                        data = fixture.ok(created)
                        self.assertEqual((data['coin_units_per_coin'], data['retained_basis_raw'],
                                          data['transferred_basis_raw']), (100, 4000, 6000))
                        self.assertEqual(fixture.ok(fixture.client.post(path, body, format='json')), data)
                        row = OrderAddonHandover.objects.get(pk=data['id'])
                        self.assertEqual((row.retained_basis, row.transferred_basis), (400, 600))
                        with (transaction.atomic(using=store.database_alias),
                              override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=False)):
                            OrderAddonHandover.objects.filter(pk=row.pk).update(request_coin_units_per_coin=None)
                            fixture.login(fixture.boss)
                            decision = path.replace('/api/admin/orders/', '/api/orders/orders/') + f'{row.pk}/decision/'
                            damaged = fixture.client.post(decision, {'accepted': True}, format='json')
                            self.assertEqual(damaged.status_code, 400, damaged.data)
                            self.assertFalse(row.decisions.exclude(accepted__isnull=True).exists())
                            transaction.set_rollback(True, using=store.database_alias)
                        fixture.login(fixture.admin)
                        return created
                    return fixture.client.post(path, body, format='json')

        def start_prior_order(service, prefix):
            from club_accounts.services import get_or_create_account_for_legacy_user
            from orders.tests.factories import make_user
            from orders.tests.test_release_flow import screenshot

            buyer = make_user()
            account = get_or_create_account_for_legacy_user(buyer)
            fixture.accounts[buyer.pk] = account
            fixture.ok(fixture.recharge(trade_no=f'{prefix}-deposit', request_id=f'{prefix}-recharge', account=account))
            fixture.login(buyer)
            order_id = fixture.ok(fixture.client.post('/api/orders/create/', {
                'service_id': service.pk, 'provider_id': fixture.accounts[fixture.provider.pk].pk,
                'support_contact_id': fixture.card.pk, 'client_request_id': f'{prefix}-order',
            }, format='json'))['id']
            fixture.login(fixture.provider)
            fixture.ok(fixture.client.post(f'/api/orders/orders/{order_id}/start/',
                {'entry_image': screenshot()}, format='multipart'))
            return order_id, buyer

        def post_first_earnings_deposit():
            from console.test_roi_payment_events import RoiPaymentEventsTest
            from engagement.confirmation import process_order
            from orders.tests.factories import make_service
            from wallet.club_rules import DEPOSIT_PERCENT_KEY, deposit_income_percent
            from wallet.models import SystemConfig
            from wallet.settlement_clocks import CONFIG_KEY, current_rules

            percent, rules = deposit_income_percent(), current_rules()
            SystemConfig.objects.update_or_create(key=DEPOSIT_PERCENT_KEY, defaults={'value': '100'})
            SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={'value': json.dumps({
                'version': rules['version'] + 1, 'aftersale_hours': 0, 'income_freeze_hours': 0})})
            try:
                service = make_service(name='原单抵实缴押金服务', price=2500, commission_rate=20)
                order_id, _ = start_prior_order(service, 'handover-earnings-deposit')
                RoiPaymentEventsTest.approve_fixture_report(fixture, order_id, complete=True)
                process_order(order_id)
            finally:
                SystemConfig.objects.filter(key=DEPOSIT_PERCENT_KEY).update(value=str(percent))
                SystemConfig.objects.filter(key=CONFIG_KEY).update(value=json.dumps(rules))
            income, debit, credit = Transaction.objects.filter(order_id=order_id,
                tx_type__in=('INCOME', 'DEPOSIT', 'DEPOSIT_INCOME')).order_by('pk')
            self.assertEqual((income.amount, debit.amount, credit.amount, credit.deposit_pair_id, debit.balance_after),
                             (2000, -2000, 2000, debit.pk, 0))
            self.assertTrue(all(entry.coin_units_per_coin == 10 for entry in (income, debit, credit)))
            fixture.provider.escort_profile.refresh_from_db()
            self.assertEqual(fixture.provider.escort_profile.deposit_paid, 2000)

        def post_prior_gaps():
            from console.test_roi_payment_events import RoiPaymentEventsTest
            from orders.tests.factories import make_service
            from wallet.models import RefundDepositDeficit

            price = 20000 if len(prior_gap_amounts) > 1 else 10000
            service = make_service(name='历史押金退款服务', price=price, commission_rate=20)
            older_orders = []
            for number, gap_amount in enumerate(prior_gap_amounts):
                prefix = f'handover-gap-{number}'
                older_order_id, buyer = start_prior_order(service, prefix)
                older_orders.append((older_order_id, buyer, gap_amount, prefix))
            gaps = []
            for older_order_id, buyer, gap_amount, prefix in older_orders:
                with patch.object(fixture, 'boss', buyer):
                    path, body = RoiPaymentEventsTest.accept_fixture_refund(fixture, older_order_id,
                        price * 4 // 5 + gap_amount, request_prefix=prefix)
                fixture.ok(fixture.client.post(path, body, format='json'))
                gap = RefundDepositDeficit.objects.get(refund__order_id=older_order_id)
                self.assertEqual((gap.source_kind, gap.amount, gap.remaining, gap.coin_units_per_coin),
                                 ('DIRECT', gap_amount, gap_amount, 10))
                gaps.append(gap)
            return gaps

        def convert_between_seats(order_id, payment_id, report):
            from common.mysql_test_support import mysql_settlement_time
            from engagement.confirmation import process_order
            from orders.models import Order, OrderAddonSettlement
            from orders.settlement import SettlementError
            from wallet.deposit_amounts import deposit_pool_balance
            from wallet.models import RefundDepositIncomeApplication, get_platform_wallet

            order = Order.objects.get(pk=order_id)
            due = report.submitted_at + timedelta(hours=order.service_freeze_hours, seconds=1)
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True):
                gaps = post_prior_gaps() if prior_gap_amounts else []
                if len(gaps) > 1:
                    earlier_gap = gaps.pop(0)
                    fixture.login(fixture.admin)
                    fixture.ok(fixture.client.post(f'/api/admin/escorts/{earlier_gap.profile_id}/deposit-topups/', {
                        'amount': 500, 'reason': '隔离验证先核清一笔旧缺口', 'reference': 'handover-gap-before-income',
                        'client_request_id': 'handover-gap-before-income'}, format='multipart'))
                    earlier_gap.refresh_from_db()
                    self.assertEqual(earlier_gap.remaining, 0)
                pool_before = deposit_pool_balance(get_platform_wallet())
                maturity = mysql_settlement_time(due) if gaps else patch('django.utils.timezone.now', return_value=due)
                with maturity:
                    process_order(order_id)
                order.refresh_from_db()
                self.assertIsNone(order.settled_at)
                first = order.points_settlement.persons.get()
                addon = OrderAddonSettlement.objects.get(payment_id=payment_id)
                self.assertEqual((first.income_transaction.amount, first.income_transaction.coin_units_per_coin,
                                  addon.income_transaction.amount, addon.income_transaction.coin_units_per_coin),
                                 (7000, 10, 320, 10))
                first_balance = 8120 if mixed_addons else 7640 if both_handovers else 7320
                if both_handovers:
                    self.assertCountEqual(OrderAddonSettlement.objects.filter(payment__intent__order=order)
                        .values_list('income_transaction__amount', 'income_transaction__coin_units_per_coin'),
                        [(320, 10), (320, 10)])
                repaid = 0
                if gaps:
                    main_application = RefundDepositIncomeApplication.objects.get(source_transaction=first.income_transaction)
                    addon_application = RefundDepositIncomeApplication.objects.get(source_transaction=addon.income_transaction)
                    self.assertEqual(list(main_application.repayments.order_by('pk').values_list('amount', flat=True)),
                                     [3900, 3100] if len(gaps) > 1 else [1000])
                    self.assertEqual(list(addon_application.repayments.values_list('amount', flat=True)),
                                     [320] if len(gaps) > 1 else [])
                    for gap in gaps:
                        gap.refresh_from_db()
                        self.assertEqual(gap.remaining, 480 if gap == gaps[-1] and len(gaps) > 1 else 0)
                        for repayment in gap.repayments.select_related('provider_transaction', 'store_transaction'):
                            self.assertEqual((repayment.provider_transaction.amount, repayment.store_transaction.amount,
                                              repayment.store_transaction.deposit_pair_id),
                                             (-repayment.amount, repayment.amount, repayment.provider_transaction_id))
                            repaid += repayment.amount
                    if not first_earnings_deposit:
                        self.assertEqual(deposit_pool_balance(get_platform_wallet()), pool_before + repaid)
                    first_balance -= repaid
                if first_earnings_deposit:
                    main_deposit = 3600 if gaps else 4200
                    earnings_deposit = main_deposit + 192
                    first_balance -= earnings_deposit
                    self.assertEqual(order.service_deposit_percent, 60)
                    regular_deposits = order.transactions.filter(remark__startswith='订单净收益抵扣押金')
                    self.assertCountEqual(regular_deposits.values_list('amount', 'coin_units_per_coin'),
                                          [(-main_deposit, 10), (main_deposit, 10), (-192, 10), (192, 10)])
                    self.assertEqual(first.report.provider.escort_profile.deposit_paid,
                                     earnings_deposit + (2000 if gaps else 0))
                    self.assertEqual(deposit_pool_balance(get_platform_wallet()), pool_before + repaid + earnings_deposit)
                with patch('django.utils.timezone.now', return_value=due + timedelta(minutes=1)):
                    pause = 'ordinary-handover-between-seats'
                    self.assertTrue(pause_wallet_writes(pause))
                    self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
                    self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
                self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(
                    pk=first.income_transaction.wallet_id), (first_balance * 10, 100))
                if first_earnings_deposit:
                    self.assertEqual(deposit_pool_balance(get_platform_wallet()), (pool_before + repaid + earnings_deposit) * 10)
                elif gaps:
                    self.assertEqual(deposit_pool_balance(get_platform_wallet()), (pool_before + repaid) * 10)
                if len(gaps) > 1 or (gaps and first_earnings_deposit):
                    return first_balance
                transactions = order.transactions.order_by('pk').values_list('pk', flat=True)
                original_ids = list(transactions)
                addon_credit = addon.income_transaction
                with patch('django.utils.timezone.now', return_value=due + timedelta(hours=4)):
                    if mixed_addons:
                        completion = OrderAddonCompletion.objects.get(payment__intent__order=order, status='ACCEPTED')
                        with transaction.atomic(using=store.database_alias):
                            late = first.settled_at + timedelta(seconds=1)
                            OrderAddonCompletion.objects.filter(pk=completion.pk).update(
                                provider_decided_at=late, accepted_at=late)
                            with self.assertRaises(SettlementError):
                                process_order(order_id)
                            self.assertEqual(list(transactions.all()), original_ids)
                            transaction.set_rollback(True, using=store.database_alias)
                        with transaction.atomic(using=store.database_alias):
                            type(completion.payment.intent).objects.filter(pk=completion.payment.intent_id).update(
                                request_hash='0' * 64)
                            with self.assertRaisesMessage(SettlementError, '原加购付款意图待核对'):
                                process_order(order_id)
                            self.assertEqual(list(transactions.all()), original_ids)
                            transaction.set_rollback(True, using=store.database_alias)
                    with transaction.atomic(using=store.database_alias):
                        order.transactions.filter(pk=addon_credit.pk).update(
                            coin_units_per_coin=100, amount=addon_credit.amount * 10,
                            balance_before=addon_credit.balance_before * 10,
                            balance_after=addon_credit.balance_after * 10)
                        with self.assertRaisesMessage(SettlementError, '加购收益流水待核对'):
                            process_order(order_id)
                        self.assertEqual(list(transactions.all()), original_ids)
                        transaction.set_rollback(True, using=store.database_alias)
                    if gaps:
                        gap = gaps[0]
                        with transaction.atomic(using=store.database_alias):
                            type(gap).objects.filter(pk=gap.pk).update(closed_at=due + timedelta(minutes=2))
                            with self.assertRaisesMessage(SettlementError, '原退款押金补回凭证待核对'):
                                process_order(order_id)
                            self.assertEqual(list(transactions.all()), original_ids)
                            self.assertIsNone(order.points_settlement.ordinary_refund_addon_evidence.wallet_cutover_id)
                            transaction.set_rollback(True, using=store.database_alias)
                        with transaction.atomic(using=store.database_alias):
                            original_credit_id = gap.refund.negotiation_execution.customer_transaction_id
                            self.assertEqual(Transaction.objects.filter(pk=original_credit_id).update(coin_units_per_coin=100), 1)
                            with self.assertRaisesMessage(SettlementError, '原退款押金补回凭证待核对'):
                                process_order(order_id)
                            self.assertEqual(list(transactions.all()), original_ids)
                            self.assertIsNone(order.points_settlement.ordinary_refund_addon_evidence.wallet_cutover_id)
                            transaction.set_rollback(True, using=store.database_alias)
                        return first_balance
                    with transaction.atomic(using=store.database_alias):
                        application = RefundDepositIncomeApplication.objects.get(source_transaction=addon_credit)
                        RefundDepositIncomeApplication.objects.filter(pk=application.pk).update(
                            available_amount=application.available_amount + 1)
                        with self.assertRaisesMessage(SettlementError, '换算前陪玩的押金补差凭证待核对'):
                            process_order(order_id)
                        self.assertEqual(list(transactions.all()), original_ids)
                        self.assertIsNone(order.points_settlement.ordinary_refund_addon_evidence.wallet_cutover_id)
                        transaction.set_rollback(True, using=store.database_alias)
                    if first_earnings_deposit:
                        with transaction.atomic(using=store.database_alias):
                            credit = order.transactions.get(tx_type='DEPOSIT_INCOME', amount=192)
                            Transaction.objects.filter(pk=credit.pk).update(deposit_business_cycle=None)
                            with self.assertRaisesMessage(SettlementError, '换算前的逐段收益押金配对待核对'):
                                process_order(order_id)
                            self.assertEqual(list(transactions.all()), original_ids)
                            self.assertIsNone(order.points_settlement.ordinary_refund_addon_evidence.wallet_cutover_id)
                            transaction.set_rollback(True, using=store.database_alias)
                        with transaction.atomic(using=store.database_alias):
                            credit = order.transactions.get(tx_type='DEPOSIT_INCOME', amount=192)
                            Transaction.objects.filter(pk__in=(credit.pk, credit.deposit_pair_id)).update(tx_type='ADJUST')
                            lock_order = []
                            provider_accounts = set(order.providers.values_list('provider_account_id', flat=True))

                            def record_lock(execute, sql, params, many, context):
                                if sql.rstrip().upper().endswith('FOR UPDATE'):
                                    table = sql.partition(' FROM ')[2].split(maxsplit=1)
                                    if (table and table[0] in ('`users_escortprofile`', '`wallet_wallet`')
                                            and provider_accounts.intersection(params or ())):
                                        lock_order.append(table[0])
                                return execute(sql, params, many, context)

                            with (override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=False),
                                  connections[store.database_alias].execute_wrapper(record_lock),
                                  self.assertRaisesMessage(SettlementError, '换算前陪玩的已缴押金与原账待核对')):
                                process_order(order_id)
                            self.assertEqual(lock_order[:3],
                                ['`users_escortprofile`', '`users_escortprofile`', '`wallet_wallet`'])
                            self.assertEqual(list(transactions.all()), original_ids)
                            self.assertIsNone(order.points_settlement.ordinary_refund_addon_evidence.wallet_cutover_id)
                            transaction.set_rollback(True, using=store.database_alias)
                return first_balance

        @contextmanager
        def convert_before_last_vote(original_id, handover_id, path):
            pause = 'ordinary-returned-addon-cutover' if return_same_addon else 'ordinary-two-addons-before-first-payout'
            WalletBookWriteGate.objects.get_or_create(pk=1)
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True):
                self.assertTrue(pause_wallet_writes(pause))
                denied = fixture.client.post(path, {'accepted': True}, format='json')
                self.assertEqual(denied.status_code, 503, denied.data)
                self.assertFalse(OrderAddonFundingReleaseRun.objects.filter(handover_id=handover_id).exists())
                self.assertEqual(OrderAddonHandover.objects.get(pk=handover_id).status, 'PENDING')
                original = OrderAddonHandover.objects.get(pk=original_id)
                replay_path = (f'/api/orders/orders/{original.payment.intent.order_id}/addons/payments/'
                               f'{original.payment_id}/handovers/{original.pk}/decision/')
                if return_same_addon:
                    with transaction.atomic(using=store.database_alias):
                        OrderAddonFundingReleaseRun.objects.create(handover_id=handover_id, required_amount=0,
                            allocated_before=0, released_amount=0, allocation_snapshot=[])
                        refused = fixture.client.post(replay_path, {'accepted': True}, format='json')
                        self.assertEqual(refused.status_code, 400, refused.data)
                        transaction.set_rollback(True, using=store.database_alias)
                with connections[store.database_alias].execute_wrapper(reject_writes):
                    replay = fixture.ok(fixture.client.post(replay_path, {'accepted': True}, format='json'))
                    self.assertEqual((replay['id'], replay['status'], replay['coin_units_per_coin']),
                                     (original_id, 'ACCEPTED', 10))
                self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
                if return_same_addon:
                    with connections[store.database_alias].execute_wrapper(reject_writes):
                        self.assertEqual(fixture.ok(fixture.client.post(replay_path, {'accepted': True}, format='json')),
                                         replay)
                self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
                yield

        def convert_after_handover(order_id, report):
            from engagement.confirmation import process_order
            from orders.settlement import SettlementError

            order = report.order
            self.assertEqual(order.pk, order_id)
            self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
            due = report.submitted_at + timedelta(hours=order.service_freeze_hours, seconds=1)
            if return_same_addon:
                from users.receipt_usage_models import PassReceiptUsageEvent
                from wallet.models import WalletBookPause

                cutover = WalletBookPause.objects.get(pk='ordinary-returned-addon-cutover')
                main_run = OrderAddonFundingReleaseRun.objects.get(negotiation__refund__order=order)
                releases = list(main_run.releases.order_by('amount'))
                self.assertEqual([row.amount for row in releases], [120, 180])
                release = releases[0]
                event = PassReceiptUsageEvent.objects.get(
                    request_key=f'ordinary-main-refund-release:{release.pk}')
                url = f'/api/admin/platform/pass-refund-repayments/{store.slug}/reconciliation'
                auth = {'HTTP_AUTHORIZATION': 'Bearer ' + finance.token}
                with (transaction.atomic(using=store.database_alias),
                      override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
                      patch('django.utils.timezone.now', return_value=due)):
                    PassReceiptUsageEvent.objects.filter(pk=event.pk).update(created_at=cutover.created_at)
                    with self.assertRaises(SettlementError):
                        process_order(order_id)
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                    platform = fixture.ok(finance.client.get(url, **auth))
                    self.assertEqual(platform['status'], 'REVIEW')
                    receipt = next(row['receipt'] for row in platform['claims']
                                   if row['receipt'] and row['receipt']['id'] == release.allocation.receipt_id)
                    self.assertIsNone(receipt['unallocated_amount'])
                    transaction.set_rollback(True, using=store.database_alias)
                platform = fixture.ok(finance.client.get(url, **auth))
                self.assertEqual(platform['status'], 'OK')
                receipt = next(row['receipt'] for row in platform['claims']
                               if row['receipt'] and row['receipt']['id'] == release.allocation.receipt_id)
                self.assertEqual(receipt['unallocated_amount'], 620)
                return
            pause = 'ordinary-two-addons-before-first-payout'
            if not pending_at_cutover:
                with (override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
                      patch('django.utils.timezone.now', return_value=due - timedelta(minutes=1))):
                    self.assertTrue(pause_wallet_writes(pause))
                    self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
                    self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
            if both_handovers:
                from users.receipt_usage_models import PassReceiptUsageEvent
                from wallet.models import WalletBookPause

                releases = OrderAddonFundingReleaseRun.objects.filter(handover__payment__intent__order=order).order_by('pk')
                self.assertEqual(list(releases.values_list(
                    'allocated_before', 'required_amount', 'released_amount')), [(300, 180, 120), (180, 60, 120)])
                sibling = releases.last()
                cutover = WalletBookPause.objects.get(pk=pause)
                event = PassReceiptUsageEvent.objects.get(
                    request_key=f'ordinary-refund-addon-handover-release:{sibling.releases.get().pk}')
                self.assertLessEqual(sibling.created_at, event.created_at)
                if pending_at_cutover:
                    self.assertLess(sibling.handover.created_at, cutover.created_at)
                    self.assertLessEqual(cutover.resumed_at, sibling.handover.accepted_at)
                    self.assertLess(sibling.handover.accepted_at, sibling.created_at)
                else:
                    self.assertLess(event.created_at, cutover.created_at)
                with (transaction.atomic(using=store.database_alias),
                      override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
                      patch('django.utils.timezone.now', return_value=due)):
                    releases.filter(pk=sibling.pk).update(ordinary_refund_hash='0' * 64)
                    with self.assertRaises(SettlementError):
                        process_order(order_id)
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                    transaction.set_rollback(True, using=store.database_alias)
                with (transaction.atomic(using=store.database_alias),
                      override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
                      patch('django.utils.timezone.now', return_value=due)):
                    PassReceiptUsageEvent.objects.filter(pk=event.pk).update(created_at=(
                        cutover.resumed_at if not pending_at_cutover else cutover.created_at))
                    with self.assertRaisesMessage(SettlementError, '原接替或补资释放时点待核对'):
                        process_order(order_id)
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                    transaction.set_rollback(True, using=store.database_alias)
                if pending_at_cutover:
                    with (transaction.atomic(using=store.database_alias),
                          override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
                          patch('django.utils.timezone.now', return_value=due)):
                        decision = sibling.handover.decisions.order_by('decided_at').first()
                        sibling.handover.decisions.filter(pk=decision.pk).update(decided_at=cutover.created_at)
                        with self.assertRaisesMessage(SettlementError, '原接替或补资释放时点待核对'):
                            process_order(order_id)
                        self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                        transaction.set_rollback(True, using=store.database_alias)
                return
            completion = OrderAddonCompletion.objects.get(payment__intent__order=order, status='ACCEPTED')
            with (override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
                  patch('django.utils.timezone.now', return_value=due - timedelta(seconds=30))):
                fixture.login(fixture.admin)
                completion_path = f'/api/admin/orders/{order_id}/addons/payments/{completion.payment_id}/completion/'
                revised = fixture.ok(fixture.client.post(completion_path, {
                    'request_id': 'two-addons-confirmation-correction', 'completed_work': '补记原陪玩已完成的项目'},
                    format='json'))
                decision_path = completion_path.replace('/api/admin/orders/', '/api/orders/orders/')
                for actor in (fixture.boss, fixture.provider):
                    fixture.login(actor)
                    fixture.ok(fixture.client.post(f'{decision_path}{revised["id"]}/decision/', {'accepted': True},
                                                   format='json'))
            completion.refresh_from_db()
            self.assertEqual(completion.status, 'SUPERSEDED')
            completion = OrderAddonCompletion.objects.get(pk=revised['id'], status='ACCEPTED')
            for model, pk, changes in (
                (Transaction, completion.payment.buyer_transaction_id, {'coin_units_per_coin': 100}),
                (type(completion.payment.intent), completion.payment.intent_id, {'request_hash': '0' * 64}),
                (OrderAddonCompletion, completion.pk, {'snapshot_hash': '0' * 64}),
            ):
                with (transaction.atomic(using=store.database_alias),
                      override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
                      patch('django.utils.timezone.now', return_value=due)):
                    model.objects.filter(pk=pk).update(**changes)
                    with self.assertRaises(SettlementError):
                        process_order(order_id)
                    self.assertFalse(order.transactions.filter(tx_type='INCOME').exists())
                    self.assertFalse(type(order).objects.filter(pk=order_id, settled_at__isnull=False).exists())
                    transaction.set_rollback(True, using=store.database_alias)

        def replay_handover(handover_id, actors, staff_path, body):
            expected_unit, expected_retained = (100, 4000) if settle_after_cutover else (10, 400)
            if settle_after_cutover:
                body = {**body, 'coin_units_per_coin': expected_unit, 'retained_basis_raw': expected_retained}
            record = OrderAddonHandover.objects.get(pk=handover_id)
            order = record.payment.intent.order
            run = OrderAddonFundingReleaseRun.objects.get(handover=record)
            path = (f'/api/orders/orders/{order.pk}/addons/payments/{record.payment_id}/'
                    f'handovers/{record.pk}/decision/')
            user_list = path.removesuffix(f'{record.pk}/decision/')
            self.assertIsNotNone(order.settled_at)
            self.assertLess(order.refund_records.get().created_at, record.created_at)
            entries = list(order.transactions.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin'))
            if two_payments and not cutover_after_first:
                ledger = order.transactions.filter(tx_type='INCOME')
                addon_income = [3200, 3200, 3600, 3600] if both_handovers else [3200, 3600, 8000]
                self.assertEqual(sorted(ledger.values_list('amount', 'coin_units_per_coin')),
                                 [(amount, 100) for amount in [*addon_income, 57000, 60000, 70000]])
                from orders.models import OrderAddonPayment
                self.assertEqual(list(OrderAddonPayment.objects.filter(intent__order=order).order_by('pk')
                    .values_list('buyer_transaction__amount', 'buyer_transaction__coin_units_per_coin')),
                    [(-1000, 10), (-1000, 10)])
                evidence = order.points_settlement.ordinary_refund_addon_evidence
                self.assertEqual(evidence.wallet_cutover_id, 'ordinary-two-addons-before-first-payout')
                self.assertIsNone(evidence.pre_cutover_person_id)
            if settle_after_cutover:
                ledger = order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME'))
                self.assertEqual(sorted(ledger.filter(tx_type='INCOME').values_list('amount', 'coin_units_per_coin')),
                                 [(3200, 100), (3600, 100), (57000, 100), (60000, 100), (70000, 100)])
                self.assertFalse(ledger.exclude(coin_units_per_coin=100).exists())
                self.assertFalse(ledger.filter(tx_type='SHOP_INCOME').exists())
                evidence = order.points_settlement.ordinary_refund_addon_evidence
                self.assertEqual(evidence.wallet_cutover_id, 'ordinary-handover-create-pause')
                self.assertEqual(PointFundingLot.objects.values_list('remaining', 'coin_units_per_coin').get(
                    account_id=order.inviter_account_id, source_key=f'negotiation-referral:{evidence.execution_id}'), (57000, 100))
            if cutover_after_first:
                expected = [(320, 10), (3600, 100), (7000, 10), (57000, 100), (60000, 100)]
                if mixed_addons:
                    expected.append((800, 10))
                if both_handovers:
                    expected.extend([(320, 10), (3600, 100)])
                self.assertEqual(sorted(order.transactions.filter(tx_type='INCOME').values_list('amount', 'coin_units_per_coin')),
                                 sorted(expected))
                self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
                evidence = order.points_settlement.ordinary_refund_addon_evidence
                self.assertEqual(evidence.wallet_cutover_id, 'ordinary-handover-between-seats')
                self.assertEqual(evidence.pre_cutover_person.income_transaction_id,
                                 order.transactions.get(tx_type='INCOME', amount=7000, coin_units_per_coin=10).pk)
                self.assertEqual(PointFundingLot.objects.values_list('remaining', 'coin_units_per_coin').get(
                    account_id=order.inviter_account_id, source_key=f'negotiation-referral:{evidence.execution_id}'),
                    (57000, 100))
                if len(prior_gap_amounts) > 1:
                    from common.mysql_test_support import mysql_settlement_time
                    from engagement.confirmation import process_order
                    from orders.settlement import SettlementError
                    from wallet.models import RefundDepositCashRepayment, RefundDepositRepayment

                    repayments = list(RefundDepositRepayment.objects.filter(application__source_transaction__order=order)
                        .select_related('application', 'deficit__profile').order_by('provider_transaction_id'))
                    first_gap, last_gap = repayments[0].deficit, repayments[-1].deficit
                    remaining = 4800
                    self.assertEqual((first_gap.remaining_hundredths, last_gap.remaining_hundredths), (0, remaining))
                    archived = [[row.application.source_transaction_id, row.provider_transaction_id,
                        row.store_transaction_id, row.amount, row.application_id, row.pk, row.deficit_id,
                        row.deficit.source_store_transaction_id] + ([remaining] if row.deficit_id == last_gap.pk else [])
                        for row in repayments]
                    self.assertEqual(evidence.pre_cutover_deposits, archived)
                    at = order.settled_at + timedelta(minutes=1)
                    with (override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True),
                          mysql_settlement_time(at)):
                        fixture.login(fixture.admin)
                        topup = fixture.ok(fixture.client.post(f'/api/admin/escorts/{last_gap.profile_id}/deposit-topups/', {
                            'amount': 480, 'reason': '隔离验证换算后补清原缺口', 'reference': 'handover-gap-tail',
                            'client_request_id': 'handover-gap-tail'}, format='multipart'))
                        last_gap.refresh_from_db()
                        self.assertEqual(last_gap.remaining_hundredths, 0)
                        self.assertGreater(last_gap.closed_at, evidence.wallet_cutover.resumed_at)
                        later_repayment = last_gap.cash_repayments.get()
                        self.assertEqual((later_repayment.topup.platform_transaction.amount,
                                          later_repayment.topup.platform_transaction.coin_units_per_coin), (4800, 100))
                        process_order(order.pk)
                        evidence.refresh_from_db()
                        self.assertEqual(evidence.pre_cutover_deposits, archived)
                        self.assertEqual(order.transactions.count(), len(entries))
                        with transaction.atomic(using=store.database_alias):
                            Transaction.objects.filter(pk=later_repayment.topup.platform_transaction_id).update(
                                created_at=evidence.wallet_cutover.created_at - timedelta(seconds=1))
                            with self.assertRaisesMessage(SettlementError, '原退款押金补回凭证待核对'):
                                process_order(order.pk)
                            self.assertEqual(order.transactions.count(), len(entries))
                            transaction.set_rollback(True, using=store.database_alias)
                        with transaction.atomic(using=store.database_alias):
                            changed = [list(row) for row in archived]
                            changed[-1][-1] += 1
                            type(evidence).objects.filter(pk=evidence.pk).update(pre_cutover_deposits=changed)
                            with self.assertRaisesMessage(SettlementError, '原押金流水与换算凭证不一致'):
                                process_order(order.pk)
                            self.assertEqual(order.transactions.count(), len(entries))
                            transaction.set_rollback(True, using=store.database_alias)
                        with transaction.atomic(using=store.database_alias):
                            earlier = RefundDepositCashRepayment.objects.get(topup__reference='handover-gap-before-income')
                            Transaction.objects.filter(pk=earlier.topup.platform_transaction_id).update(status='FAILED')
                            with self.assertRaisesMessage(SettlementError, '原退款押金补回凭证待核对'):
                                process_order(order.pk)
                            self.assertEqual(order.transactions.count(), len(entries))
                            transaction.set_rollback(True, using=store.database_alias)
                        with transaction.atomic(using=store.database_alias):
                            type(first_gap).objects.filter(pk=earlier.deficit_id).update(account_id=order.inviter_account_id)
                            with self.assertRaisesMessage(SettlementError, '原退款押金补回凭证待核对'):
                                process_order(order.pk)
                            self.assertEqual(order.transactions.count(), len(entries))
                            transaction.set_rollback(True, using=store.database_alias)
                        with transaction.atomic(using=store.database_alias):
                            credit = repayments[1].store_transaction
                            Transaction.objects.filter(pk=credit.pk).update(balance_before=credit.balance_before + 1,
                                balance_after=credit.balance_after + 1)
                            with self.assertRaisesMessage(SettlementError, '原退款押金补回凭证待核对'):
                                process_order(order.pk)
                            self.assertEqual(order.transactions.count(), len(entries))
                            transaction.set_rollback(True, using=store.database_alias)
                    print(f'{store.slug} original_refunds={[first_gap.refund.order_id, last_gap.refund.order_id]} '
                          f'gaps={[first_gap.pk, last_gap.pk]} topup={topup["id"]}', flush=True)
                if len(prior_gap_amounts) == 1:
                    from engagement.confirmation import process_order
                    from orders.settlement import SettlementError
                    from wallet.models import RefundDepositRepayment

                    repayment = RefundDepositRepayment.objects.get(
                        application__source_transaction=evidence.pre_cutover_person.income_transaction)
                    gap = repayment.deficit
                    self.assertEqual(evidence.pre_cutover_deposits[:1], [[repayment.application.source_transaction_id,
                        repayment.provider_transaction_id, repayment.store_transaction_id, 1000,
                        repayment.application_id, repayment.pk, gap.pk, gap.source_store_transaction_id]])
                    if not first_earnings_deposit:
                        self.assertEqual(len(evidence.pre_cutover_deposits), 1)
                    self.assertEqual(gap.repayments.count(), 1)
                    with (transaction.atomic(using=store.database_alias),
                          override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True),
                          patch('django.utils.timezone.now', return_value=order.settled_at + timedelta(minutes=1))):
                        type(gap.refund).objects.filter(pk=gap.refund_id).update(reason='已改坏原退款依据')
                        with self.assertRaisesMessage(SettlementError, '原退款押金补回凭证待核对'):
                            process_order(order.pk)
                        self.assertEqual(order.transactions.count(), len(entries))
                        transaction.set_rollback(True, using=store.database_alias)
                    print(f'{store.slug} original_refund_order={gap.refund.order_id} gap={gap.pk} repayment={repayment.pk}',
                          flush=True)
                if first_earnings_deposit:
                    from engagement.confirmation import process_order
                    from orders.settlement import SettlementError

                    main = evidence.pre_cutover_person.income_transaction
                    addon = order.points_settlement.addon_settlements.get(
                        segment_id=evidence.pre_cutover_person.segment_id).income_transaction
                    main_deposit = 3600 if prior_gap_amounts else 4200
                    deposits = [order.transactions.get(tx_type='DEPOSIT_INCOME', amount=amount) for amount in (main_deposit, 192)]
                    self.assertEqual(evidence.pre_cutover_deposits[1 if prior_gap_amounts else 0:],
                        [[income.pk, credit.deposit_pair_id, credit.pk, credit.amount]
                         for income, credit in zip((main, addon), deposits, strict=True)])
                    if prior_gap_amounts:
                        for credit, error in zip(deposits, ('换算前的逐段收益押金配对待核对',
                                                            '换算前陪玩的门店押金流水余额待核对'), strict=True):
                            with (transaction.atomic(using=store.database_alias),
                                  override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True),
                                  patch('django.utils.timezone.now', return_value=order.settled_at + timedelta(minutes=1))):
                                Transaction.objects.filter(pk=credit.pk).update(balance_before=credit.balance_before + 1,
                                    balance_after=credit.balance_after + 1)
                                with self.assertRaisesMessage(SettlementError, error):
                                    process_order(order.pk)
                                self.assertEqual(order.transactions.count(), len(entries))
                                transaction.set_rollback(True, using=store.database_alias)
                    with (transaction.atomic(using=store.database_alias),
                          override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True),
                          patch('django.utils.timezone.now', return_value=order.settled_at + timedelta(minutes=1))):
                        credit = deposits[1]
                        Transaction.objects.filter(pk__in=(credit.pk, credit.deposit_pair_id)).update(tx_type='ADJUST')
                        with self.assertRaisesMessage(SettlementError, '原押金流水与换算凭证不一致'):
                            process_order(order.pk)
                        self.assertEqual(order.transactions.count(), len(entries))
                        transaction.set_rollback(True, using=store.database_alias)
            WalletBookWriteGate.objects.get_or_create(pk=1)
            replay_clock = (patch('django.utils.timezone.now', return_value=order.settled_at + timedelta(minutes=1))
                            if two_payments else nullcontext())
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True), replay_clock:
                pause = f'ordinary-handover-cutover-{record.pk}'
                self.assertTrue(pause_wallet_writes(pause))
                self.assertEqual(convert_live_wallets(pause_request_id=pause)['changed'],
                                 not (settle_after_cutover or cutover_after_first or two_payments))
                with (connections[store.database_alias].execute_wrapper(reject_writes),
                      connections['default'].execute_wrapper(reject_writes)):
                    fixture.login(fixture.admin)
                    listed, = fixture.ok(fixture.client.get(staff_path))
                    self.assertEqual((listed['id'], listed['coin_units_per_coin'], listed['source_basis_before_raw'],
                                      listed['retained_basis_raw'], listed['transferred_basis_raw']),
                                     (record.pk, 100, 10000, 4000, 6000))
                    self.assertEqual([(item['basis_raw'], item['income_raw']) for item in listed['shares']],
                                     [(4000, 3200), (6000, 3600)])
                    staff_result = fixture.ok(fixture.client.post(staff_path, body, format='json'))
                    self.assertEqual((staff_result['id'], staff_result['status'], staff_result['coin_units_per_coin'],
                                      staff_result['retained_basis_raw']), (record.pk, 'ACCEPTED', expected_unit, expected_retained))
                    for actor in actors:
                        fixture.login(actor)
                        listed, = fixture.ok(fixture.client.get(user_list))
                        self.assertEqual((listed['id'], listed['coin_units_per_coin'], listed['retained_basis_raw']),
                                         (record.pk, 100, 4000))
                        result = fixture.ok(fixture.client.post(path, {'accepted': True}, format='json'))
                        self.assertEqual((result['id'], result['status'], result['coin_units_per_coin'],
                                          result['accepted_at']), (record.pk, 'ACCEPTED', expected_unit, record.accepted_at))
                    if mixed_addons:
                        completion = OrderAddonCompletion.objects.get(payment__intent__order=order, status='ACCEPTED')
                        completion_path = f'/api/admin/orders/{order.pk}/addons/payments/{completion.payment_id}/completion/'
                        completion_body = {'request_id': completion.request_id, 'completed_work': completion.completed_work}
                        fixture.login(fixture.admin)
                        original = fixture.ok(fixture.client.post(completion_path, completion_body, format='json'))
                        self.assertEqual((original['id'], original['coin_units_per_coin']), (completion.pk, 10))
                        decision_path = completion_path.replace('/api/admin/orders/', '/api/orders/orders/')
                        for actor in actors[:2]:
                            fixture.login(actor)
                            result = fixture.ok(fixture.client.post(f'{decision_path}{completion.pk}/decision/',
                                                                    {'accepted': True}, format='json'))
                            self.assertEqual(result, original)
                self.assertEqual(fixture.client.post(path, {'accepted': False}, format='json').status_code, 400)
                fixture.login(fixture.admin)
                changed_body = {**body, 'retained_basis_raw': expected_retained + 1}
                changed = fixture.client.post(staff_path, changed_body, format='json')
                self.assertEqual((changed.status_code, changed.data.get('errorCode')),
                                 (409, 'REQUEST_ID_CONFLICT'), changed.data)
                if settle_after_cutover:
                    changed_unit = fixture.client.post(staff_path, {**body, 'coin_units_per_coin': 10,
                                                        'retained_basis_raw': 400}, format='json')
                    self.assertEqual((changed_unit.status_code, changed_unit.data.get('errorCode')),
                                     (409, 'REQUEST_ID_CONFLICT'), changed_unit.data)
                with transaction.atomic(using=store.database_alias):
                    from orders.addon_handover import _fingerprint
                    OrderAddonHandover.objects.filter(pk=record.pk).update(request_hash=_fingerprint(changed_body))
                    changed = fixture.client.post(staff_path, changed_body, format='json')
                    self.assertEqual((changed.status_code, changed.data.get('errorCode')),
                                     (409, 'REQUEST_ID_CONFLICT'), changed.data)
                    transaction.set_rollback(True, using=store.database_alias)
                with transaction.atomic(using=store.database_alias):
                    OrderAddonFundingReleaseRun.objects.filter(pk=run.pk).update(ordinary_refund_hash='0' * 64)
                    self.assertEqual(fixture.client.post(staff_path, body, format='json').status_code, 400)
                    fixture.login(actors[-1])
                    self.assertEqual(fixture.client.post(path, {'accepted': True}, format='json').status_code, 400)
                    transaction.set_rollback(True, using=store.database_alias)
                self.assertEqual(list(order.transactions.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin')), entries)
                self.assertEqual(OrderAddonFundingReleaseRun.objects.filter(handover=record).count(), 1)
                self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
                print(f'{store.slug} order={order.pk} addon={record.payment_id} handover={record.pk} release={run.pk}', flush=True)

        def replay_both_handovers(handover_id, actors, staff_path, body):
            replay_handover(handover_id, actors, staff_path, body)
            original = OrderAddonHandover.objects.get(pk=handover_id)
            sibling = OrderAddonHandover.objects.get(payment__intent__order_id=original.payment.intent.order_id,
                                                     request_id='second-addon-handover', status='ACCEPTED')
            second_path = staff_path.replace(f'/payments/{original.payment_id}/', f'/payments/{sibling.payment_id}/')
            replay_handover(sibling.pk, actors, second_path, {**body, 'request_id': sibling.request_id})

        def replay_returned_addon(handover_id, actors, staff_path, body):
            from orders.models import OrderAddonPayment

            handover = OrderAddonHandover.objects.get(pk=handover_id)
            order = handover.payment.intent.order
            payment, = OrderAddonPayment.objects.filter(intent__order=order)
            self.assertEqual((payment.pk, payment.buyer_transaction.amount, payment.buyer_transaction.coin_units_per_coin),
                             (handover.payment_id, -1000, 10))
            first, last = payment.handovers.order_by('version')
            self.assertEqual((first.version, last.version, last.previous_id), (1, 2, first.pk))
            self.assertLess(first.accepted_at, order.refund_records.get().created_at)
            evidence = order.points_settlement.ordinary_refund_addon_evidence
            self.assertEqual(evidence.wallet_cutover_id, 'ordinary-returned-addon-cutover')
            self.assertLess(last.created_at, evidence.wallet_cutover.created_at)
            self.assertLessEqual(evidence.wallet_cutover.resumed_at, last.accepted_at)
            self.assertEqual(list(last.shares.order_by('position').values_list('basis', 'income')),
                             [(100, 60), (400, 320), (500, 300)])
            entries = list(order.transactions.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin'))
            self.assertEqual(sorted(order.transactions.filter(tx_type='INCOME').values_list('amount', 'coin_units_per_coin')),
                             [(amount, 100) for amount in (3200, 3600, 57000, 60000, 70000)])
            with (override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True),
                  patch('django.utils.timezone.now', return_value=order.settled_at + timedelta(minutes=1))):
                pause = f'ordinary-returned-addon-replay-{handover.pk}'
                self.assertTrue(pause_wallet_writes(pause))
                with (connections[store.database_alias].execute_wrapper(reject_writes),
                      connections['default'].execute_wrapper(reject_writes)):
                    fixture.login(fixture.admin)
                    original = fixture.ok(fixture.client.post(staff_path, body, format='json'))
                    self.assertEqual((original['id'], original['retained_basis_raw'], original['coin_units_per_coin']),
                                     (handover.pk, body['retained_basis_raw'], 10))
                    listed = fixture.ok(fixture.client.get(staff_path))
                    self.assertEqual({row['id']: row['retained_basis_raw'] for row in listed},
                                     {first.pk: 1000, last.pk: 4000})
                    decision_path = (f'/api/orders/orders/{order.pk}/addons/payments/{payment.pk}/'
                                     f'handovers/{handover.pk}/decision/')
                    for actor in actors:
                        fixture.login(actor)
                        vote = fixture.ok(fixture.client.post(decision_path, {'accepted': True}, format='json'))
                        self.assertEqual((vote['id'], vote['accepted_at'], vote['coin_units_per_coin']),
                                         (handover.pk, handover.accepted_at, 10))
                if handover.pk == last.pk:
                    from users.receipt_usage_models import PassReceiptUsageEvent

                    run = OrderAddonFundingReleaseRun.objects.get(handover=last)
                    event = PassReceiptUsageEvent.objects.get(
                        request_key=f'ordinary-refund-addon-handover-release:{run.releases.get().pk}')
                    with transaction.atomic(using=store.database_alias):
                        PassReceiptUsageEvent.objects.filter(pk=event.pk).update(created_at=evidence.wallet_cutover.created_at)
                        refused = fixture.client.post(decision_path, {'accepted': True}, format='json')
                        self.assertEqual(refused.status_code, 400, refused.data)
                        fixture.login(fixture.admin)
                        refused = fixture.client.post(staff_path, body, format='json')
                        self.assertEqual(refused.status_code, 400, refused.data)
                        transaction.set_rollback(True, using=store.database_alias)
                    print(f'{store.slug} order={order.pk} addon={payment.pk} handovers={[first.pk, last.pk]} '
                          f'main_refund={order.refund_records.get().pk} release={run.pk}', flush=True)
                self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
            self.assertEqual(list(order.transactions.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin')),
                             entries)

        hosts = ('sl.esports.club', 'xa.esports.club')
        for store, host in zip(self.stores, hosts, strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        finance = PlatformPassRepaymentTests(methodName='test_scoped_registration_and_cross_store_duplicate')
        with patch.object(WalletPrecisionAuditTests, 'make_stores', return_value=self.stores):
            finance.setUp()
        for store, host in zip(self.stores, hosts, strict=True):
            with self.subTest(store=store.slug), store_context(store):
                finance.data.update(request_id=str(uuid4()), external_reference=f'ORD-PROOF-{uuid4()}')
                fixture = OrdinaryAddonProductionRefundMySQLRaceTest(methodName='test_concurrent_single_addon_completion_confirmation')
                fixture.client = APIClient(HTTP_HOST=host)
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                if first_earnings_deposit:
                    profile = fixture.provider.escort_profile
                    profile.deposit_mode, profile.deposit_paid = 'EARNINGS', 0
                    profile.save(update_fields=['deposit_mode', 'deposit_paid'])
                if prior_gap_amounts:
                    from console.test_roi_payment_events import RoiPaymentEventsTest

                    fixture.staff = fixture.admin
                    if first_earnings_deposit:
                        post_first_earnings_deposit()
                    else:
                        self.assertEqual(RoiPaymentEventsTest.register_fixture_cash_deposit(fixture).deposit_paid, 40000)
                fixture.exercise_refund_funding(double=handover, addon=True, addon_on_affected=True, handover=handover,
                    preallocated=handover, refund_preallocated=handover, completion=not handover,
                    multiple_addons=two_payments, mixed_addons=mixed_addons, return_same_addon=return_same_addon,
                    concurrent_completion=not handover, verify_completion_cutover=None if handover else replay,
                    verify_handover_cutover=(replay_returned_addon if return_same_addon else replay_both_handovers
                                             if both_handovers else replay_handover if handover else None),
                    verify_handover_creation=verify_handover_creation if handover and not return_same_addon else None,
                    funding_finance=finance,
                    settlement_wallet_units=100 if settle_after_cutover or cutover_after_first or two_payments or return_same_addon else 10,
                    cutover_before_first=(convert_after_handover if return_same_addon or
                                         (two_payments and not cutover_after_first) else None),
                    cutover_before_last_vote=convert_before_last_vote if pending_at_cutover else None,
                    cutover_after_first=convert_between_seats if cutover_after_first else None)

    def test_unpaid_team_seat_refund_replays_under_the_wallet_gate_in_two_stores(self):
        from tempfile import TemporaryDirectory

        from rest_framework.test import APIClient

        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            LEGACY_FORCE_AUTH_COMPAT=False, BOSS_FUNDING_SELECTION_ENABLED=False, PLATFORM_IDENTITY_ENABLED=True,
            ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
            ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        requests = []
        for store, host in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_precise_team_can_refund_the_unpaid_seat_after_the_other_seat_is_paid')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                cutover = 'prior-paid-seat-initial-cutover'
                self.assertTrue(pause_wallet_writes(cutover))
                convert_live_wallets(pause_request_id=cutover)
                self.assertTrue(resume_wallet_writes(cutover, expected_coin_units=100))
                fixture.setUp()
                order, path, body, result = fixture.exercise_precise_team_prior_paid_refund()
                movements = list(order.transactions.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin'))
                self.assertTrue(pause_wallet_writes('prior-paid-seat-replay'))
            self.assertEqual(fixture.ok(fixture.client.get(path, body)), result)
            self.assertEqual(fixture.ok(fixture.client.post(path, body, format='json')), result)
            changed = fixture.client.post(path, {**body, 'client_request_id': 'changed-refund-request'}, format='json')
            self.assertEqual(changed.status_code, 400, changed.data)
            with store_context(store):
                self.assertEqual(list(order.transactions.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin')), movements)
                self.assertEqual(order.refund_records.count(), 1)
                self.assertTrue(resume_wallet_writes('prior-paid-seat-replay', expected_coin_units=100))
                print(f'{store.slug} {order.pk=} {result["refund_id"]=} {result["execution_id"]=}', flush=True)
            requests.append((fixture.client, host, path, body))
        client, _, _, _ = requests[0]
        _, host, path, body = requests[1]
        self.assertIn(client.get(path, body, HTTP_HOST=host).status_code, (401, 403, 404))
        self.assertIn(client.post(path, body, format='json', HTTP_HOST=host).status_code, (401, 403, 404))

    def test_hourly_reservation_uses_each_book_unit_for_selected_funding(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_settlement_time
        from console.reservation_deadlines import save_deadlines
        from engagement.confirmation import process_order
        from engagement.selected_funding_precision import verify_sources
        from engagement.services import config
        from orders.models import Order
        from orders.tests.factories import make_console_user, make_provider, make_service, make_user
        from orders.tests.test_release_flow import screenshot
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, ProviderReport, SystemConfig, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            MEDIA_ROOT=self.enterContext(TemporaryDirectory()),
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
            PRESTART_SCOPE_SNAPSHOT_ENABLED=True, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
            PLATFORM_PASS_REPAYMENT_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))

        def ok(response):
            self.assertEqual(response.data.get('code'), 0, response.data)
            return response.data['data']

        path = '/api/orders/reservations/'
        start = (timezone.now() + timedelta(days=1)).replace(hour=10, minute=0, second=0, microsecond=0)
        cases = []
        for store, host, count in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), (3, 1), strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                config()
                save_deadlines(30, 60, 0, lambda *_: None)
                SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                    'value': '{"aftersale_hours":0,"income_freeze_hours":0,"version":1}',
                })
                buyer = make_user()
                boss = get_or_create_account_for_legacy_user(buyer)
                wallet = get_wallet(user=buyer, account=boss)
                provider = make_provider(deposit_mode='CASH', deposit_paid=0)
                seller = get_or_create_account_for_legacy_user(provider)
                profile = provider.escort_profile
                profile.account = seller
                profile.save(update_fields=['account'])
                get_wallet(user=provider, account=seller)
                staff_user = make_console_user(['order:view', 'order:dispatch', 'order:refund', 'wallet:adjust',
                                                'escort:deposit_topup', 'report:view', 'report:audit'])
                staff = get_or_create_account_for_legacy_user(staff_user)
                staff_user.admin_membership.account = staff
                staff_user.admin_membership.save(update_fields=['account'])
                owner, companion, operator = [APIClient(HTTP_HOST=host,
                    HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0]) for account in (boss, seller, staff)]
                for balance_kind, amount in (('PREPAID', 1000), ('GIFT', 100), ('COMPENSATION', 100)):
                    ok(operator.post(f'/api/admin/wallets/{wallet.pk}/adjust/', {'amount': amount,
                        'balance_kind': balance_kind, 'client_request_id': f'booking-funds-{balance_kind}',
                        'remark': '隔离预约原资金来源'}, format='json'))
                ok(operator.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                    'amount': profile.effective_deposit_required, 'reason': '隔离线下押金',
                    'reference': 'BOOKING-FUNDING-DEPOSIT', 'client_request_id': 'booking-funding-deposit'}, format='multipart'))
                item = make_service(price=150, price_unit='小时', commission_rate=40)
            bookings = []
            for index in range(count):
                begins = start + timedelta(hours=2 * index)
                booking = ok(owner.post(path, {'service_id': item.pk, 'provider_account_id': seller.pk,
                    'start_time': begins.isoformat(), 'end_time': (begins + timedelta(hours=1)).isoformat()}, format='json'))
                booking_path = f"{path}{booking['id']}/"
                ok(companion.post(booking_path + 'confirm/', {}, format='json'))
                bookings.append(booking_path)
            cases.append((store, boss, owner, operator, companion, bookings))

        old_choices = {'gift_balance_amount': 20, 'compensation_balance_amount': 10}

        def payload(data, key, choices):
            return {**choices, 'client_request_id': key, 'expected_amount': data['amount'], 'expected_service': data['service'],
                    'coin_units_per_coin': data.get('coin_units_per_coin', 10), 'boss_confirmation': '老板已确认三种余额'}

        left, boss, owner, operator, companion, (old_path, new_path, service_path) = cases[0]
        self.assertNotIn('coin_units_per_coin', ok(owner.get(old_path + 'quote/')))
        legacy_quote = ok(owner.get(old_path + 'quote/', old_choices))
        old_payload = payload(legacy_quote, 'reservation-funding-original', old_choices)
        old_paid = owner.post(old_path + 'convert/', old_payload, format='json')
        ok(old_paid)
        right, other_boss, _, other_operator, _, (other_path,) = cases[1]
        other_quote = ok(other_operator.get(other_path + 'quote/', old_choices))
        ok(other_operator.post(other_path + 'convert/', payload(other_quote, 'reservation-funding-next', old_choices), format='json'))
        stale = payload(ok(operator.get(new_path + 'quote/', old_choices)), 'reservation-funding-next', old_choices)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('reservation-funding-cutover'))
            blocked = operator.post(new_path + 'convert/', stale, format='json')
            self.assertEqual(blocked.data.get('errorCode'), 'WALLET_BOOK_WRITE_PAUSED')
            self.assertEqual(owner.post(old_path + 'convert/', old_payload, format='json').data['fundResult'], old_paid.data)
            self.assertTrue(convert_live_wallets(pause_request_id='reservation-funding-cutover')['changed'])
            self.assertTrue(resume_wallet_writes('reservation-funding-cutover', expected_coin_units=100))
            self.assertEqual(owner.post(old_path + 'convert/', old_payload, format='json').data['fundResult'], old_paid.data)

        exact_choices = {'gift_balance_amount': 200, 'compensation_balance_amount': 100, 'coin_units_per_coin': 100}
        for client in (owner, operator):
            self.assertEqual(ok(client.get(new_path + 'quote/'))['coin_units_per_coin'], 100)
        buyer_quote = ok(owner.get(new_path + 'quote/', exact_choices))
        quote = ok(operator.get(new_path + 'quote/', exact_choices))
        for data in (buyer_quote, quote):
            self.assertEqual((data['amount'], data['wallet_balance'], data['prepaid_balance'], data['gift_balance'],
                data['compensation_balance'], data['coin_units_per_coin'], data['balance_sufficient']),
                (1500, 10500, 8800, 800, 900, 100, True))
        self.assertFalse(ok(owner.get(new_path + 'quote/', {**exact_choices, 'gift_balance_amount': 700}))['balance_sufficient'])
        self.assertEqual(operator.get(new_path + 'quote/', old_choices).data['errorCode'], 'WALLET_UNIT_CHANGED')
        self.assertEqual(operator.post(new_path + 'convert/', stale, format='json').data['errorCode'], 'WALLET_UNIT_CHANGED')
        request = payload(quote, stale['client_request_id'], exact_choices)
        refused = operator.post(new_path + 'convert/', {**request, 'gift_balance_amount': 700}, format='json')
        self.assertNotEqual(refused.data['code'], 0, refused.data)
        with store_context(left):
            self.assertFalse(IdempotencyKey.objects.filter(request_id=request['client_request_id']).exists())
        result = operator.post(new_path + 'convert/', request, format='json')
        paid = ok(result)
        with store_context(left):
            order = Order.objects.get(pk=paid['order']['id'])
            payment = order.transactions.get(tx_type='PAY')
            self.assertEqual((payment.amount, payment.coin_units_per_coin, payment.balance_after), (-1500, 100, 9000))
            self.assertEqual(verify_sources(order, payment), {'PREPAID': 1200, 'GIFT': 200, 'COMPENSATION': 100})
            plan = order.precise_settlement
            self.assertEqual((plan.shares.get().provider_income, plan.shop_income), (900, 300))
            self.assertTrue(pause_wallet_writes('reservation-funding-replay'))
        self.assertEqual(operator.post(new_path + 'convert/', request, format='json').data['fundResult'], result.data)
        with store_context(left):
            Transaction.objects.filter(pk=payment.pk).update(status='FAILED')
        try:
            damaged = operator.post(new_path + 'convert/', request, format='json')
            self.assertEqual((damaged.status_code, damaged.data.get('errorCode')),
                             (409, 'RESERVATION_PAYMENT_RECEIPT_REVIEW'))
            self.assertNotIn('fundResult', damaged.data)
        finally:
            with store_context(left):
                Transaction.objects.filter(pk=payment.pk).update(status='SUCCESS')
        original_sources = order.funding_terms
        with store_context(left):
            Order.objects.filter(pk=order.pk).update(funding_terms={**original_sources, 'sources': []})
        try:
            damaged = operator.post(new_path + 'convert/', request, format='json')
            self.assertEqual(damaged.data.get('errorCode'), 'RESERVATION_PAYMENT_RECEIPT_REVIEW')
            self.assertNotIn('fundResult', damaged.data)
        finally:
            with store_context(left):
                Order.objects.filter(pk=order.pk).update(funding_terms=original_sources)
        self.assertEqual(operator.post(new_path + 'convert/', {**request, 'gift_balance_amount': 100}, format='json')
                         .data['errorCode'], 'REQUEST_ID_CONFLICT')
        with store_context(left):
            self.assertTrue(resume_wallet_writes('reservation-funding-replay', expected_coin_units=100))
        order_path = f'/api/admin/orders/{order.pk}/'
        returned = ok(operator.get(order_path + 'refund-preview/'))
        refund_body = {'reason': '隔离预约按原来源退还', 'plan_token': returned['plan_token'],
                       'client_request_id': 'reservation-funding-return'}
        refund_result = ok(operator.post(order_path + 'refund/', refund_body, format='json'))
        self.assertEqual(ok(operator.post(order_path + 'refund/', refund_body, format='json')), refund_result)
        self.assertEqual(operator.post(new_path + 'convert/', request, format='json').data['fundResult'], result.data)
        with store_context(left):
            refund = order.refund_records.get()
            self.assertEqual((refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin,
                refund.customer_transaction.balance_after), (1500, 100, 10500))
            self.assertEqual(verify_sources(order, payment, fully_refunded=True), {'PREPAID': 1200, 'GIFT': 200, 'COMPENSATION': 100})
            self.assertEqual(dict(PointFundingLot.objects.filter(account=boss).values_list('kind', 'remaining')),
                             {'PREPAID': 8800, 'GIFT': 800, 'COMPENSATION': 900})

        quote = ok(owner.get(service_path + 'quote/', exact_choices))
        staff_body = payload(quote, 'reservation-funding-old-cycle', exact_choices)
        with store_context(left):
            type(boss).objects.filter(pk=boss.pk).update(business_cycle=boss.business_cycle + 1)
        try:
            stale_quote = operator.get(service_path + 'quote/', exact_choices)
            self.assertEqual((stale_quote.status_code, stale_quote.data.get('errorCode')),
                             (409, 'RESERVATION_BUYER_CYCLE_CHANGED'))
            refused = operator.post(service_path + 'convert/', staff_body, format='json')
            self.assertEqual((refused.status_code, refused.data.get('errorCode')), (409, 'RESERVATION_BUYER_CYCLE_CHANGED'))
            with store_context(left):
                self.assertFalse(IdempotencyKey.objects.filter(request_id=staff_body['client_request_id']).exists())
                self.assertEqual(Transaction.objects.filter(wallet__account=boss, tx_type='PAY').count(), 2)
                self.assertEqual(Wallet.objects.get(account=boss).balance, 10500)
        finally:
            with store_context(left):
                type(boss).objects.filter(pk=boss.pk).update(business_cycle=boss.business_cycle)
        performed_body = payload(quote, 'reservation-funding-performed', exact_choices)
        performed = ok(owner.post(service_path + 'convert/', performed_body, format='json'))
        served_id = performed['order']['id']
        provider_path = f'/api/orders/orders/{served_id}/'
        ok(companion.post(provider_path + 'start/', {'entry_image': screenshot()}, format='multipart'))
        ok(companion.post(provider_path + 'complete/', {'completion_image': screenshot()}, format='multipart'))
        with store_context(left):
            report = ProviderReport.objects.get(order_id=served_id)
        ok(companion.post(f'/api/wallet/reports/{report.pk}/images/', {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        ok(companion.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        ok(operator.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        with store_context(left):
            report.refresh_from_db()
            with mysql_settlement_time(report.submitted_at + timedelta(seconds=2)):
                process_order(served_id)
                process_order(served_id)
            self.assertEqual(list(Transaction.objects.filter(order_id=served_id).order_by('pk').values_list(
                'tx_type', 'amount', 'coin_units_per_coin')), [('PAY', -1500, 100), ('INCOME', 900, 100), ('SHOP_INCOME', 300, 100)])
        self.assertEqual(ok(companion.get(provider_path))['settlement_status'], 'SETTLED')
        with store_context(left):
            served_order = Order.objects.get(pk=served_id)
            served_order.funding_allocations.all().delete()
            Order.objects.filter(pk=served_id).update(funding_terms=None)
        missing_sources = owner.post(service_path + 'convert/', performed_body, format='json')
        self.assertEqual(missing_sources.data.get('errorCode'), 'RESERVATION_PAYMENT_RECEIPT_REVIEW')
        self.assertNotIn('fundResult', missing_sources.data)
        with store_context(right):
            payment = Transaction.objects.get(wallet__account=other_boss, tx_type='PAY')
            self.assertEqual((payment.amount, payment.coin_units_per_coin, payment.balance_after), (-150, 10, 1050))

    def test_addon_payments_wait_for_the_wallet_book_and_recover_the_original_posting(self):
        from tempfile import TemporaryDirectory

        from django.db.models import F
        from django.test import override_settings

        from console.models import AdminAuditLog
        from orders.models import OrderAddonPayment
        from orders.tests.test_addon_intents import AddonIntentTests
        from orders.tests.test_addon_payment import prepare
        from site_messages.models import AddonPaymentNotice
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, ADDON_PAYMENT_INTERNAL_TESTING=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        tenants = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                fixture = AddonIntentTests(methodName='test_boss_intent_records_sources_snapshot_and_idempotency_without_payment')
                intent_id, wallet = prepare(fixture, inviter=False, host=host)
                wallet.balance *= 2
                wallet.save(update_fields=['balance'])
                PointFundingLot.objects.filter(account=fixture.boss).update(remaining=F('remaining') * 2)
                for client in (fixture.staff, fixture.reader, fixture.other_client):
                    client.defaults['HTTP_HOST'] = host
                pending = fixture.client.post(fixture.url, {**fixture.payload, 'request_id': 'book-addon-next'}, format='json')
                self.assertEqual(pending.data.get('code'), 0, pending.data)
                tenants[store.slug] = (fixture, intent_id, pending.data['data']['id'], wallet.pk)

        fixture, original_id, pending_id, wallet_id = tenants[left.slug]
        original = fixture.staff.post(f'{fixture.staff_url}{original_id}/pay/', {}, format='json')
        self.assertEqual(original.data.get('code'), 0, original.data)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-addon-checkout'))
        for client, path in ((fixture.staff, fixture.staff_url), (fixture.client, fixture.url)):
            blocked = client.post(f'{path}{pending_id}/pay/', {}, format='json')
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
            recovered = client.post(f'{path}{original_id}/pay/', {}, format='json')
            self.assertEqual(recovered.data, original.data)
        self.assertEqual(fixture.reader.post(f'{fixture.staff_url}{original_id}/pay/', {}, format='json').status_code, 403)
        self.assertEqual(fixture.other_client.post(f'{fixture.url}{original_id}/pay/', {}, format='json').status_code, 404)

        right_fixture, _, other_id, other_wallet_id = tenants[right.slug]
        other = right_fixture.client.post(f'{right_fixture.url}{other_id}/pay/', {}, format='json')
        self.assertEqual(other.data.get('code'), 0, other.data)
        with store_context(left):
            payment = OrderAddonPayment.objects.get()
            self.assertEqual((payment.intent_id, payment.buyer_transaction.order_id, payment.coin_units_per_coin),
                             (original_id, None, 10))
            self.assertEqual(payment.buyer_transaction.amount, -1500)
            self.assertEqual(list(payment.allocations.order_by('kind').values_list('kind', 'amount')),
                             [('COMPENSATION', 100), ('GIFT', 200), ('PREPAID', 1200)])
            self.assertEqual(AdminAuditLog.objects.filter(resource='order-addon-payment').count(), 1)
            self.assertEqual(AddonPaymentNotice.objects.filter(payment=payment).count(), 1)
            self.assertEqual(Wallet.objects.get(pk=wallet_id).balance, 4500)
            Wallet.objects.filter(pk=wallet_id).update(user=None)
        damaged = fixture.client.post(f'{fixture.url}{original_id}/pay/', {}, format='json')
        self.assertEqual((damaged.status_code, damaged.data.get('msg')), (400, '加购原付款钱包归属待核对'))
        with store_context(left):
            self.assertIsNone(Wallet.objects.get(pk=wallet_id).user_id)
            Wallet.objects.filter(pk=wallet_id).update(user_id=fixture.boss_user.pk)
            self.assertTrue(convert_live_wallets(pause_request_id='book-addon-checkout')['changed'])
            self.assertTrue(resume_wallet_writes('book-addon-checkout', expected_coin_units=100))

        replay = fixture.client.post(f'{fixture.url}{original_id}/pay/', {}, format='json')
        self.assertEqual(replay.data, original.data)
        stale = fixture.client.post(f'{fixture.url}{pending_id}/pay/', {}, format='json')
        self.assertEqual((stale.status_code, stale.data.get('errorCode')), (409, 'WALLET_UNIT_CHANGED'), stale.data)
        for store, account, target_wallet, wallet_units in ((left, fixture.boss, wallet_id, 100),
                                                            (right, right_fixture.boss, other_wallet_id, 10)):
            with store_context(store):
                multiplier = wallet_units // 10
                self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(pk=target_wallet),
                                 (4500 * multiplier, wallet_units))
                self.assertEqual(dict(PointFundingLot.objects.filter(account=account).values_list('kind', 'remaining')),
                                 {'PREPAID': 2000 * multiplier, 'GIFT': 1600 * multiplier, 'COMPENSATION': 900 * multiplier})
                self.assertEqual(list(Transaction.objects.filter(wallet_id=target_wallet, tx_type='PAY')
                                      .values_list('amount', 'coin_units_per_coin')), [(-1500, 10)])

    def test_native_hundredths_addon_defers_then_posts_exact_payment(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.models import OrderAddonPayment
        from site_messages.models import AddonPaymentNotice
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, _ = self.stores
        host = 'sl.esports.club'
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=[host],
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            ORDINARY_SERVICE_FUNDING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False, REQUIRE_ORDER_EVIDENCE_IMAGES=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': left, 'active': True})
        fixture = MaturedSettlementRealTest(methodName='test_precise_single_addon_settles_actual_principal_and_original_commission')
        fixture.client = APIClient(HTTP_HOST=host)
        self.addCleanup(fixture.doCleanups)

        def defer_first_payment(path, buyer, intent):
            self.assertTrue(pause_wallet_writes('native-addon-pause'))
            response = fixture.client.post(path, {}, format='json')
            self.assertEqual((response.status_code, response.data.get('errorCode')),
                             (503, 'WALLET_BOOK_WRITE_PAUSED'), response.data)
            self.assertFalse(OrderAddonPayment.objects.filter(intent_id=intent['id']).exists())
            self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 1000)
            self.assertTrue(resume_wallet_writes('native-addon-pause', expected_coin_units=100))

        with store_context(left):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            self.assertTrue(pause_wallet_writes('native-addon-conversion'))
            self.assertTrue(convert_live_wallets(pause_request_id='native-addon-conversion')['changed'])
            self.assertTrue(resume_wallet_writes('native-addon-conversion', expected_coin_units=100))
            fixture.setUp()
            _, payment, buyer, _, _, path, receipt = fixture._buy_precise_addon(before_payment=defer_first_payment)
            self.assertEqual((receipt['amount_raw'], receipt['coin_units_per_coin']), (1000, 100))
            self.assertTrue(pause_wallet_writes('native-addon-replay'))
            recovered = fixture.client.post(path, {}, format='json')
            self.assertEqual(recovered.data.get('data'), receipt)
            self.assertEqual(OrderAddonPayment.objects.count(), 1)
            self.assertEqual(AddonPaymentNotice.objects.filter(payment=payment).count(), 1)
            self.assertEqual(Wallet.objects.get(pk=buyer.pk).balance, 0)

    def test_gift_single_and_basket_wait_for_book_resume_and_replay_original_receipt(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings

        from orders.models import Order
        from orders.tests.factories import make_order
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LEGACY_FORCE_AUTH_COMPAT=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False))
        info = {}
        for store, hostname in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
            info[store.slug] = GiftLifecycleMySQLTest._store(self, store, hostname)

        owner, unaffected = info[left.slug], info[right.slug]
        path = '/api/orders/gifts/send/'
        original = GiftLifecycleMySQLTest.single(owner, 'book-gift-original')
        old = owner['client'].post(path, original, format='json')
        self.assertEqual(old.data['code'], 0, old.data)

        def basket(store, units):
            return {'items': [{'gift_service_id': store['first'].pk, 'quantity': 1}],
                    'provider_id': store['provider'].pk, 'expected_amount': 2100 * (units // 10),
                    'coin_units_per_coin': units, 'client_request_id': 'book-gift-basket'}

        with store_context(left):
            provider = Wallet.objects.select_related('user').get(account=owner['provider']).user
            source = make_order(owner['wallet'].user, provider=provider, provider_account=owner['provider'],
                                status=Order.Status.COMPLETED, payment_status=Order.PaymentStatus.PAID)
            self.assertTrue(pause_wallet_writes('book-gift-cutover'))
        linked = f'/api/orders/orders/{source.pk}/tip/'
        for endpoint, payload in ((path, GiftLifecycleMySQLTest.single(owner, 'book-gift-single')),
                                  (path, basket(owner, 10)),
                                  (linked, {**basket(owner, 10), 'client_request_id': 'book-gift-linked'})):
            blocked = owner['client'].post(endpoint, payload, format='json')
            self.assertEqual((blocked.status_code, blocked.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        repeated = owner['client'].post(path, original, format='json')
        self.assertEqual((repeated.data.get('errorCode'), repeated.data.get('fundResult')), ('FUND_ALREADY_PROCESSED', old.data))
        recovered = owner['client'].post('/api/orders/gifts/receipt/', {'path': '/orders/gifts/send/',
            'payload': {key: value for key, value in original.items() if key != 'client_request_id'},
            'client_request_id': original['client_request_id']}, format='json')
        self.assertEqual(recovered.data['data']['fundResult'], old.data)
        other = unaffected['client'].post(path, basket(unaffected, 10), format='json')
        self.assertEqual(other.data['code'], 0, other.data)
        with store_context(left):
            self.assertEqual(Order.objects.filter(customer_account=owner['boss']).count(), 1)
            self.assertFalse(IdempotencyKey.objects.filter(account=owner['boss'],
                request_id__in=['book-gift-single', 'book-gift-basket', 'book-gift-linked']).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='book-gift-cutover')['changed'])
            self.assertTrue(resume_wallet_writes('book-gift-cutover', expected_coin_units=100))
        stale = owner['client'].post(linked, {**basket(owner, 10), 'client_request_id': 'book-gift-linked'}, format='json')
        self.assertEqual((stale.data.get('code'), stale.data.get('errorCode')), (409, 'WALLET_UNIT_CHANGED'), stale.data)
        current = owner['client'].post(linked, {**basket(owner, 100), 'client_request_id': 'book-gift-linked'}, format='json')
        self.assertEqual(current.data['code'], 0, current.data)
        self.assertEqual(current.data['data']['orders'][0]['source_order'], source.pk)
        for store, expected, ending in ((left, [(-2100, 10), (-21000, 100)], (958000, 100)),
                                         (right, [(-2100, 10)], (97900, 10))):
            with store_context(store):
                buyer = info[store.slug]['boss']
                debits = Transaction.objects.filter(wallet__account=buyer, tx_type='GIFT', amount__lt=0).order_by('pk')
                self.assertEqual(list(debits.values_list('amount', 'coin_units_per_coin')), expected)
                self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(account=buyer), ending)
                self.assertEqual(PointFundingLot.objects.values_list('remaining', 'coin_units_per_coin').get(account=buyer), ending)
                latest = debits.last()
                splits = latest.order.transactions.filter(tx_type__in=('GIFT', 'SHOP_INCOME'))
                self.assertEqual(sum(splits.values_list('amount', flat=True)), 0)
                self.assertEqual(set(splits.values_list('coin_units_per_coin', flat=True)), {ending[1]})

    def test_gift_context_reads_wallet_and_principal_from_one_snapshot(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event, current_thread
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from engagement.services import wallet_funding_parts
        from orders.tests.factories import make_console_user
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, _ = self.stores
        host = 'sl.esports.club'
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=[host],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False))
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': left, 'active': True})
        buyer = GiftLifecycleMySQLTest._store(self, left, host)
        with store_context(left):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            user = make_console_user(['wallet:adjust'])
            staff = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = staff
            user.admin_membership.save(update_fields=['account'])
            staff_token, _ = issue_account_tokens(staff)
        operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {staff_token}')
        path = '/api/orders/gifts/context/'
        query = {'provider_id': buyer['provider'].pk}
        wallet_read, continue_reading = Event(), Event()

        def before_parts(wallet, *args, **kwargs):
            if current_thread().name.startswith('gift-read'):
                wallet_read.set()
                if not continue_reading.wait(10):
                    raise TimeoutError('赠礼余额构成读取等待超时')
            return wallet_funding_parts(wallet, *args, **kwargs)

        def fetch_original():
            try:
                return buyer['client'].get(path, query)
            finally:
                connections.close_all()

        with patch('orders.views.wallet_funding_parts', side_effect=before_parts):
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix='gift-read') as worker:
                pending = worker.submit(fetch_original)
                try:
                    self.assertTrue(wallet_read.wait(10))
                    with store_context(left):
                        pause = 'gift-context-wallet-conversion'
                        self.assertTrue(pause_wallet_writes(pause))
                        self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
                        self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
                    adjusted = operator.post(f"/api/admin/wallets/{buyer['wallet'].pk}/adjust/", {
                        'amount': 1, 'coin_units_per_coin': 100, 'balance_kind': 'GIFT',
                        'remark': '隔离赠送一百分位', 'client_request_id': 'gift-context-wallet-adjust'}, format='json')
                    self.assertEqual(adjusted.data['code'], 0, adjusted.data)
                finally:
                    continue_reading.set()
                original = pending.result(timeout=10).data['data']
        self.assertEqual((original['balance'], original['prepaid_balance'], original['coin_units_per_coin']), (100000, 100000, 10))
        with store_context(left):
            Wallet.objects.filter(pk=buyer['wallet'].pk).update(account=None)
            missing = ClubAccount.objects.create_account(username='gift-context-no-wallet', account_type='BOSS')
            missing_token, _ = issue_account_tokens(missing)
        current = buyer['client'].get(path, query).data['data']
        self.assertEqual((current['balance'], current['prepaid_balance'], current['coin_units_per_coin']), (1000001, 1000000, 100))
        self.assertEqual([(row['id'], row['price'], row['unit_price']) for row in current['gifts']],
                         [(row['id'], row['price'] * 10, row['unit_price'] * 10) for row in original['gifts']])
        self.assertEqual(current['commission_threshold'], original['commission_threshold'] * 10)
        unknown = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {missing_token}').get(path, query)
        self.assertEqual((unknown.status_code, unknown.data.get('errorCode')), (503, 'WALLET_BOOK_READ_UNAVAILABLE'))
        with store_context(left):
            self.assertIsNone(Wallet.objects.get(pk=buyer['wallet'].pk).account_id)
            self.assertFalse(Wallet.objects.filter(account=missing).exists())

    def test_legacy_frozen_gift_full_refund_uses_current_wallet_and_original_sources(self):
        self._legacy_frozen_gift_cutover(prior_amount=0, provider_remainder=16800)

    def test_legacy_frozen_gift_remainder_replays_both_wallet_units(self):
        self._legacy_frozen_gift_cutover(prior_amount=501, provider_remainder=12790)

    def test_legacy_frozen_gift_equal_refunds_deliver_distinct_notices(self):
        self._legacy_frozen_gift_cutover(prior_amount=1050, provider_remainder=8400)

    def test_legacy_gift_refund_replays_after_original_income_release(self):
        self._legacy_frozen_gift_cutover(prior_amount=501, provider_remainder=12790, release_before_cutover=True)

    def test_legacy_immediate_gift_refund_keeps_paid_referral_and_uses_store_receipt(self):
        self._legacy_immediate_gift(same_wallet=False)

    def test_legacy_immediate_gift_refund_keeps_referral_in_the_recipient_wallet(self):
        self._legacy_immediate_gift(same_wallet=True)

    def test_legacy_immediate_gift_rounds_provider_recovery_and_posts_store_difference(self):
        self._legacy_immediate_gift(same_wallet=True, paid_amount=2110)

    def test_legacy_immediate_gift_posts_rounding_without_original_store_share(self):
        self._legacy_immediate_gift(same_wallet=False, paid_amount=2110, zero_shop=True)

    def test_legacy_immediate_gift_uses_cash_deposit_after_available_balance(self):
        self._legacy_immediate_gift(same_wallet=False, paid_amount=2110, use_cash_deposit=True)

    def test_legacy_immediate_whole_coin_gift_uses_cash_deposit(self):
        self._legacy_immediate_gift(same_wallet=True, zero_shop=True, use_cash_deposit=True)

    def test_legacy_immediate_gift_with_referral_replays_old_case_and_refunds_remainder(self):
        self._legacy_immediate_gift(same_wallet=False, paid_amount=2110, prior_route='case')

    def test_legacy_immediate_gift_with_referral_replays_old_direct_refund_and_refunds_remainder(self):
        self._legacy_immediate_gift(same_wallet=True, paid_amount=2110, prior_route='direct')

    def test_legacy_immediate_gift_remainder_requires_no_new_referral_funding_when_prior_used_it_all(self):
        self._legacy_immediate_gift(same_wallet=False, paid_amount=2110, prior_route='case', near_full=True)

    def test_legacy_immediate_gift_remainder_uses_cash_deposit_after_old_case_refund(self):
        self._legacy_immediate_gift(same_wallet=False, paid_amount=2110, prior_route='case', use_cash_deposit=True)

    def test_legacy_immediate_gift_without_referral_refunds_through_timely_case(self):
        self._legacy_immediate_gift(same_wallet=False, paid_amount=2110, has_referral=False)

    def test_legacy_immediate_gift_without_referral_uses_verified_cash_deposit(self):
        self._legacy_immediate_gift(same_wallet=True, paid_amount=2110, has_referral=False, use_cash_deposit=True)

    def test_modern_zero_clock_gift_with_missing_clocks_does_not_gain_legacy_refund_window(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from console.settlement_clocks import save_clocks
        from orders.models import Order
        from orders.tests.factories import make_console_user
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
        from wallet.settlement_clocks import current_rules

        store = self.stores[0]
        host = 'sl.esports.club'
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=[host], LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
            CELERY_TASK_ALWAYS_EAGER=False))
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        gift = GiftLifecycleMySQLTest._store(self, store, host)
        with store_context(store):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            save_clocks({'aftersale_hours': 0, 'income_freeze_hours': 0, 'expected_version': current_rules()['version']})
            employee = make_console_user(['order:view', 'order:refund'])
            actor = get_or_create_account_for_legacy_user(employee)
            employee.admin_membership.account = actor
            employee.admin_membership.save(update_fields=['account'])
            token = issue_account_tokens(actor)[0]
        response = gift['client'].post('/api/orders/gifts/send/', GiftLifecycleMySQLTest.single(gift, 'modern-zero-clocks'),
                                      format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        order_id = response.data['data']['id']
        with store_context(store):
            order = Order.objects.get(pk=order_id)
            self.assertEqual((order.gift_aftersale_hours, order.gift_freeze_hours, order.gift_provider_business_cycle),
                             (0, 0, gift['provider'].business_cycle))
            self.assertFalse(IncomeHold.objects.filter(income_transaction__order=order).exists())
            Order.objects.filter(pk=order.pk).update(gift_aftersale_hours=None, gift_freeze_hours=None)
            self.assertTrue(pause_wallet_writes('modern-zero-clocks-cutover'))
            self.assertTrue(convert_live_wallets(pause_request_id='modern-zero-clocks-cutover')['changed'])
            self.assertTrue(resume_wallet_writes('modern-zero-clocks-cutover', expected_coin_units=100))
        opened = gift['client'].post(f'/api/orders/orders/{order_id}/aftersale/', {
            'reason': '隔离核对丢失的售后时钟', 'client_request_id': 'modern-zero-clock-invalid-case',
        }, format='json')
        self.assertNotEqual(opened.data['code'], 0, opened.data)
        operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')
        preview = operator.get(f'/api/admin/orders/{order_id}/refund-preview/')
        self.assertEqual(preview.data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE', preview.data)
        with store_context(store):
            self.assertFalse(order.aftersales.exists())
            self.assertFalse(order.refund_records.exists())

    def _legacy_immediate_gift(self, *, same_wallet, paid_amount=2100, zero_shop=False,
                                       use_cash_deposit=False, prior_route=None, near_full=False, has_referral=True):
        from datetime import timedelta
        from tempfile import TemporaryDirectory
        from uuid import uuid4

        from django.test import override_settings
        from rest_framework.test import APIClient
        from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_settlement_time
        from console.gift_roi import costs
        from console.models import BusinessDictionaryItem
        from console.payroll_models import OperatingCost, PayrollEventBarrier, SalaryPlan
        from engagement.services import allocate_order_points
        from orders.gift_wallet_evidence import gift_uses_precise_wallet
        from orders.models import AfterSale, Order, OrderRefund, ReferralRefundFunding
        from orders.referral_evidence import record_referral_principal
        from orders.referral_refund_funding import verify_replay
        from orders.tests.factories import make_console_user, make_order, make_user
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.db import transaction
        from stores.models import (PlatformAccount, PlatformPassRepaymentOperation, PlatformReferralFundingOperation,
                                   PlatformRoleGrant, StoreDomain)
        from stores.platform_auth import issue_tokens
        from users.models import EscortProfile, PassReceiptUsageEvent
        from wallet.models import CashDepositTopup, WalletBookWriteGate, get_platform_wallet
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
        from wallet.services import get_wallet

        store, other_store = self.stores[::-1] if same_wallet else self.stores
        host = 'xa.esports.club' if same_wallet else 'sl.esports.club'
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=[host, 'admin.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True, RECEIPT_USAGE_LEDGER_ENABLED=True,
            REFERRAL_REFUND_FUNDING_ENABLED=True, ORDER_REFUND_NOTICE_RECOVERY_ENABLED=True, KOOK_ENABLED=False,
            WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
            REFUND_DEPOSIT_DEFICIT_ENABLED=use_cash_deposit))
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
        gift = GiftLifecycleMySQLTest._store(self, store, host)
        if has_referral:
            finance = PlatformAccount(username='legacy-gift-finance', phone='13800001111', is_phone_verified=True)
            finance.set_password('platform-password')
            finance.save()
            PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug=store.slug)
            platform = APIClient(HTTP_HOST='admin.esports.club',
                                 HTTP_AUTHORIZATION=f"Bearer {issue_tokens(finance, 'SMS', finance.phone)[0]}")

        def ok(response):
            self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
            return response.data['data']

        with store_context(store), transaction.atomic():
            WalletBookWriteGate.objects.get_or_create(pk=1)
            employee = make_console_user(['order:view', 'order:refund', 'roi:view', 'salary:edit',
                                          'escort:deposit_topup', 'escort:deposit_refund', 'wallet:adjust'])
            if use_cash_deposit and zero_shop:
                staff = ClubAccount.objects.create_account(username='gift-cash-staff', account_type='STAFF')
            else:
                staff = get_or_create_account_for_legacy_user(employee)
            employee.admin_membership.account = staff
            employee.admin_membership.save(update_fields=['account'])
            staff_token = issue_account_tokens(staff)[0]
            provider = Wallet.objects.get(account=gift['provider'])
            if not has_referral:
                inviter = inviter_account = inviter_wallet = None
            elif same_wallet:
                inviter, inviter_account, inviter_wallet = provider.user, gift['provider'], provider
            else:
                inviter = make_user()
                inviter_account = get_or_create_account_for_legacy_user(inviter)
                link_legacy_relations(inviter, inviter_account)
                inviter_wallet = get_wallet(user=inviter, account=inviter_account, for_update=True)
            store_wallet = get_platform_wallet(for_update=True)
            paid_at = timezone.now()
            # Recreate the old import journal. The pre-freeze writer posted all
            # three shares directly, including the labelled inviter credit.
            gift['first'].price = paid_amount
            gift['first'].save(update_fields=['price'])
            platform_cut = paid_amount * 20 // 100
            provider_amount = paid_amount - platform_cut
            paid_referral = (platform_cut if zero_shop else platform_cut // 2) if has_referral else 0
            shop_amount = platform_cut - paid_referral
            if zero_shop and not use_cash_deposit:
                # Give the provider separate available funds for the extra debit.
                provider.balance += 2
                provider.save(update_fields=['balance'])
                Transaction.objects.create(wallet=provider, tx_type='REWARD', amount=2,
                    balance_before=0, balance_after=2, remark='隔离取整可用余额')
            order = make_order(gift['wallet'].user, service=gift['first'], provider=provider.user,
                customer_account=gift['boss'], provider_account=gift['provider'], inviter=inviter,
                inviter_account=inviter_account, amount=paid_amount, original_amount=paid_amount, game_rounds=1,
                status=Order.Status.COMPLETED, payment_status=Order.PaymentStatus.PAID, completed_at=paid_at,
                settled_at=paid_at, settlement_mode=Order.SettlementMode.COMPLETION,
                commission_rate=20, provider_income=provider_amount, inviter_commission=paid_referral, shop_income=shop_amount)
            Order.objects.filter(pk=order.pk).update(gift_aftersale_hours=None, gift_freeze_hours=None)
            allocate_order_points(order, gift['wallet'], gift['wallet'].balance, principal_only=True, units=10)
            for wallet, kind, delta, remark in (
                (gift['wallet'], 'GIFT', -paid_amount, '礼物打赏'),
                (provider, 'GIFT', provider_amount, '收到礼物'),
                (inviter_wallet, 'INCOME', paid_referral, '礼物推荐分佣'),
                (store_wallet, 'SHOP_INCOME', shop_amount, '礼物平台收入'),
            ):
                if not delta:
                    continue
                before = wallet.balance
                wallet.balance += delta
                wallet.save(update_fields=['balance'])
                posting = Transaction.objects.create(order=order, wallet=wallet, tx_type=kind, amount=delta,
                    balance_before=before, balance_after=wallet.balance, remark=f'{remark}：{order.order_no}')
                if kind == 'INCOME':
                    referral = posting
                    record_referral_principal(posting)

        operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {staff_token}')
        deposit_start = 0
        deposit_used = 0
        if use_cash_deposit:
            with store_context(store):
                profile = EscortProfile.objects.get(account=gift['provider'])
                profile.deposit_mode = 'CASH'
                profile.deposit_paid = 0
                profile.save(update_fields=['deposit_mode', 'deposit_paid'])
                initial_paid = profile.effective_deposit_required
            ok(operator.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                'amount': initial_paid, 'reason': '隔离旧礼物现金押金', 'reference': 'GIFT-CASH-TEST',
                'client_request_id': 'gift-cash-deposit'}, format='multipart'))
            deposit_start = initial_paid * 10
        preview_path = f'/api/admin/orders/{order.pk}/refund-preview/'
        case_entry = f'/api/orders/orders/{order.pk}/aftersale/'
        if has_referral:
            prefix = f'/api/admin/platform/pass-refund-repayments/{store.slug}'
            claim = ok(platform.post(f'{prefix}/register', {'request_id': str(uuid4()), 'external_reference': 'TEST-GIFT-01',
                'amount': paid_referral, 'received_at': timezone.now().isoformat(), 'evidence': '隔离历史佣金门店到账凭据'}, format='json'))
            claim_path = f"{prefix}/{claim['claim_id']}"
            ok(platform.post(f'{claim_path}/verify', {'request_id': str(uuid4())}, format='json'))

        def open_case(key):
            return ok(gift['client'].post(case_entry, {
                'reason': '隔离历史礼物退款', 'client_request_id': key,
            }, format='json'))

        case = open_case('legacy-referral-gift-case') if prior_route != 'direct' else None
        if prior_route:
            old_amount, old_provider, old_shop, old_referral = (2109, 1687, 211, 211) if near_full else (501, 401, 50, 50)
            reservation = {'request_id': str(uuid4()), 'order_id': order.pk, 'amount': old_referral, 'refund_amount': old_amount}
            prior_funding = ok(platform.post(f'{claim_path}/referral-refund-allocation', reservation, format='json'))
            old_path = (f"/api/admin/aftersales/{case['id']}/refund/" if prior_route == 'case'
                        else f'/api/admin/orders/{order.pk}/refund/')
            reason_key = 'resolution' if prior_route == 'case' else 'reason'
            with store_context(store), override_settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=False):
                old_quote = ok(operator.get(preview_path, {'refund_amount': old_amount, 'coin_units_per_coin': 10}))
                self.assertTrue(old_quote['eligible'], old_quote)
                old_request = {'refund_amount': old_amount, 'coin_units_per_coin': 10, 'plan_token': old_quote['plan_token'],
                               reason_key: '历史首笔部分退款', 'client_request_id': 'legacy-referral-partial'}
                ok(operator.post(old_path, old_request, format='json'))
                old_refund = order.refund_records.select_related('customer_transaction').get()
                self.assertEqual((old_refund.amount, old_refund.customer_transaction.amount,
                                  old_refund.customer_transaction.coin_units_per_coin), (old_amount, old_amount, 10))
                self.assertEqual(ReferralRefundFunding.objects.get(refund=old_refund).pk, prior_funding['allocation_id'])
                self.assertCountEqual(old_refund.recovery_lines.values_list('source', 'amount'),
                                      [('INCOME', -old_provider), ('COMMISSION', -old_shop)])
            with store_context(store):
                new_case = open_case('legacy-referral-gift-remainder')
                if case:
                    self.assertEqual(new_case['id'], case['id'])
                case = new_case
        with store_context(store):
            self.assertTrue(pause_wallet_writes('legacy-referral-gift'))
            self.assertTrue(convert_live_wallets(pause_request_id='legacy-referral-gift')['changed'])
            self.assertTrue(resume_wallet_writes('legacy-referral-gift', expected_coin_units=100))
        if not has_referral:
            path = f"/api/admin/aftersales/{case['id']}/refund/"
            with store_context(store), mysql_settlement_time(paid_at + timedelta(hours=73)):
                ok(operator.post(f'/api/admin/wallets/{provider.pk}/adjust/', {
                    'amount': -11 if use_cash_deposit else 20, 'coin_units_per_coin': 100,
                    'remark': '隔离即时礼物退款的可用余额', 'client_request_id': 'legacy-gift-no-referral-available',
                }, format='json'))
                if not use_cash_deposit:
                    from wallet.models import SettlementClockEvidence

                    # A clock receipt without its original hold cannot prove an immediate payout.
                    with transaction.atomic():
                        SettlementClockEvidence.objects.create(order=order, subject_type='HOLD', subject_id=order.pk,
                            operation='FREEZE', observed_at=paid_at, clock_evidence={})
                        self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
                        transaction.set_rollback(True)
                    with transaction.atomic():
                        order.transactions.filter(tx_type='SHOP_INCOME').update(amount=421)
                        self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
                        transaction.set_rollback(True)
                    with transaction.atomic():
                        Order.objects.filter(pk=order.pk).update(gift_aftersale_hours=0, gift_freeze_hours=0)
                        self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
                        transaction.set_rollback(True)
                    with transaction.atomic():
                        AfterSale.objects.filter(pk=case['id']).update(status='RESOLVED')
                        self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_CASE_REQUIRED')
                        late = gift['client'].post(case_entry, {'reason': '隔离验证逾期重开',
                            'client_request_id': 'legacy-gift-no-referral-late'}, format='json')
                        self.assertNotEqual(late.data['code'], 0, late.data)
                        self.assertFalse(order.aftersales.filter(status='OPEN').exists())
                        transaction.set_rollback(True)
                quote = ok(operator.get(preview_path))
                self.assertEqual((quote['eligible'], quote['refund_amount'], quote['referral_store_funding'],
                                  quote['rounding_to_store_amount']), (True, 21100, 0, 20))
                self.assertEqual(quote['gift_wallet_refund'], {'full_refund_only': True, 'aftersale_id': case['id']})
                provider_plan = next(row for row in quote['recoveries'] if row['role'] == 'PROVIDER')
                self.assertEqual(provider_plan['rounding_to_store_amount'], 20)
                request = {'refund_amount': 21100, 'coin_units_per_coin': 100, 'plan_token': quote['plan_token'],
                           'resolution': '退清历史即时礼物本金', 'client_request_id': 'legacy-gift-no-referral-refund'}
                direct = {'refund_amount': 21100, 'coin_units_per_coin': 100, 'plan_token': quote['plan_token'],
                          'reason': request['resolution'], 'client_request_id': 'legacy-gift-no-referral-direct'}
                blocked = operator.post(f'/api/admin/orders/{order.pk}/refund/', direct, format='json')
                self.assertEqual(blocked.data.get('errorCode'), 'REFUND_CASE_REQUIRED', blocked.data)
                self.assertFalse(order.refund_records.exists())
                self.assertEqual(ok(operator.post(path, request, format='json'))['status'], 'REFUNDED')
                refund = order.refund_records.get()
                self.assertEqual((refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin),
                                 (21100, 100))
                self.assertCountEqual(refund.recovery_lines.values_list('source', 'amount'),
                                      [('INCOME', -16880), ('COMMISSION', -4220)])
                self.assertFalse(ReferralRefundFunding.objects.filter(order=order).exists())
                self.assertFalse(IncomeHold.objects.filter(income_transaction__order=order).exists())
                self.assertCountEqual(refund.notice_intents.filter(wallet_transaction=refund.customer_transaction,
                    message__isnull=False).values_list('account_id', flat=True), (gift['boss'].pk, gift['provider'].pk))
                self.assertEqual(Wallet.objects.get(pk=gift['wallet'].pk).balance, 1000000)
                self.assertEqual(Wallet.objects.get(pk=provider.pk).balance, 0)
                deposit = 31 if use_cash_deposit else 0
                self.assertEqual(Wallet.objects.get(pk=store_wallet.pk).balance, deposit_start + 20 - deposit)
                row = ok(operator.get(f'/api/admin/orders/{order.pk}/'))['refund_summary']['records'][0]
                self.assertEqual((row['rounding_to_store']['amount'], row.get('deposit_deduction', 0)), (20, deposit))
                self.assertEqual(row['rounding_to_store']['coin_units_per_coin'], 100)
                self.assertIsNone(row['referral_store_funding'])
                if deposit:
                    self.assertEqual(row['deduction_coin_units_per_coin'], 100)
                    self.assertEqual(refund.deposit_deficits.get().amount_hundredths, deposit)
                self.assertTrue(pause_wallet_writes('legacy-gift-no-referral-replay'))
                self.assertEqual(ok(operator.post(path, request, format='json'))['status'], 'REFUNDED')
                self.assertEqual(order.refund_records.count(), 1)
            return
        if prior_route:
            remainder, final_provider, final_shop, final_referral, final_rounding = (
                (1, 1, 0, 0, 90) if near_full else (1609, 1287, 161, 161, 30))
            original_op = PlatformReferralFundingOperation.objects.get(pk=prior_funding['operation_id'])
            PlatformReferralFundingOperation.objects.filter(pk=original_op.pk).update(completed_at=paid_at + timedelta(hours=1))
            self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
            PlatformReferralFundingOperation.objects.filter(pk=original_op.pk).update(completed_at=original_op.completed_at)
            ok(operator.post(f'/api/admin/wallets/{provider.pk}/adjust/', {
                'amount': -10 if use_cash_deposit else final_rounding, 'coin_units_per_coin': 100,
                'remark': '隔离旧礼物退款前的可用余额',
                'client_request_id': 'gift-remainder-available'}, format='json'))
            if final_referral:
                self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_REFERRAL_STORE_FUNDING_REQUIRED')
                remaining_funding = {'request_id': str(uuid4()), 'order_id': order.pk, 'amount': final_referral,
                                     'refund_amount': remainder}
                funded = ok(platform.post(f'{claim_path}/referral-refund-allocation', remaining_funding, format='json'))
            path = f"/api/admin/aftersales/{case['id']}/refund/"
            with store_context(store), mysql_settlement_time(paid_at + timedelta(hours=73)):
                quote = ok(operator.get(preview_path))
                self.assertEqual((quote['refund_amount'], quote['refunded_amount'], quote['referral_store_funding'],
                                  quote['rounding_to_store_amount']),
                                 (remainder * 10, old_amount * 10, final_referral * 10, final_rounding))
                last_request = {'refund_amount': remainder * 10, 'coin_units_per_coin': 100, 'plan_token': quote['plan_token'],
                                'resolution': '退清旧礼物剩余本金', 'client_request_id': 'legacy-referral-remainder'}
                self.assertEqual(ok(operator.post(path, last_request, format='json'))['status'], 'REFUNDED')
                last = order.refund_records.exclude(pk=old_refund.pk).get()
                self.assertEqual((last.amount, last.customer_transaction.amount, last.customer_transaction.coin_units_per_coin),
                                 (remainder, remainder * 10, 100))
                if final_referral:
                    self.assertEqual(ReferralRefundFunding.objects.get(refund=last).pk, funded['allocation_id'])
                else:
                    self.assertFalse(ReferralRefundFunding.objects.filter(refund=last).exists())
                lines = [('INCOME', -final_provider * 10)]
                if final_shop:
                    lines.append(('COMMISSION', -final_shop * 10))
                self.assertCountEqual(last.recovery_lines.values_list('source', 'amount'), lines)
                self.assertFalse(referral.reversals.exists())
                deposit_used = 40 if use_cash_deposit else 0
                self.assertEqual(Wallet.objects.get(pk=store_wallet.pk).balance, deposit_start - deposit_used + final_rounding)
                self.assertEqual(Wallet.objects.get(pk=gift['wallet'].pk).balance, 1000000)
                records = ok(operator.get(f'/api/admin/orders/{order.pk}/'))['refund_summary']['records']
                by_id = {row['id']: row for row in records}
                self.assertNotIn('rounding_to_store', by_id[old_refund.pk])
                self.assertEqual(by_id[last.pk]['rounding_to_store']['amount'], final_rounding)
                for row, provider_amount, rounding_amount in ((old_refund, old_provider, 0), (last, final_provider, final_rounding)):
                    credit_at = row.customer_transaction.created_at
                    period = costs(order.pk, credit_at, credit_at + timedelta(microseconds=1))
                    self.assertEqual((period['provider'], period['gift_refund_rounding_hundredths']),
                                     (-provider_amount * 10, rounding_amount))
                if use_cash_deposit:
                    self.assertNotIn('cash_deposit_funding', by_id[old_refund.pk])
                    self.assertEqual(by_id[last.pk]['deposit_deduction'], deposit_used)
                    replenish = {'amount': deposit_used // 10, 'reason': '隔离补足末笔礼物退款押金',
                                 'reference': 'GIFT-REMAINDER-CASH', 'client_request_id': 'gift-remainder-cash-repaid'}
                    ok(operator.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', replenish, format='multipart'))
                    gap = last.deposit_deficits.get()
                    self.assertEqual(gap.remaining_hundredths, 0)
                    wait = ok(operator.get(f'/api/admin/escorts/{profile.pk}/deposit-refund/'))
                    self.assertEqual(wait['wait_status'], 'WAITING', wait)
                self.assertTrue(pause_wallet_writes('legacy-referral-remainder-replay'))
                ok(operator.post(old_path, old_request, format='json'))
                self.assertEqual(ok(operator.post(path, last_request, format='json'))['status'], 'REFUNDED')
                self.assertEqual(order.refund_records.count(), 2)
                PlatformReferralFundingOperation.objects.filter(pk=original_op.pk).update(completed_at=last.created_at)
                damaged = operator.post(path, last_request, format='json')
                self.assertEqual((damaged.status_code, damaged.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'))
                PlatformReferralFundingOperation.objects.filter(pk=original_op.pk).update(completed_at=original_op.completed_at)
            return
        rounding = (-provider_amount % 10) * 10
        refund_credit = paid_amount * 10
        provider_recovery = provider_amount * 10
        if use_cash_deposit:
            cash_wallet_shortfall = 10 if zero_shop else 11
            deposit_used = rounding + cash_wallet_shortfall
            ok(operator.post(f'/api/admin/wallets/{provider.pk}/adjust/', {
                'amount': -cash_wallet_shortfall - (paid_referral * 10 if same_wallet else 0), 'coin_units_per_coin': 100,
                'remark': '隔离先使用部分已入账余额',
                'client_request_id': 'gift-cash-available'}, format='json'))
        shop_recovery = shop_amount * 10
        self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_REFERRAL_STORE_FUNDING_REQUIRED')
        reservation = {'request_id': str(uuid4()), 'order_id': order.pk, 'amount': paid_referral, 'refund_amount': paid_amount}
        funding = ok(platform.post(f'{claim_path}/referral-refund-allocation', reservation, format='json'))
        self.assertEqual(ok(platform.post(f'{claim_path}/referral-refund-allocation', reservation, format='json')), funding)
        operation = PlatformReferralFundingOperation.objects.get(pk=funding['operation_id'])
        verification = PlatformPassRepaymentOperation.objects.get(claim_id=operation.claim_id, kind='VERIFY')
        self.assertEqual(platform.get(
            f'/api/admin/platform/referral-funding/{other_store.slug}/orders/{order.pk}/quote',
            {'refund_amount': paid_amount}).status_code, 404)
        case_path = f"/api/admin/aftersales/{case['id']}/refund/"
        actual_at = paid_at + timedelta(hours=73)
        if zero_shop and not use_cash_deposit:
            local_midnight = timezone.localtime(actual_at).replace(hour=0, minute=0, second=0, microsecond=0)
            actual_at = (local_midnight + timedelta(days=1)).astimezone(paid_at.tzinfo)
        with store_context(store), mysql_settlement_time(actual_at):
            event = PassReceiptUsageEvent.objects.get(state__receipt_id=funding['receipt_id'], kind='REFERRAL')
            PassReceiptUsageEvent.objects.filter(pk=event.pk).update(event_hash='0' * 64)
            self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_REFERRAL_STORE_FUNDING_REQUIRED')
            PassReceiptUsageEvent.objects.filter(pk=event.pk).update(event_hash=event.event_hash)
            PlatformReferralFundingOperation.objects.filter(pk=operation.pk).update(completed_at=actual_at + timedelta(seconds=1))
            self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_REFERRAL_STORE_FUNDING_REQUIRED')
            PlatformReferralFundingOperation.objects.filter(pk=operation.pk).update(completed_at=operation.completed_at)
            if zero_shop and not use_cash_deposit:
                Wallet.objects.filter(pk=provider.pk).update(balance=provider_recovery)
                short = ok(operator.get(preview_path))
                self.assertFalse(short['eligible'])
                self.assertEqual(short['shortfalls'], [{'wallet_id': provider.pk, 'account_id': gift['provider'].pk,
                    'required': provider_recovery + rounding, 'available': provider_recovery, 'shortfall': rounding}])
                blocked = operator.post(case_path, {'refund_amount': refund_credit, 'coin_units_per_coin': 100,
                    'plan_token': short['plan_token'], 'resolution': '余额不足的隔离退款', 'client_request_id': 'gift-rounding-short'},
                    format='json')
                self.assertEqual(blocked.data.get('errorCode'), 'REFUND_RECOVERY_INSUFFICIENT')
                self.assertFalse(order.refund_records.exists())
                Wallet.objects.filter(pk=provider.pk).update(balance=provider_recovery + rounding)
            if use_cash_deposit:
                original_cash = CashDepositTopup.objects.get(profile=profile)
                CashDepositTopup.objects.filter(pk=original_cash.pk).update(reference_key=None)
                self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_DEPOSIT_SOURCE_REVIEW')
                CashDepositTopup.objects.filter(pk=original_cash.pk).update(reference_key=original_cash.reference_key)
            if use_cash_deposit and shop_recovery:
                Wallet.objects.filter(pk=store_wallet.pk).update(balance=deposit_start + shop_recovery - 1)
                short = ok(operator.get(preview_path))
                self.assertFalse(short['eligible'])
                self.assertEqual(short['shortfalls'], [{'wallet_id': store_wallet.pk, 'account_id': None,
                    'required': shop_recovery, 'available': shop_recovery - 1, 'shortfall': 1}])
                blocked = operator.post(case_path, {'refund_amount': refund_credit, 'coin_units_per_coin': 100,
                    'plan_token': short['plan_token'], 'resolution': '门店自有余额不足', 'client_request_id': 'gift-cash-store-short'},
                    format='json')
                self.assertEqual(blocked.data.get('errorCode'), 'REFUND_RECOVERY_INSUFFICIENT')
                self.assertFalse(order.refund_records.exists())
                profile.refresh_from_db()
                self.assertEqual(profile.deposit_paid_hundredths, deposit_start)
                Wallet.objects.filter(pk=store_wallet.pk).update(balance=deposit_start + shop_recovery)
            quote = ok(operator.get(preview_path))
            self.assertEqual((quote['eligible'], quote['coin_units_per_coin'], quote['refund_amount'],
                              quote['recovery_total'], quote['referral_store_funding']),
                             (True, 100, refund_credit, provider_recovery + shop_recovery, paid_referral * 10))
            self.assertEqual(quote['gift_wallet_refund'], {'full_refund_only': True, 'aftersale_id': case['id']})
            self.assertEqual(quote.get('rounding_to_store_amount', 0), rounding)
            if not rounding:
                self.assertNotIn('rounding_to_store_amount', quote)
            if use_cash_deposit:
                provider_plan = next(item for item in quote['recoveries'] if item['role'] == 'PROVIDER')
                self.assertEqual((provider_plan['available_required'], provider_plan['deposit_amount']),
                                 (provider_recovery - cash_wallet_shortfall, deposit_used))
            request = {'refund_amount': refund_credit, 'coin_units_per_coin': 100, 'plan_token': quote['plan_token'],
                       'resolution': '凭原已发佣金和补资退清', 'client_request_id': 'legacy-referral-refund'}
            self.assertEqual(ok(operator.post(case_path, request, format='json'))['status'], 'REFUNDED')
            order.refresh_from_db()
            refund = order.refund_records.get()
            self.assertFalse(gift_uses_precise_wallet(order))
            self.assertEqual((refund.amount, refund.recovered_amount, refund.customer_transaction.amount,
                              refund.customer_transaction.coin_units_per_coin),
                             (paid_amount, provider_amount + shop_amount, refund_credit, 100))
            expected_lines = [('INCOME', -provider_recovery)]
            if shop_amount:
                expected_lines.append(('COMMISSION', -shop_recovery))
            self.assertCountEqual(refund.recovery_lines.values_list('source', 'amount'), expected_lines)
            self.assertEqual(ReferralRefundFunding.objects.get(refund=refund).pk, funding['allocation_id'])
            self.assertFalse(referral.reversals.exists())
            self.assertFalse(IncomeHold.objects.filter(income_transaction__order=order).exists())
            inviter_wallet.refresh_from_db()
            self.assertEqual((inviter_wallet.balance, inviter_wallet.coin_units_per_coin),
                             (0 if same_wallet and use_cash_deposit else paid_referral * 10 - (rounding if same_wallet else 0),
                              100))
            self.assertEqual(refund.notice_intents.filter(account=gift['provider'],
                wallet_transaction_id=refund.customer_transaction_id, message__isnull=False).count(), 1)
            admin_record = ok(operator.get(f'/api/admin/orders/{order.pk}/'))['refund_summary']['records'][0]
            self.assertEqual(admin_record['wallet_credit']['amount'], refund_credit)
            self.assertEqual(admin_record['referral_store_funding']['amount'], paid_referral)
            self.assertEqual(admin_record['referral_store_funding']['coin_units_per_coin'], 10)
            self.assertEqual(costs(order.pk, paid_at, actual_at)['provider'], provider_recovery)
            self.assertEqual(costs(order.pk, paid_at, actual_at)['referral'], paid_referral * 10)
            self.assertEqual(costs(order.pk, actual_at, actual_at + timedelta(hours=1))['provider'], -provider_recovery)
            self.assertEqual(costs(order.pk, actual_at, actual_at + timedelta(hours=1))['referral'], 0)
            if rounding or use_cash_deposit:
                provider_auth = issue_account_tokens(gift['provider'])[0]
                provider_client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {provider_auth}')
                provider_summary = ok(provider_client.get(f'/api/orders/orders/{order.pk}/'))['refund_summary']
                self.assertEqual(provider_summary['income_coin_units_per_coin'], 100)
            if rounding:
                result = admin_record['rounding_to_store']
                self.assertEqual((result['amount'], result['coin_units_per_coin']), (rounding, 100))
                debit = order.transactions.get(pk=result['debit_id'])
                credit = order.transactions.get(pk=result['credit_id'])
                self.assertEqual((debit.wallet_id, debit.tx_type, debit.amount), (provider.pk, 'REFUND', -rounding))
                self.assertEqual((credit.wallet_id, credit.tx_type, credit.amount), (store_wallet.pk, 'SHOP_INCOME', rounding))
                self.assertEqual(debit.balance_after, debit.balance_before - rounding)
                self.assertEqual(credit.balance_after, credit.balance_before + rounding)
                self.assertEqual(Wallet.objects.get(pk=store_wallet.pk).balance, deposit_start - deposit_used + rounding)
                provider.refresh_from_db()
                self.assertEqual(provider.balance, paid_referral * 10 - rounding if same_wallet else 0)
                self.assertEqual(provider_summary['records'][0]['rounding_to_store_amount'], rounding)
                self.assertEqual(provider_summary['referral_net_income'], paid_referral * 10 if same_wallet else 0)
                if zero_shop:
                    # Model one atomic refund whose wallet writes straddle local midnight.
                    before_midnight = actual_at - timedelta(microseconds=1)
                    reversals = list(refund.recovery_lines.values_list('reversal_transaction_id', flat=True))
                    OrderRefund.objects.filter(pk=refund.pk).update(created_at=before_midnight)
                    Transaction.objects.filter(pk__in=[debit.pk, credit.pk, *reversals]).update(created_at=before_midnight)
                refund_day = timezone.localdate(actual_at)
                paid_day = timezone.localdate(paid_at).isoformat()
                category, _ = BusinessDictionaryItem.objects.get_or_create(type='COST_CATEGORY', code='AD_SPEND',
                    defaults={'name': '投流'})
                position, _ = BusinessDictionaryItem.objects.get_or_create(type='SALARY_POSITION', code='OPERATIONS',
                    defaults={'name': '运营'})
                OperatingCost.objects.create(day=refund_day, amount_fen=0, created_by=staff, category=category)
                salary = SalaryPlan.objects.create(name='隔离取整回归零薪资', position=position)
                assigned = operator.post('/api/admin/salary-assignments/', {
                    'month': refund_day.strftime('%Y-%m'), 'account': staff.pk, 'plan': salary.pk,
                }, format='json')
                self.assertEqual((assigned.status_code, assigned.data['code']), (201, 0), assigned.data)
                PayrollEventBarrier.objects.get_or_create(pk=1)
                with override_settings(PAYROLL_REFUND_ACCOUNTING_ENABLED=True,
                                       PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True):
                    paid_roi = ok(operator.get('/api/admin/operating-roi/', {'start_date': paid_day, 'end_date': paid_day}))
                    refund_roi = ok(operator.get('/api/admin/operating-roi/', {
                        'start_date': refund_day.isoformat(), 'end_date': refund_day.isoformat()}))
                    if zero_shop:
                        prior_day = timezone.localdate(before_midnight).isoformat()
                        prior_roi = ok(operator.get('/api/admin/operating-roi/', {'start_date': prior_day, 'end_date': prior_day}))
                        self.assertEqual(prior_roi['operating']['gift_refund_rounding_income_fen'], 0)
                        self.assertEqual(prior_roi['operating']['realized_shop_income_fen'], rounding // 10)
                    store_day = prior_day if zero_shop else refund_day.isoformat()
                    Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10)
                    damaged_roi = ok(operator.get('/api/admin/operating-roi/', {'start_date': store_day, 'end_date': store_day}))
                    self.assertIsNone(damaged_roi['operating']['realized_shop_income_fen'])
                    self.assertIsNone(damaged_roi['operating']['gift_refund_rounding_income_fen'])
                    Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=100)
                    if zero_shop:
                        for field, value in {'remark': '隔离篡改取整备注', 'status': 'FAILED', 'tx_type': 'REFUND'}.items():
                            with self.subTest(field=field):
                                Transaction.objects.filter(pk=credit.pk).update(**{field: value})
                                damaged_roi = ok(operator.get('/api/admin/operating-roi/', {
                                    'start_date': store_day, 'end_date': store_day}))
                                Transaction.objects.filter(pk=credit.pk).update(**{field: getattr(credit, field)})
                                self.assertIsNone(damaged_roi['operating']['realized_shop_income_fen'])
                if zero_shop:
                    OrderRefund.objects.filter(pk=refund.pk).update(created_at=refund.created_at)
                    Transaction.objects.filter(pk__in=[debit.pk, credit.pk, *reversals]).update(created_at=actual_at)
                self.assertEqual(paid_roi['operating']['referral_cost_fen'], paid_referral)
                self.assertEqual(paid_roi['operating']['gift_refund_rounding_income_fen'], 0)
                self.assertEqual(refund_roi['operating']['gift_refund_rounding_income_fen'], rounding // 10)
                self.assertEqual(refund_roi['operating']['realized_shop_income_fen'],
                                 0 if zero_shop else (rounding - shop_recovery) // 10)
                self.assertTrue(refund_roi['provisional']['complete'], refund_roi['provisional']['invalid_salary_months'])
                self.assertEqual(refund_roi['provisional']['profit_fen'], -paid_amount + provider_amount + rounding // 10)
            if use_cash_deposit:
                from wallet.cash_deposits import verify_cash_deposit_balance
                from wallet.deposit_amounts import deposit_pool_balance

                gap = refund.deposit_deficits.get()
                profile.refresh_from_db()
                store_wallet.refresh_from_db()
                provider.refresh_from_db()
                self.assertEqual((gap.source_kind, gap.amount_hundredths, gap.remaining_hundredths),
                                 ('DIRECT', deposit_used, deposit_used))
                self.assertEqual(profile.deposit_paid_hundredths, deposit_start - deposit_used)
                self.assertEqual(deposit_pool_balance(store_wallet), deposit_start - deposit_used)
                self.assertEqual((provider.balance, store_wallet.balance), (0, deposit_start - deposit_used + rounding))
                self.assertEqual(admin_record['deduction_coin_units_per_coin'], 100)
                for view in (admin_record, provider_summary, provider_summary['records'][0]):
                    self.assertEqual((view['wallet_deduction'], view['deposit_deduction']),
                                     (provider_recovery - cash_wallet_shortfall, deposit_used))
                cash_proof = admin_record['cash_deposit_funding']
                deposit_credit = order.transactions.get(pk=cash_proof['credit_id'])
                self.assertEqual((deposit_credit.amount, gap.source_store_transaction.amount), (deposit_used, -deposit_used))
                self.assertEqual((deposit_credit.coin_units_per_coin, cash_proof['store_debit_id']),
                                 (100, gap.source_store_transaction_id))
                if zero_shop:
                    self.assertIsNone(deposit_credit.operator_id)
                    self.assertEqual(deposit_credit.operator_account_id, staff.pk)
                self.assertTrue(verify_cash_deposit_balance(profile, provider, store_wallet))
                topup_path = f'/api/admin/escorts/{profile.pk}/deposit-topups/'
                topup_amount = deposit_used // 10
                topup = {'amount': topup_amount, 'reason': '隔离实收部分押金补差', 'reference': 'GIFT-POST-CASH-TEST',
                         'client_request_id': 'gift-cash-deposit-later'}
                Transaction.objects.filter(pk=refund.customer_transaction_id).update(amount=refund_credit - 1)
                refused = operator.post(topup_path, topup, format='multipart')
                self.assertEqual(refused.status_code, 409, refused.data)
                self.assertEqual(CashDepositTopup.objects.filter(profile=profile).count(), 1)
                Transaction.objects.filter(pk=refund.customer_transaction_id).update(amount=refund_credit)
                original_topup = ok(operator.post(topup_path, topup, format='multipart'))
                self.assertEqual(ok(operator.post(topup_path, topup, format='multipart')), original_topup)
                gap.refresh_from_db()
                profile.refresh_from_db()
                store_wallet.refresh_from_db()
                tail = deposit_used % 10
                self.assertEqual((gap.remaining_hundredths, profile.deposit_paid_hundredths), (tail, deposit_start - tail))
                self.assertTrue(verify_cash_deposit_balance(profile, provider, store_wallet))
                wait = ok(operator.get(f'/api/admin/escorts/{profile.pk}/deposit-refund/'))
                self.assertEqual(wait['wait_status'], 'BLOCKED' if tail else 'WAITING', wait)
                if not tail:
                    from console.deposit_clearance import refund_wait_state

                    after_wait = refund_wait_state(profile, provider, now=actual_at + timedelta(days=7))
                    self.assertEqual(after_wait['status'], 'READY', after_wait)
            self.assertTrue(pause_wallet_writes('legacy-referral-replay'))
            self.assertEqual(ok(operator.post(case_path, request, format='json'))['status'], 'REFUNDED')
            if rounding:
                with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False, WALLET_HUNDREDTHS_API_ENABLED=False):
                    self.assertEqual(ok(operator.post(case_path, request, format='json'))['status'], 'REFUNDED')
                    with transaction.atomic():
                        Order.objects.select_for_update().get(pk=order.pk)
                        verify_replay(refund)
                Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10)
                damaged = operator.post(case_path, request, format='json')
                self.assertEqual((damaged.status_code, damaged.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'))
                Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=100)
                self.assertEqual(ok(operator.post(case_path, request, format='json'))['status'], 'REFUNDED')
            PassReceiptUsageEvent.objects.filter(pk=event.pk).update(event_hash='0' * 64)
            damaged = operator.post(case_path, request, format='json')
            self.assertEqual((damaged.status_code, damaged.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'))
            PassReceiptUsageEvent.objects.filter(pk=event.pk).update(event_hash=event.event_hash)
            PlatformReferralFundingOperation.objects.filter(pk=operation.pk).update(completed_at=actual_at + timedelta(seconds=1))
            damaged = operator.post(case_path, request, format='json')
            self.assertEqual((damaged.status_code, damaged.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'))
            PlatformReferralFundingOperation.objects.filter(pk=operation.pk).update(completed_at=operation.completed_at)
            PlatformPassRepaymentOperation.objects.filter(pk=verification.pk).update(completed_at=actual_at + timedelta(seconds=1))
            damaged = operator.post(case_path, request, format='json')
            self.assertEqual((damaged.status_code, damaged.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'))
            PlatformPassRepaymentOperation.objects.filter(pk=verification.pk).update(completed_at=verification.completed_at)
            self.assertEqual(order.refund_records.count(), 1)
        with store_context(other_store):
            self.assertFalse(ReferralRefundFunding.objects.exists())

    def test_audited_direct_legacy_gift_refund_remainder_posts_in_hundredths(self):
        self._audited_direct_legacy_gift_refund(prior_compat=False)

    def test_legacy_compat_gift_refund_replay_audit_cannot_prove_admin_origin(self):
        self._audited_direct_legacy_gift_refund(prior_compat=True)

    def _audited_direct_legacy_gift_refund(self, *, prior_compat):
        from datetime import timedelta
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient
        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_settlement_time
        from console.models import AdminAuditLog
        from orders.direct_gift_refund import COMPAT_REASON_PREFIX, RECEIPT, recover_direct_refund
        from orders.models import Order, OrderRefund
        from orders.tests.factories import make_console_user
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            ORDER_REFUND_NOTICE_RECOVERY_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
            CELERY_TASK_ALWAYS_EAGER=False))

        def ok(response):
            self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
            return response.data['data']

        for store, host in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            gift = GiftLifecycleMySQLTest._store(self, store, host)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                employee = make_console_user(['order:view', 'order:refund'])
                staff = get_or_create_account_for_legacy_user(employee)
                employee.admin_membership.account = staff
                employee.admin_membership.save(update_fields=['account'])
                auth, _ = issue_account_tokens(staff)
            operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {auth}')
            order_id = ok(gift['client'].post('/api/orders/gifts/send/',
                GiftLifecycleMySQLTest.single(gift, 'gift-direct-cutover-pay'), format='json'))['id']
            preview_path = f'/api/admin/orders/{order_id}/refund-preview/'
            direct_path = f'/api/admin/orders/{order_id}/refund/'
            alternate_path = f'/api/orders/orders/{order_id}/refund/'
            old = ok(operator.get(preview_path, {'refund_amount': 501, 'coin_units_per_coin': 10}))
            original_request = {'refund_amount': 501, 'coin_units_per_coin': 10, 'plan_token': old['plan_token'],
                'reason': '按原记录先退部分礼物本金', 'client_request_id': 'gift-direct-prior'}
            if prior_compat:
                self.assertEqual(ok(operator.post(alternate_path, original_request, format='json'))['payment_status'],
                                 'PARTIALLY_REFUNDED')
                original_request = {**original_request, 'reason': COMPAT_REASON_PREFIX + original_request['reason']}
            self.assertEqual(ok(operator.post(direct_path, original_request, format='json'))['payment_status'],
                             'PARTIALLY_REFUNDED')
            with store_context(store):
                order = Order.objects.get(pk=order_id)
                self.assertFalse(order.aftersales.exists())
                prior = order.refund_records.get()
                self.assertEqual((prior.customer_transaction.amount, prior.customer_transaction.coin_units_per_coin), (501, 10))
                audit = AdminAuditLog.objects.get(resource='orders', object_id=str(order.pk), path=direct_path,
                                                    request_body__client_request_id=prior.client_request_id)
                deadline = IncomeHold.objects.get(income_transaction__order=order).release_at
                self.assertTrue(pause_wallet_writes('direct-gift-cutover'))
                self.assertTrue(convert_live_wallets(pause_request_id='direct-gift-cutover')['changed'])
                if prior_compat:
                    self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
                    ambiguous = operator.post(direct_path, original_request, format='json')
                    self.assertEqual((ambiguous.status_code, ambiguous.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'))
                    self.assertEqual(order.refund_records.count(), 1)
                    continue
                quote = ok(operator.get(preview_path, {'refund_amount': 15990, 'coin_units_per_coin': 100}))
                self.assertEqual((quote['eligible'], quote['refund_amount'], quote['refunded_amount']), (True, 15990, 5010))
                self.assertEqual(ok(operator.post(direct_path, original_request, format='json'))['payment_status'],
                                 'PARTIALLY_REFUNDED')
                for wrong_path, payload in ((alternate_path, original_request),
                                            (direct_path, {**original_request, 'plan_token': 'changed'})):
                    replay = operator.post(wrong_path, payload, format='json')
                    self.assertEqual((replay.status_code, replay.data['errorCode']), (409, 'REFUND_REQUEST_CONFLICT'))
                missed_first_read = iter((True,))

                def recover_after_commit(*args):
                    if next(missed_first_read, False):
                        return None
                    return recover_direct_refund(*args)

                with patch('orders.direct_gift_refund.recover_direct_refund', side_effect=recover_after_commit):
                    replay = operator.post(direct_path, {**original_request, 'plan_token': 'changed'}, format='json')
                self.assertEqual((replay.status_code, replay.data['errorCode']), (409, 'REFUND_REQUEST_CONFLICT'))
                self.assertEqual(AdminAuditLog.objects.filter(path=direct_path,
                                 request_body__client_request_id=prior.client_request_id).count(), 1)
                self.assertTrue(resume_wallet_writes('direct-gift-cutover', expected_coin_units=100))
                with mysql_settlement_time(deadline + timedelta(seconds=1)):
                    self.assertFalse(ok(operator.get(preview_path))['eligible'])
                AdminAuditLog.objects.filter(pk=audit.pk).update(path=f'/api/admin/orders/{order.pk}/cancel/')
                self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
                AdminAuditLog.objects.filter(pk=audit.pk).update(path=direct_path)
                AdminAuditLog.objects.filter(pk=audit.pk).update(request_body={**audit.request_body, 'plan_token': 'changed'})
                self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
                AdminAuditLog.objects.filter(pk=audit.pk).update(request_body=audit.request_body)
                self.assertEqual(order.refund_records.count(), 1)
                closing = {'refund_amount': 15990, 'coin_units_per_coin': 100, 'reason': '退清旧礼物余款',
                           'client_request_id': 'gift-direct-final', 'plan_token': quote['plan_token']}
                bypass = operator.post(alternate_path, closing, format='json')
                self.assertEqual(bypass.data.get('errorCode'), 'REFUND_CASE_REQUIRED')
                self.assertEqual(order.refund_records.count(), 1)
                self.assertEqual(ok(operator.post(direct_path, closing, format='json'))['payment_status'], 'REFUNDED')
                last = OrderRefund.objects.get(order=order, client_request_id='gift-direct-final')
                self.assertEqual((last.customer_transaction.amount, last.customer_transaction.coin_units_per_coin), (15990, 100))
                self.assertCountEqual(last.recovery_lines.values_list('source', 'amount'),
                                      [('HOLD', 12790), ('INCOME', -12790), ('COMMISSION', -3200)])
                self.assertEqual(order.refund_records.count(), 2)
                self.assertEqual(Wallet.objects.get(pk=gift['wallet'].pk).balance, 1000000)
                last_audit = AdminAuditLog.objects.get(resource='direct-gift-refund', object_id=str(last.pk))
                self.assertEqual(last_audit.request_body, last.benefit_effects[RECEIPT])
                self.assertCountEqual(last.notice_intents.values_list('wallet_transaction_id', flat=True),
                                      [last.customer_transaction_id, last.customer_transaction_id])
                summary = ok(gift['client'].get(f'/api/orders/orders/{order_id}/'))['refund_summary']
                self.assertEqual([(row['wallet_credit']['amount'], row['wallet_credit']['coin_units_per_coin'])
                                  for row in summary['records']], [(15990, 100), (501, 10)])
                self.assertTrue(pause_wallet_writes('direct-gift-replay'))
                self.assertEqual(ok(operator.post(direct_path, closing, format='json'))['payment_status'], 'REFUNDED')
                self.assertEqual(ok(operator.post(direct_path, original_request, format='json'))['payment_status'], 'REFUNDED')
                AdminAuditLog.objects.filter(pk=last_audit.pk).update(request_body={})
                damaged = operator.post(direct_path, closing, format='json')
                self.assertEqual((damaged.status_code, damaged.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'))
                self.assertEqual(order.refund_records.count(), 2)

    def _legacy_frozen_gift_cutover(self, *, prior_amount, provider_remainder, release_before_cutover=False):
        from datetime import timedelta
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_settlement_time
        from console.models import AdminMembership
        from engagement.models import ClubOperationConfig, ConsumptionConfirmation, PointLedger
        from orders.models import AfterSale, Order, OrderRefund
        from orders.precise_gift_refunds import build_plan
        from orders.tests.factories import make_console_user
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.models import StoreDomain
        from wallet.income import release_due_income
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            ORDER_REFUND_NOTICE_RECOVERY_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
            CELERY_TASK_ALWAYS_EAGER=False))

        def ok(response):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data['data']

        orders = []
        for store, host in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            gift = GiftLifecycleMySQLTest._store(self, store, host)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                ClubOperationConfig.objects.update_or_create(pk=1, defaults={
                    'vip_enabled': True, 'points_enabled': True, 'base_points_rate': 10,
                })
                staff_user = make_console_user(['order:view', 'order:refund'])
                staff = get_or_create_account_for_legacy_user(staff_user)
                staff_user.admin_membership.account = staff
                staff_user.admin_membership.save(update_fields=['account'])
                auth, _ = issue_account_tokens(staff)
            operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {auth}')
            send = GiftLifecycleMySQLTest.single(gift, 'gift-cutover-original-payment')
            created = ok(gift['client'].post('/api/orders/gifts/send/', send, format='json'))
            case = ok(gift['client'].post(f"/api/orders/orders/{created['id']}/aftersale/", {
                'reason': '核对冻结礼物原支付金额', 'client_request_id': 'gift-cutover-case',
            }, format='json'))
            orders.append((store, gift, operator, created['id'], case['id']))

        store, gift, operator, order_id, case_id = orders[0]
        preview_path = f'/api/admin/orders/{order_id}/refund-preview/'
        case_path = f'/api/admin/aftersales/{case_id}/refund/'
        prior_request = None
        prior_refund = None
        if prior_amount:
            first = ok(operator.get(preview_path, {'refund_amount': prior_amount, 'coin_units_per_coin': 10}))
            prior_request = {'resolution': '先退一部分原礼物本金', 'client_request_id': 'gift-before-cutover-refund',
                'refund_amount': prior_amount, 'coin_units_per_coin': 10, 'plan_token': first['plan_token']}
            # Leave the notice pending until both wallet receipts are posted.
            with patch('site_messages.order_refund_notice.deliver'):
                self.assertEqual(ok(operator.post(case_path, prior_request, format='json'))['status'], 'PARTIALLY_REFUNDED')
            if not release_before_cutover:
                reopened = ok(gift['client'].post(f'/api/orders/orders/{order_id}/aftersale/', {
                    'reason': '继续核对原礼物剩余本金', 'client_request_id': 'gift-cutover-next-case',
                }, format='json'))
                self.assertEqual(reopened['id'], case_id)
            with store_context(store):
                prior_refund = OrderRefund.objects.get(order_id=order_id, client_request_id=prior_request['client_request_id'])
                self.assertFalse(prior_refund.notice_intents.filter(completed_at__isnull=False).exists())
        remaining = 2100 - prior_amount
        old = ok(operator.get(preview_path))
        self.assertEqual(old['refund_amount'], remaining)
        with store_context(store):
            order = Order.objects.get(pk=order_id)
            original = list(order.transactions.order_by('pk').values_list('pk', 'amount', 'coin_units_per_coin'))
            hold = IncomeHold.objects.get(income_transaction__order=order)
            deadline = hold.release_at
            if release_before_cutover:
                clock_at = deadline + timedelta(seconds=1)
                with mysql_settlement_time(clock_at), patch('django.utils.timezone.now', return_value=clock_at + timedelta(microseconds=1)):
                    self.assertEqual(release_due_income(), 1)
                hold.refresh_from_db()
                self.assertGreater(hold.release_transaction.created_at, hold.released_at)
            self.assertTrue(pause_wallet_writes('legacy-gift-cutover'))
            self.assertTrue(convert_live_wallets(pause_request_id='legacy-gift-cutover')['changed'])
            if prior_request:
                status = 'PARTIALLY_REFUNDED' if release_before_cutover else 'OPEN'
                self.assertEqual(ok(operator.post(case_path, prior_request, format='json'))['status'], status)
                with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
                    self.assertEqual(ok(operator.post(case_path, prior_request, format='json'))['status'], status)
            self.assertTrue(resume_wallet_writes('legacy-gift-cutover', expected_coin_units=100))
        if release_before_cutover:
            self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
            self.assertEqual(ok(operator.post(case_path, prior_request, format='json'))['status'], 'PARTIALLY_REFUNDED')
            with store_context(store):
                self.assertEqual(order.refund_records.count(), 1)
            return

        intent = {'resolution': '按原本金和冻结办理', 'client_request_id': 'gift-cutover-refund'}
        with store_context(store), mysql_settlement_time(deadline + timedelta(seconds=1)):
            self.assertEqual(release_due_income(), 0)
            quote = ok(operator.get(preview_path, {'refund_amount': remaining * 10, 'coin_units_per_coin': 100}))
            self.assertEqual((quote['eligible'], quote['refund_amount'], quote['coin_units_per_coin'], quote['refunded_amount']),
                             (True, remaining * 10, 100, prior_amount * 10))
            stale = operator.post(case_path, {**intent, 'refund_amount': remaining, 'coin_units_per_coin': 10,
                                             'plan_token': old['plan_token']}, format='json')
            self.assertEqual(stale.data.get('errorCode'), 'REFUND_PLAN_CHANGED', stale.data)
            request = {**intent, 'refund_amount': remaining * 10, 'coin_units_per_coin': 100, 'plan_token': quote['plan_token']}
            case = AfterSale.objects.get(pk=case_id)
            AfterSale.objects.filter(pk=case_id).update(history=[*case.history,
                {**case.history[-1], 'status': 'RESOLVED', 'resolved_at': deadline.isoformat()}])
            self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
            AfterSale.objects.filter(pk=case_id).update(history=case.history)
            if prior_refund:
                from orders.case_wallet_refund import MARKER

                earlier_opening = prior_refund.created_at - timedelta(microseconds=1)
                self.assertGreater(earlier_opening, order.completed_at)
                AfterSale.objects.filter(pk=case_id).update(created_at=earlier_opening, history=[
                    *case.history[:-1], {**case.history[-1], 'created_at': earlier_opening.isoformat()},
                ])
                self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
                AfterSale.objects.filter(pk=case_id).update(created_at=case.created_at, history=case.history)
                OrderRefund.objects.filter(pk=prior_refund.pk).update(benefit_effects={
                    key: value for key, value in prior_refund.benefit_effects.items() if key != MARKER
                })
                self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
                OrderRefund.objects.filter(pk=prior_refund.pk).update(benefit_effects=prior_refund.benefit_effects)
            bypass = operator.post(f'/api/admin/orders/{order_id}/refund/', {
                key: value for key, value in {**request, 'reason': intent['resolution']}.items() if key != 'resolution'
            }, format='json')
            self.assertEqual(bypass.data.get('errorCode'), 'REFUND_CASE_REQUIRED', bypass.data)
            source = order.point_allocations.select_related('lot').get()
            substitute = PointFundingLot.objects.create(account=gift['boss'], kind='PREPAID',
                source_key='other-original-batch', remaining=0, coin_units_per_coin=100)
            order.point_allocations.update(lot=substitute)
            changed = operator.post(case_path, request, format='json')
            self.assertEqual(changed.data.get('errorCode'), 'REFUND_PLAN_CHANGED', changed.data)
            order.point_allocations.update(lot=source.lot)
            PointFundingLot.objects.filter(pk=source.lot_id).update(coin_units_per_coin=10)
            self.assertEqual(operator.get(preview_path).data.get('errorCode'), 'REFUND_LEDGER_INCOMPLETE')
            PointFundingLot.objects.filter(pk=source.lot_id).update(coin_units_per_coin=100)
            self.assertEqual(order.refund_records.count(), int(bool(prior_amount)))
            if prior_amount == 501:
                def revoke_after_wallet_locks(*args, **kwargs):
                    plan = build_plan(*args, **kwargs)
                    if kwargs.get('lock'):
                        AdminMembership.objects.filter(account_id=prior_refund.operator_account_id).update(is_active=False)
                    return plan

                before = list(order.transactions.values_list('pk', flat=True))
                with patch('orders.precise_gift_refunds.build_plan', side_effect=revoke_after_wallet_locks):
                    denied = operator.post(case_path, request, format='json')
                self.assertEqual(denied.status_code, 403, denied.data)
                self.assertEqual(list(order.transactions.values_list('pk', flat=True)), before)
                self.assertEqual(order.refund_records.count(), 1)
            self.assertEqual(ok(operator.post(case_path, request, format='json'))['status'], 'REFUNDED')
        with store_context(store):
            refund = OrderRefund.objects.get(order_id=order_id, client_request_id=intent['client_request_id'])
            self.assertEqual((refund.amount, refund.customer_transaction.amount, refund.customer_transaction.coin_units_per_coin),
                             (remaining, remaining * 10, 100))
            self.assertEqual(list(order.transactions.filter(pk__in=[row[0] for row in original]).order_by('pk')
                                  .values_list('pk', 'amount', 'coin_units_per_coin')), original)
            hold = IncomeHold.objects.get(income_transaction__order_id=order_id)
            self.assertEqual((hold.amount, hold.recovered_amount, hold.wallet.frozen_amount), (1680, 1680, 0))
            self.assertCountEqual(list(refund.recovery_lines.values_list('source', 'amount',
                              'original_transaction__coin_units_per_coin', 'reversal_transaction__coin_units_per_coin')),
                [('HOLD', provider_remainder, 10, 100), ('INCOME', -provider_remainder, 10, 100),
                 ('COMMISSION', provider_remainder - remaining * 10, 10, 100)])
            source = order.point_allocations.select_related('lot').get()
            self.assertEqual((source.amount, source.refunded_amount, source.lot.remaining, source.lot.coin_units_per_coin),
                             (2100, 2100, 1000000, 100))
            self.assertEqual(Wallet.objects.get(pk=gift['wallet'].pk).balance, 1000000)
            self.assertEqual(ConsumptionConfirmation.objects.get(order_id=order_id).reversed_by_refund_id, refund.pk)
            points = PointLedger.objects.get(order_id=order_id, event_key=f'order:{order_id}:points').amount
            self.assertGreater(points, 0)
            point_returns = list(PointLedger.objects.filter(order_id=order_id, kind='REFUND').values_list('amount', flat=True))
            self.assertEqual((sum(point_returns), len(point_returns)), (-points, 1 + bool(prior_amount)))
            from console.gift_roi import costs
            from site_messages.order_refund_notice import deliver

            order.refresh_from_db()
            self.assertEqual(costs(order_id, order.created_at - timedelta(seconds=1), deadline)['provider'], provider_remainder)
            self.assertEqual(costs(order_id, deadline, deadline + timedelta(days=1))['provider'], -provider_remainder)
            message_ids = set()
            for posted in (prior_refund, refund) if prior_refund else (refund,):
                notices = list(posted.notice_intents.order_by('account_id'))
                self.assertCountEqual([notice.account_id for notice in notices], [gift['boss'].pk, gift['provider'].pk])
                for notice in notices:
                    self.assertEqual(notice.wallet_transaction_id, posted.customer_transaction_id)
                    deliver(notice.pk)
                    notice.refresh_from_db()
                    self.assertIsNotNone(notice.message_id)
                    self.assertNotIn(notice.message_id, message_ids)
                    message_ids.add(notice.message_id)
                    original_message_id = notice.message_id
                    deliver(notice.pk)
                    notice.refresh_from_db()
                    self.assertEqual(notice.message_id, original_message_id)
            self.assertTrue(pause_wallet_writes('legacy-gift-replay'))
        self.assertEqual(ok(operator.post(case_path, request, format='json'))['status'], 'REFUNDED')
        if prior_request:
            self.assertEqual(ok(operator.post(case_path, prior_request, format='json'))['status'], 'REFUNDED')
        detail = ok(gift['client'].get(f'/api/orders/orders/{order_id}/'))
        self.assertEqual(detail['refund_summary']['records'][0]['wallet_credit']['amount'], remaining * 10)
        if prior_amount:
            prior_credit = detail['refund_summary']['records'][1]['wallet_credit']
            self.assertEqual((prior_credit['amount'], prior_credit['coin_units_per_coin']), (prior_amount, 10))
        staff_detail = ok(operator.get(f'/api/admin/orders/{order_id}/'))
        self.assertEqual(staff_detail['refund_summary']['records'][0]['wallet_credit']['amount'], remaining * 10)
        with store_context(store):
            provider_token, _ = issue_account_tokens(gift['provider'])
        provider = APIClient(HTTP_HOST=operator.defaults['HTTP_HOST'], HTTP_AUTHORIZATION=f'Bearer {provider_token}')
        provider_detail = ok(provider.get(f'/api/orders/orders/{order_id}/'))
        provider_refund = provider_detail['refund_summary']
        self.assertEqual((provider_refund['recovered_amount'], provider_refund['net_income'],
                          provider_refund['income_coin_units_per_coin']), (16800, 0, 100))
        with store_context(store):
            order.point_allocations.update(lot=substitute)
        changed = operator.post(case_path, request, format='json')
        self.assertEqual((changed.status_code, changed.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'))
        damaged = ok(gift['client'].get(f'/api/orders/orders/{order_id}/'))
        self.assertIsNone(damaged['refund_summary']['records'][0]['wallet_credit'])
        damaged_staff = ok(operator.get(f'/api/admin/orders/{order_id}/'))['refund_summary']
        self.assertIsNone(damaged_staff['recovered_amount'])
        self.assertEqual(damaged_staff['recovery_lines'], [])
        with store_context(store):
            order.point_allocations.update(lot=source.lot)
        right, _, right_staff, right_order_id, _ = orders[1]
        self.assertEqual(ok(right_staff.get(f'/api/admin/orders/{right_order_id}/refund-preview/'))['refund_amount'], 2100)
        with store_context(right):
            self.assertFalse(OrderRefund.objects.filter(order_id=right_order_id).exists())

    def test_precise_gift_case_refunds_recover_original_episode_during_book_pause(self):
        from concurrent.futures import ThreadPoolExecutor
        from datetime import timedelta
        from tempfile import TemporaryDirectory
        from threading import Barrier

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_settlement_time
        from orders.models import AfterSale, OrderRefund
        from orders.tests.factories import make_console_user
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.models import StoreDomain
        from wallet.income import release_due_income
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            ORDER_REFUND_NOTICE_RECOVERY_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
            CELERY_TASK_ALWAYS_EAGER=False))

        def ok(response):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data['data']

        for store, host in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            gift = GiftLifecycleMySQLTest._store(self, store, host)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                staff_user = make_console_user(['order:view', 'order:refund'])
                staff = get_or_create_account_for_legacy_user(staff_user)
                staff_user.admin_membership.account = staff
                staff_user.admin_membership.save(update_fields=['account'])
                auth, _ = issue_account_tokens(staff)
                switch = 'gift-multiple-case-cutover'
                self.assertTrue(pause_wallet_writes(switch))
                self.assertTrue(convert_live_wallets(pause_request_id=switch)['changed'])
                self.assertTrue(resume_wallet_writes(switch, expected_coin_units=100))
            operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {auth}')
            send = GiftLifecycleMySQLTest.single(gift, 'gift-multiple-case-payment')
            order = ok(gift['client'].post('/api/orders/gifts/send/', {
                **send, 'expected_amount': send['expected_amount'] * 10, 'coin_units_per_coin': 100,
            }, format='json'))
            buyer_case_path = f"/api/orders/orders/{order['id']}/aftersale/"
            quote_path = f"/api/admin/orders/{order['id']}/refund-preview/"

            def open_case(episode):
                return ok(gift['client'].post(buyer_case_path, {
                    'reason': '核对赠礼实付金额', 'client_request_id': f'gift-case-episode-{episode}',
                }, format='json'))['id']

            def confirmation(amount, episode):
                quote = ok(operator.get(quote_path, {'refund_amount': amount, 'coin_units_per_coin': 100}))
                self.assertTrue(quote['eligible'], quote)
                self.assertEqual(quote['gift_wallet_refund'], {'full_refund_only': False, 'aftersale_id': None})
                self.assertNotIn('rounding_to_store_amount', quote)
                return {'refund_amount': amount, 'coin_units_per_coin': 100, 'plan_token': quote['plan_token'],
                        'resolution': '按原本金及收益办理', 'client_request_id': f'precise-gift-case-refund-{episode}'}

            case_id = open_case(1)
            case_path = f'/api/admin/aftersales/{case_id}/refund/'
            first = confirmation(500, 1)
            ready = Barrier(2, timeout=10)

            def submit():
                try:
                    ready.wait()
                    return APIClient(**operator.defaults).post(case_path, first, format='json')
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=2) as workers:
                attempts = [workers.submit(submit), workers.submit(submit)]
                results = [ok(attempt.result(timeout=25)) for attempt in attempts]
            self.assertEqual(results[0], results[1])
            self.assertEqual(results[0]['status'], 'PARTIALLY_REFUNDED')
            self.assertEqual(open_case(2), case_id)
            second = confirmation(700, 2)
            with store_context(store):
                pause = 'gift-case-original-receipt'
                self.assertTrue(pause_wallet_writes(pause))
            replay = operator.post(case_path, first, format='json')
            self.assertEqual(ok(replay)['status'], 'OPEN')
            wrong = operator.post(case_path, {**first, 'refund_amount': 600}, format='json')
            self.assertEqual((wrong.status_code, wrong.data['errorCode']), (409, 'REFUND_REQUEST_CONFLICT'))
            blocked = operator.post(case_path, second, format='json')
            self.assertEqual((blocked.status_code, blocked.data['errorCode']), (503, 'WALLET_BOOK_WRITE_PAUSED'))
            with store_context(store):
                self.assertEqual(AfterSale.objects.get(pk=case_id).status, 'OPEN')
                self.assertEqual(OrderRefund.objects.filter(order_id=order['id']).count(), 1)
                self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
            self.assertEqual(ok(operator.post(case_path, second, format='json'))['status'], 'PARTIALLY_REFUNDED')
            self.assertEqual(ok(operator.post(case_path, first, format='json'))['status'], 'PARTIALLY_REFUNDED')
            with store_context(store):
                rows = OrderRefund.objects.filter(order_id=order['id']).order_by('pk')
                self.assertEqual(list(rows.values_list('amount', 'customer_transaction__amount',
                                                       'customer_transaction__coin_units_per_coin')),
                                 [(50, 500, 100), (70, 700, 100)])
                hold = IncomeHold.objects.get(income_transaction__order_id=order['id'])
                self.assertEqual(hold.recovered_amount, 960)
                with mysql_settlement_time(hold.release_at + timedelta(seconds=1)):
                    self.assertEqual(release_due_income(), 1)
                    self.assertEqual(release_due_income(), 0)
                hold.refresh_from_db()
                self.assertEqual((hold.release_transaction.amount, hold.release_transaction.created_at,
                                  hold.release_transaction.coin_units_per_coin), (15840, hold.released_at, 100))
            self.assertEqual(ok(operator.post(case_path, first, format='json'))['status'], 'PARTIALLY_REFUNDED')

    def test_due_income_task_defers_one_store_and_releases_original_gift_after_conversion(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_settlement_time
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.models import StoreDomain
        from wallet.income import valid_release_transaction
        from wallet.models import SettlementClockEvidence, SystemConfig, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
        from wallet.settlement_clocks import CONFIG_KEY
        from wallet.tasks import release_due_provider_income

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=False,
            REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
            CELERY_TASK_ALWAYS_EAGER=False))
        rows, providers = {}, {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            gift = GiftLifecycleMySQLTest._store(self, store, host)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
                    'value': '{"aftersale_hours": 1, "income_freeze_hours": 1, "version": 1}',
                })
            sent = gift['client'].post('/api/orders/gifts/send/', GiftLifecycleMySQLTest.single(gift, 'book-frozen-gift'), format='json')
            self.assertEqual(sent.data.get('code'), 0, sent.data)
            with store_context(store):
                hold = IncomeHold.objects.get(income_transaction__order_id=sent.data['data']['id'])
                self.assertEqual((hold.amount, hold.income_transaction.coin_units_per_coin), (1680, 10))
                rows[store.slug] = (hold.pk, hold.wallet_id, hold.release_at)
                token, _ = issue_account_tokens(gift['provider'])
            providers[store.slug] = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')

        def gift_status(store):
            response = providers[store.slug].get('/api/wallet/provider-benefits/')
            self.assertEqual(response.data['code'], 0, response.data)
            self.assertEqual(response.data['data']['pagination']['gift']['total'], 1)
            record, = response.data['data']['gift_records']
            return record['settlement_status'], record['frozen_income'], record['coin_units_per_coin']

        def scan(store):
            deadline = rows[store.slug][2]
            with store_context(store), mysql_settlement_time(deadline + timedelta(seconds=1)):
                release_due_provider_income.push_request(headers={'store_slug': store.slug}, called_directly=False)
                try:
                    return release_due_provider_income()
                finally:
                    release_due_provider_income.pop_request()

        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-gift-release'))
        self.assertEqual(gift_status(left), ('FROZEN', 1680, 10))
        self.assertEqual(scan(left), 0)
        self.assertEqual(scan(right), 1)
        self.assertEqual(scan(right), 0)
        left_hold, left_wallet, _ = rows[left.slug]
        with store_context(left):
            self.assertFalse(SettlementClockEvidence.objects.filter(subject_type='HOLD', subject_id=left_hold,
                                                                    operation='RELEASE').exists())
            self.assertEqual(Wallet.objects.values_list('balance', 'frozen_amount', 'coin_units_per_coin')
                             .get(pk=left_wallet), (0, 1680, 10))
            self.assertTrue(convert_live_wallets(pause_request_id='book-gift-release')['changed'])
        self.assertEqual(scan(left), 0)
        with store_context(left):
            self.assertEqual(Wallet.objects.values_list('balance', 'frozen_amount', 'coin_units_per_coin')
                             .get(pk=left_wallet), (0, 16800, 100))
            self.assertTrue(resume_wallet_writes('book-gift-release', expected_coin_units=100))
        self.assertEqual(scan(left), 1)
        self.assertEqual(scan(left), 0)
        self.assertEqual(gift_status(left), ('SETTLED', 0, 10))
        self.assertEqual(gift_status(right), ('SETTLED', 0, 10))

        for store, amount, units in ((left, 16800, 100), (right, 1680, 10)):
            hold_id, wallet_id, deadline = rows[store.slug]
            with store_context(store):
                hold = IncomeHold.objects.get(pk=hold_id)
                self.assertEqual((hold.amount, hold.release_at, hold.freeze_transaction.amount,
                                  hold.freeze_transaction.coin_units_per_coin), (1680, deadline, -1680, 10))
                self.assertTrue(valid_release_transaction(hold))
                self.assertEqual(list(Transaction.objects.filter(wallet_id=wallet_id, tx_type='EARNINGS_RELEASE')
                                      .values_list('amount', 'coin_units_per_coin')), [(amount, units)])
                self.assertEqual(Wallet.objects.values_list('balance', 'frozen_amount', 'coin_units_per_coin')
                                 .get(pk=wallet_id), (amount, 0, units))
                self.assertEqual(SettlementClockEvidence.objects.filter(subject_type='HOLD', subject_id=hold.pk,
                    operation='RELEASE', observed_at__gte=deadline).count(), 1)

    def test_legacy_cash_deposit_holds_release_after_wallet_cutover(self):
        self.exercise_legacy_deposit_holds_after_wallet_cutover('CASH')

    def test_legacy_earnings_deposit_holds_release_after_wallet_cutover(self):
        self.exercise_legacy_deposit_holds_after_wallet_cutover('EARNINGS')

    def test_legacy_earnings_hold_repays_paired_refund_deficit_after_cutover(self):
        self.exercise_legacy_deposit_holds_after_wallet_cutover('EARNINGS', paired=True)

    def test_legacy_earnings_hold_repayment_without_ordinary_deduction_keeps_release_clock(self):
        self.exercise_legacy_deposit_holds_after_wallet_cutover('EARNINGS', repayment_only=True)

    def test_legacy_earnings_holds_repay_one_gap_in_original_maturity_order_after_cutover(self):
        self.exercise_legacy_deposit_holds_after_wallet_cutover('EARNINGS', ordered=True)

    def exercise_legacy_deposit_holds_after_wallet_cutover(self, mode, *, paired=False, repayment_only=False, ordered=False):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_settlement_time
        from orders.financial_lock import lock_order_money
        from orders.models import Order, OrderProvider
        from orders.services import _credit_wallet
        from orders.tests.factories import make_completed_order, make_provider
        from stores.db import transaction
        from stores.models import StoreDomain
        from wallet.income import hold_provider_income, valid_release_transaction
        from wallet.club_rules import DEPOSIT_TARGET_KEY
        from wallet.models import (PreciseEarningsDeposit, RefundDepositIncomeApplication, SettlementClockEvidence,
                                   SystemConfig, WalletBookWriteGate, get_platform_wallet)
        from wallet.precise_earnings_deposit import verify_earnings_deposit, verify_earnings_deposit_balance
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
        from wallet.tasks import release_due_provider_income
        from wallet.test_refund_deposit_deficit import RefundDepositDeficitTest
        from wallet.test_refund_income_priority import RefundIncomePriorityTest

        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club', 'admin.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, REFUND_DEPOSIT_DEFICIT_ENABLED=True,
            REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=False, REQUIRE_RECHARGE_PROOF=False,
            REQUIRE_ORDER_EVIDENCE_IMAGES=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
            CELERY_TASK_ALWAYS_EAGER=False))

        def scan(store, at):
            with store_context(store), mysql_settlement_time(at):
                release_due_provider_income.push_request(headers={'store_slug': store.slug}, called_directly=False)
                try:
                    return release_due_provider_income()
                finally:
                    release_due_provider_income.pop_request()

        def income_order(amount, percent, *, hours=0):
            order = make_completed_order(self.boss, self.provider, amount=amount, provider_income=amount,
                shop_income=0, commission_rate=0, customer_account=self.accounts[0], provider_account=self.account,
                payment_status='PAID', settlement_mode='COMPLETION', completed_at=timezone.now(),
                settled_at=timezone.now(), service_aftersale_hours=1, income_hold_hours=hours,
                service_deposit_percent=percent)
            OrderProvider.objects.create(order=order, provider=self.provider, provider_account=self.account,
                provider_business_cycle=self.account.business_cycle, settlement_base=amount, provider_income=amount)
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order.pk)
                lock_order_money()
                income = _credit_wallet(order=order, amount=amount, tx_type=Transaction.TxType.INCOME,
                    remark=f'订单收入：{order.order_no}', event='order.settle.provider', trace_id='test-cutover-hold',
                    user_id=self.provider.pk, account_id=self.account.pk)
                return hold_provider_income(income, profile=self.profile, hold_hours=hours,
                    deposit_percent=percent, apply_without_hold=True)

        rows = []
        for store, host, repaid in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), (False, True), strict=True):
            with store_context(store):
                StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
                WalletBookWriteGate.objects.get_or_create(pk=1)
                RefundIncomePriorityTest.setUp(self)
                provider_client = self.clients[1]
                if mode == 'EARNINGS':
                    self.provider = make_provider(deposit_mode='EARNINGS', deposit_paid=0)
                    self.account = get_or_create_account_for_legacy_user(self.provider)
                    self.profile = self.provider.escort_profile
                    self.profile.account = self.account
                    self.profile.save(update_fields=['account'])
                    self.order = make_completed_order(self.boss, self.provider, amount=2000,
                        provider_account=self.account, payment_status='PAID')
                    income_order(1800, 100)
                    provider_client = APIClient(HTTP_HOST=host,
                        HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.account)[0])
                if paired and not repaid:
                    original = Transaction.objects.get(wallet__account=self.account, tx_type='DEPOSIT')
                    self.order, self.wallet = original.order, original.wallet
                    deficit = RefundDepositDeficitTest.deficit(self, 205, original_provider=original)
                    self.assertEqual(deficit.source_kind, 'PAIRED')
                else:
                    deficit = RefundIncomePriorityTest.gap(self, 205)
                earlier = income_order(103, 60, hours=1) if ordered and not repaid else None
                # An order of the former completion-mode shape must already
                # have posted the original income by the time it is converted.
                hold = income_order(1703, 60, hours=2)
                self.assertEqual((hold.amount, hold.deferred_deposit_percent,
                                  hold.income_transaction.coin_units_per_coin), (1703, 60, 10))
                if repaid and mode == 'CASH':
                    admin = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.operator_account)[0])
                    response = admin.post(f'/api/admin/escorts/{self.profile.pk}/deposit-topups/', {
                        'amount': 205, 'reason': '隔离核对现金押金补缴', 'reference': 'HOLD-CASH-REPAY',
                        'client_request_id': 'hold-cash-repay'}, format='multipart')
                    self.assertEqual(response.data['code'], 0, response.data)
                if repaid and mode == 'EARNINGS':
                    self.profile.refresh_from_db()
                    income_order(205, 0)
                if repayment_only or (paired and repaid):
                    import json

                    SystemConfig.objects.update_or_create(key=DEPOSIT_TARGET_KEY, defaults={'value': json.dumps({
                        'cash_target': 10000, 'earnings_target': 1800 if repayment_only else 2500, 'version': 1,
                    })})
                deficit.refresh_from_db()
                self.assertEqual(deficit.remaining, 0 if repaid else 205)
                rows.append((store, hold, earlier, deficit, self.profile, provider_client, repaid))

        for store, hold, earlier, deficit, profile, provider_client, repaid in rows:
            deadline = hold.release_at
            at = deadline + timedelta(seconds=1)
            with self.subTest(store=store.slug, already_repaid=repaid), store_context(store):
                self.assertTrue(pause_wallet_writes('legacy-deposit-hold-cutover'))
                self.assertEqual(scan(store, at), 0)
                self.assertTrue(convert_live_wallets(pause_request_id='legacy-deposit-hold-cutover')['changed'])
                wallet = Wallet.objects.get(pk=hold.wallet_id)
                self.assertEqual((wallet.balance, wallet.frozen_amount, wallet.coin_units_per_coin),
                                 (0, 18060 if earlier else 17030, 100))
                self.assertTrue(resume_wallet_writes('legacy-deposit-hold-cutover', expected_coin_units=100))
                if not earlier:
                    freeze = Transaction.objects.filter(pk=hold.freeze_transaction_id)
                    freeze.update(coin_units_per_coin=100)
                    try:
                        with self.assertLogs('wallet.income', level='WARNING') as warning:
                            self.assertEqual(scan(store, at), 0)
                        self.assertNotIn('生命周期锁不可用', str(warning.output))
                    finally:
                        freeze.update(coin_units_per_coin=10)
                if repaid and mode == 'CASH':
                    cash_credit = Transaction.objects.filter(pk=deficit.cash_repayments.get().topup.platform_transaction_id)
                    cash_credit.update(status=Transaction.Status.FAILED)
                    try:
                        with self.assertLogs('wallet.income', level='WARNING') as warning:
                            self.assertEqual(scan(store, at), 0)
                        self.assertIn('旧现金押金冻结收益待核对', str(warning.output))
                    finally:
                        cash_credit.update(status=Transaction.Status.SUCCESS)
                if paired and not repaid:
                    gap = type(deficit).objects.filter(pk=deficit.pk)
                    gap.update(remaining=0, closed_at=timezone.now())
                    try:
                        with self.assertLogs('wallet.income', level='WARNING') as warning:
                            self.assertEqual(scan(store, at), 0)
                        self.assertIn('缺口余额与还款流水不一致', str(warning.output))
                    finally:
                        gap.update(remaining=205, closed_at=None)
                self.assertEqual(scan(store, (earlier or hold).release_at - timedelta(microseconds=1)), 0)
                if earlier:
                    self.assertLess(earlier.release_at, hold.release_at)
                    self.assertEqual(scan(store, at), 1)
                    earlier.refresh_from_db()
                    hold.refresh_from_db()
                    wallet.refresh_from_db()
                    deficit.refresh_from_db()
                    self.assertIsNone(hold.release_transaction_id)
                    self.assertIsNone(earlier.deferred_deposit_debit_id)
                    self.assertEqual((earlier.release_transaction.amount, wallet.balance, wallet.frozen_amount,
                        deficit.remaining_hundredths), (1030, 0, 17030, 1020))
                    self.assertEqual(deficit.repayments.get().application.source_transaction_id, earlier.release_transaction_id)
                self.assertEqual(scan(store, at), 1)
                self.assertEqual(scan(store, at), 0)
                hold.refresh_from_db()
                wallet.refresh_from_db()
                deficit.refresh_from_db()
                profile.refresh_from_db()
                expected_repayment = 0 if repaid else (1020 if earlier else 2050)
                expected_ordinary = (17030 - expected_repayment) * 60 // 100 if mode == 'EARNINGS' else 0
                if repayment_only:
                    expected_ordinary = 0
                elif paired and repaid:
                    expected_ordinary = 7000
                deposit_paid = 18000 + expected_ordinary if mode == 'EARNINGS' else 100000
                self.assertTrue(valid_release_transaction(hold))
                self.assertEqual((hold.release_transaction.amount, hold.release_transaction.coin_units_per_coin,
                    wallet.balance, wallet.frozen_amount, deficit.remaining, profile.deposit_paid_hundredths),
                    (17030, 100, 17030 - expected_repayment - expected_ordinary, 0, 0, deposit_paid))
                self.assertEqual(hold.release_transaction.created_at, hold.released_at)
                if not expected_ordinary:
                    self.assertIsNone(hold.deferred_deposit_debit_id)
                    self.assertIsNone(hold.deferred_deposit_credit_id)
                    self.assertFalse(PreciseEarningsDeposit.objects.filter(income_transaction=hold.income_transaction).exists())
                else:
                    posting = PreciseEarningsDeposit.objects.get(income_transaction=hold.income_transaction)
                    self.assertEqual((posting.income_percent, posting.paid_before, posting.paid_after,
                        posting.provider_transaction_id, posting.store_transaction_id),
                        (60, 18000, deposit_paid, hold.deferred_deposit_debit_id, hold.deferred_deposit_credit_id))
                    with mysql_settlement_time(at), transaction.atomic():
                        self.assertEqual(verify_earnings_deposit(posting), expected_ordinary)
                    with mysql_settlement_time(at), transaction.atomic():
                        Transaction.objects.filter(pk=posting.store_transaction_id).update(coin_units_per_coin=10)
                        with self.assertRaises(ValueError):
                            verify_earnings_deposit_balance(profile, wallet, get_platform_wallet())
                        transaction.set_rollback(True)
                if mode == 'EARNINGS':
                    with mysql_settlement_time(at), transaction.atomic():
                        self.assertEqual(verify_earnings_deposit_balance(profile, wallet, get_platform_wallet()), deposit_paid)
                if mode == 'EARNINGS' and (expected_ordinary or expected_repayment):
                    with mysql_settlement_time(at), transaction.atomic():
                        SettlementClockEvidence.objects.filter(subject_type='HOLD', subject_id=hold.pk,
                            operation='RELEASE').update(clock_evidence={})
                        with self.assertRaisesRegex(ValueError, '解冻时钟待核对'):
                            verify_earnings_deposit_balance(profile, wallet, get_platform_wallet())
                        transaction.set_rollback(True)
                if repayment_only and expected_repayment:
                    with mysql_settlement_time(at), transaction.atomic():
                        IncomeHold.objects.filter(pk=hold.pk).update(release_transaction=None)
                        with self.assertRaises(ValueError):
                            verify_earnings_deposit_balance(profile, wallet, get_platform_wallet())
                        transaction.set_rollback(True)
                    with mysql_settlement_time(at), transaction.atomic():
                        Transaction.objects.filter(pk=hold.release_transaction_id).update(tx_type=Transaction.TxType.INCOME)
                        with self.assertRaises(ValueError):
                            verify_earnings_deposit_balance(profile, wallet, get_platform_wallet())
                        transaction.set_rollback(True)
                application = RefundDepositIncomeApplication.objects.get(source_transaction=hold.release_transaction)
                self.assertEqual((application.applied_amount, application.repayments.count()),
                                 (expected_repayment, int(not repaid)))
                if not repaid:
                    repayment = application.repayments.get()
                    self.assertEqual((repayment.deficit_id, repayment.provider_transaction.amount,
                        repayment.provider_transaction.coin_units_per_coin, repayment.store_transaction.amount,
                        repayment.store_transaction.coin_units_per_coin, repayment.store_transaction.deposit_pair_id),
                        (deficit.pk, -expected_repayment, 100, expected_repayment, 100, repayment.provider_transaction_id))
                if earlier:
                    self.assertEqual(list(deficit.repayments.order_by('pk').values_list(
                        'application__source_transaction_id', 'amount')),
                        [(earlier.release_transaction_id, 1030), (hold.release_transaction_id, 1020)])
                self.assertTrue(SettlementClockEvidence.objects.filter(subject_type='HOLD', subject_id=hold.pk,
                    operation='RELEASE', deadline_at=deadline).exists())
                overview = provider_client.get('/api/wallet/info/').data['data']
                self.assertEqual((overview['balance'], overview['frozen_amount'], overview['coin_units_per_coin']),
                                 (wallet.balance, 0, 100))

    def test_mature_order_tasks_defer_until_store_book_resumes(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from common.mysql_test_support import mysql_settlement_time
        from engagement.models import ConsumptionConfirmation
        from engagement.tasks import confirm_due_consumption, process_funded_order
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.models import Order
        from orders.tests.test_release_flow import screenshot
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            ORDINARY_SERVICE_FUNDING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False, REQUIRE_ORDER_EVIDENCE_IMAGES=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        orders = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_precise_single_addon_settles_actual_principal_and_original_commission')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                self.assertTrue(pause_wallet_writes('maturity-book-conversion'))
                self.assertTrue(convert_live_wallets(pause_request_id='maturity-book-conversion')['changed'])
                self.assertTrue(resume_wallet_writes('maturity-book-conversion', expected_coin_units=100))
                fixture.setUp()
                order, addon, _, recipient, shop, _, _ = fixture._buy_precise_addon(settlement_hours=1)
                fixture.login(fixture.provider)
                fixture.ok(fixture.client.post(f'/api/orders/orders/{order.pk}/complete/', {
                    'completion_image': screenshot(),
                }, format='multipart'))
                fixture._approve_precise_report(order, fixture.provider)
                order.refresh_from_db()
                self.assertIsNone(order.settled_at)
                deadline = max(order.consumption_ready_at, order.completed_at + timedelta(hours=1))
                orders[store.slug] = (order.pk, addon.pk, recipient.pk, shop.pk, deadline)

        def run(task, store, *args):
            deadline = orders[store.slug][-1]
            with store_context(store), mysql_settlement_time(deadline + timedelta(seconds=1)):
                task.push_request(headers={'store_slug': store.slug}, called_directly=False)
                try:
                    return task(*args)
                finally:
                    task.pop_request()

        left_order, _, left_recipient, left_shop, _ = orders[left.slug]
        with store_context(left):
            self.assertTrue(pause_wallet_writes('maturity-book-stop'))
        self.assertFalse(run(process_funded_order, left, left_order))
        self.assertEqual(run(confirm_due_consumption, left), 0)
        self.assertEqual(run(confirm_due_consumption, right), 1)
        with store_context(left):
            order = Order.objects.get(pk=left_order)
            self.assertIsNone(order.settled_at)
            self.assertIsNone(order.funding_benefits_resolved_at)
            self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
            self.assertFalse(order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME')).exists())
            self.assertFalse(Wallet.objects.filter(pk__in=(left_recipient, left_shop)).exclude(balance=0).exists())
            self.assertTrue(resume_wallet_writes('maturity-book-stop', expected_coin_units=100))
        self.assertEqual(run(confirm_due_consumption, left), 1)
        self.assertFalse(run(process_funded_order, left, left_order))
        self.assertEqual(run(confirm_due_consumption, left), 0)
        self.assertEqual(run(confirm_due_consumption, right), 0)

        for store in (left, right):
            order_id, addon_id, recipient_id, shop_id, _ = orders[store.slug]
            with store_context(store):
                order = Order.objects.get(pk=order_id)
                self.assertIsNotNone(order.consumption_confirmed_at)
                self.assertEqual(ConsumptionConfirmation.objects.filter(order_id=order_id).count(), 1)
                self.assertEqual(order.precise_settlement.addon_settlements.get().payment_id, addon_id)
                self.assertEqual(list(order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME'))
                    .order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                    [('INCOME', 1395, 100), ('SHOP_INCOME', 105, 100), ('INCOME', 930, 100), ('SHOP_INCOME', 70, 100)])
                self.assertEqual((Wallet.objects.get(pk=recipient_id).balance, Wallet.objects.get(pk=shop_id).balance), (2325, 175))

    def test_native_service_transfer_reconciles_in_both_converted_store_books(self):
        self.exercise_native_service_transfer_in_converted_stores()

    def test_native_selected_service_transfer_reconciles_in_both_converted_store_books(self):
        self.exercise_native_service_transfer_in_converted_stores(selected=True)

    def test_native_fixed_service_transfer_reconciles_same_and_new_store_rule(self):
        self.exercise_native_service_transfer_in_converted_stores(fixed_cases=('same', 'new_source'))

    def test_native_selected_fixed_service_transfer_reconciles_different_entry_rules(self):
        self.exercise_native_service_transfer_in_converted_stores(selected=True, fixed_cases=('changed', 'fixed_to_percent'))

    def test_native_fixed_service_transfer_checks_promotion_window_and_fee_cap(self):
        self.exercise_native_service_transfer_in_converted_stores(fixed_cases=('promotion', 'capped'))

    def test_native_service_transfer_penalty_reconciles_in_both_converted_store_books(self):
        self.exercise_native_service_transfer_in_converted_stores(with_penalty=True)

    def test_native_selected_fixed_transfer_penalty_uses_the_original_funding(self):
        self.exercise_native_service_transfer_in_converted_stores(
            selected=True, fixed_cases=('changed', 'fixed_to_percent'), with_penalty=True)

    def exercise_native_service_transfer_in_converted_stores(self, *, selected=False, fixed_cases=(None, None),
                                                            with_penalty=False):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from orders.tests.test_segment_settlement_credit import SegmentSettlementCreditTest
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate

        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
            SEGMENT_REPORT_ENABLED=True, SEGMENT_SETTLEMENT_ENABLED=True, SEGMENT_STANDARD_TRANSFER_ENABLED=True,
            PRESTART_SCOPE_SNAPSHOT_ENABLED=True, PRESTART_HANDOFF_ENABLED=True,
            ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True,
            ORDINARY_SERVICE_FUNDING_ENABLED=selected, BOSS_FUNDING_SELECTION_ENABLED=selected,
            PLATFORM_IDENTITY_ENABLED=selected, PLATFORM_PASS_REPAYMENT_ENABLED=selected,
            ORDINARY_TRANSFER_REFUND_MYSQL_ENABLED=selected, NEGOTIATION_PROPOSAL_ENABLED=selected,
            NEGOTIATION_REFUND_EXECUTION_ENABLED=selected, REFUND_DEPOSIT_DEFICIT_ENABLED=any(fixed_cases),
            LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
            CELERY_TASK_ALWAYS_EAGER=False))
        for store, host, fixed_case in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), fixed_cases, strict=True):
            with self.subTest(store=store.slug):
                StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
                fixture = SegmentSettlementCreditTest(
                    methodName='test_native_principal_transfer_credits_each_frozen_rate_in_hundredths')
                fixture.client = APIClient(HTTP_HOST=host)
                self.addCleanup(fixture.doCleanups)
                with store_context(store):
                    WalletBookWriteGate.objects.get_or_create(pk=1)
                    fixture.setUp()
                    fixture.exercise_native_principal_transfer(
                        converted_store=True, selected=selected, defer_benefits=selected and host == 'xa.esports.club',
                        fixed_case=fixed_case, with_penalty=with_penalty)

    def test_transferred_service_finishes_after_the_wallet_cutover(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from common.mysql_test_support import mysql_settlement_time
        from console.segmented_roi import costs
        from engagement.models import ConsumptionConfirmation
        from engagement.tasks import confirm_due_consumption
        from orders.models import Order, OrderSegmentSettlementManifest
        from orders.segment_settlement import settle_due_segment_people, verify_finalized
        from orders.tests.test_segment_settlement_credit import SegmentSettlementCreditTest
        from stores.db import transaction
        from stores.models import StoreDomain
        from wallet.models import PreciseEarningsDeposit, WalletBookWriteGate, get_platform_wallet
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
            SEGMENT_REPORT_ENABLED=True, SEGMENT_SETTLEMENT_ENABLED=True, SEGMENT_STANDARD_TRANSFER_ENABLED=True,
            PRESTART_SCOPE_SNAPSHOT_ENABLED=True, PRESTART_HANDOFF_ENABLED=True,
            ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True,
            ORDINARY_SERVICE_FUNDING_ENABLED=True, DEFAULT_PRINCIPAL_SERVICE_FUNDING_ENABLED=True,
            DEFAULT_PRINCIPAL_SEGMENTS_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
            PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
            CELERY_TASK_ALWAYS_EAGER=False))
        for store, host, partly_paid in ((left, 'sl.esports.club', True), (right, 'xa.esports.club', False)):
            with self.subTest(store=store.slug):
                StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
                fixture = SegmentSettlementCreditTest(methodName='test_income_deposit_uses_payment_snapshot_and_links_both_ledger_sides')
                fixture.client = APIClient(HTTP_HOST=host)
                self.addCleanup(fixture.doCleanups)
                with store_context(store):
                    WalletBookWriteGate.objects.get_or_create(pk=1)
                    fixture.setUp()
                    profile = fixture.provider.escort_profile
                    profile.deposit_paid = 0
                    profile.save(update_fields=['deposit_paid'])
                    with override_settings(DEFAULT_PRINCIPAL_SERVICE_FUNDING_ENABLED=partly_paid):
                        order, replacement, old, new = fixture.finished_order()
                    original_payment = order.transactions.values_list('id', 'amount', 'coin_units_per_coin').get(tx_type='PAY')
                    self.assertEqual(original_payment[1:], (-10000, 10))
                    if partly_paid:
                        self.assertEqual(list(order.funding_allocations.values_list('kind', 'amount')), [('PREPAID', 10000)])
                    else:
                        self.assertEqual(order.default_points_snapshot.coin_units_per_coin, 10)
                        self.assertFalse(order.funding_allocations.exists())
                    fixture.submit_and_approve(order, old, fixture.provider)
                    if partly_paid:
                        fixture.mature(order)
                        with mysql_settlement_time(fixture.settlement_time), transaction.atomic():
                            locked = Order.objects.select_for_update().get(pk=order.pk)
                            self.assertEqual(settle_due_segment_people(locked), [fixture.provider.pk])
                        original_manifest = OrderSegmentSettlementManifest.objects.get(order=order)
                        self.assertEqual(original_manifest.people.get().income_transaction.amount, 3200)
                        self.assertIsNone(original_manifest.finalized_at)
                    fixture.submit_and_approve(order, new, replacement)
                    fixture.mature(order)
                    self.assertTrue(pause_wallet_writes('segment-wallet-cutover'))
                    self.assertTrue(convert_live_wallets(pause_request_id='segment-wallet-cutover')['changed'])
                    self.assertTrue(resume_wallet_writes('segment-wallet-cutover', expected_coin_units=100))
                    with mysql_settlement_time(fixture.settlement_time):
                        if partly_paid:
                            with transaction.atomic():
                                paid = original_manifest.people.get()
                                Transaction.objects.filter(pk=paid.income_transaction_id).update(coin_units_per_coin=100)
                                with self.assertLogs('engagement.tasks', level='ERROR'):
                                    self.assertEqual(confirm_due_consumption(), 0)
                                self.assertEqual(original_manifest.people.count(), 1)
                                self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
                                transaction.set_rollback(True)
                            with transaction.atomic():
                                platform_wallet = get_platform_wallet()
                                Transaction.objects.create(wallet=platform_wallet, order=order, tx_type='DEPOSIT_INCOME',
                                    coin_units_per_coin=10, amount=1, balance_before=1920, balance_after=1921)
                                with self.assertLogs('engagement.tasks', level='ERROR'):
                                    self.assertEqual(confirm_due_consumption(), 0)
                                self.assertEqual(original_manifest.people.count(), 1)
                                self.assertFalse(order.transactions.filter(tx_type='SHOP_INCOME').exists())
                                transaction.set_rollback(True)
                        self.assertEqual(confirm_due_consumption(), 1)
                        self.assertEqual(confirm_due_consumption(), 0)
                        order.refresh_from_db()
                        manifest = OrderSegmentSettlementManifest.objects.get(order=order)
                        proof = manifest.legacy_wallet_cutover
                        self.assertEqual(proof['funding']['payment_id'], original_payment[0])
                        self.assertEqual(proof['funding']['source_kind'], 'selected' if partly_paid else 'default')
                        self.assertEqual(proof['legacy_people'], [original_manifest.people.order_by('pk').first().pk] if partly_paid else [])
                        if partly_paid:
                            self.assertEqual((manifest.pk, manifest.plan_hash), (original_manifest.pk, original_manifest.plan_hash))
                        with transaction.atomic():
                            verify_finalized(order, manifest)
                        self.assertEqual(ConsumptionConfirmation.objects.get(order=order).amount, 10000)
                        self.assertEqual(order.transactions.values_list('id', 'amount', 'coin_units_per_coin').get(tx_type='PAY'), original_payment)
                        self.assertEqual(list(order.transactions.filter(tx_type__in=('INCOME', 'DEPOSIT', 'DEPOSIT_INCOME', 'SHOP_INCOME'))
                            .order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                            ([('INCOME', 3200, 10), ('DEPOSIT', -1920, 10), ('DEPOSIT_INCOME', 1920, 10)] if partly_paid
                             else [('INCOME', 32000, 100), ('DEPOSIT', -19200, 100), ('DEPOSIT_INCOME', 19200, 100)]) + [
                             ('INCOME', 48000, 100), ('DEPOSIT', -28800, 100), ('DEPOSIT_INCOME', 28800, 100),
                             ('SHOP_INCOME', 20000, 100)])
                        new_wallet = Wallet.objects.get(user=replacement)
                        self.assertEqual((new_wallet.balance, get_platform_wallet().balance), (19200, 68000))
                        posting = PreciseEarningsDeposit.objects.get(income_transaction__order=order, profile__user=replacement)
                        self.assertEqual((posting.paid_before, posting.paid_after), (0, 28800))
                        paid_at = order.transactions.get(tx_type='PAY').created_at
                        period = (paid_at, paid_at + timedelta(days=1))
                        self.assertEqual(costs(order.pk, *period), {'provider': 8000, 'referral': 0, 'gift_compensation': 0})
                        fixture.login(replacement)
                        detail_path = f'/api/orders/orders/{order.pk}/'
                        booked = fixture.ok(fixture.client.get(detail_path))
                        self.assertEqual((booked['settlement_status'], booked['expected_income'], booked['coin_units_per_coin']),
                                         ('SETTLED', 48000, 100))
                        breakdown_path = f'{detail_path}settlement-breakdown/'
                        breakdown = fixture.ok(fixture.client.get(breakdown_path))
                        self.assertEqual((breakdown['coin_units_per_coin'], breakdown['totals']['posted_income_raw'],
                                          breakdown['person_settlement']['income_transaction']['amount_raw']), (100, 48000, 48000))
                        with transaction.atomic():
                            Transaction.objects.filter(pk=posting.income_transaction_id).update(coin_units_per_coin=10)
                            damaged = fixture.ok(fixture.client.get(detail_path))
                            self.assertEqual((damaged['settlement_status'], damaged['expected_income']), ('REVIEW', None))
                            self.assertIsNone(costs(order.pk, *period))
                            transaction.set_rollback(True)
                        with transaction.atomic():
                            Transaction.objects.filter(pk=posting.income_transaction_id).update(created_at=paid_at - timedelta(seconds=1))
                            self.assertEqual(fixture.ok(fixture.client.get(detail_path))['settlement_status'], 'REVIEW')
                            self.assertIsNone(costs(order.pk, *period))
                            transaction.set_rollback(True)
                        with transaction.atomic():
                            Transaction.objects.create(wallet=new_wallet, order=order, tx_type='INCOME',
                                coin_units_per_coin=100, amount=1, balance_before=19200, balance_after=19201)
                            self.assertEqual(fixture.ok(fixture.client.get(detail_path))['settlement_status'], 'REVIEW')
                            self.assertIsNone(costs(order.pk, *period))
                            transaction.set_rollback(True)
                        fixture.login(fixture.boss)
                        boss_view = fixture.ok(fixture.client.get(detail_path))
                        self.assertEqual((boss_view['settlement_status'], boss_view['amount'], boss_view['coin_units_per_coin']),
                                         ('SETTLED', 100000, 100))
                        fixture.login(fixture.admin)
                        admin_path = f'/api/admin/orders/{order.pk}/'
                        staff_view = fixture.ok(fixture.client.get(admin_path))
                        self.assertEqual((staff_view['settlement_status'], staff_view['shop_income']), ('SETTLED', 20000))
                        with transaction.atomic():
                            Transaction.objects.filter(pk=manifest.store_transaction_id).update(coin_units_per_coin=10)
                            damaged = fixture.ok(fixture.client.get(admin_path))
                            self.assertEqual((damaged['settlement_status'], damaged['shop_income']), ('REVIEW', None))
                            self.assertIsNone(costs(order.pk, *period))
                            transaction.set_rollback(True)

    def test_open_single_grab_timeout_waits_for_store_book_and_recovers_the_same_round(self):
        self.exercise_open_grab_timeout()

    def test_open_team_grab_timeout_waits_for_store_book_and_recovers_the_same_round(self):
        self.exercise_open_grab_timeout(team=True)

    def prepare_paid_grab_orders(self, *, team=False):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from console.grab_config import save_grab_window
        from console.payroll_models import PayrollEventBarrier
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.grab_config import current_rules
        from orders.models import OrderGrabRound
        from orders.tasks import open_committed_grab_order
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True,
            GRAB_COMMITTED_OPENING_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
            GRAB_TEAM_WINDOW_ENABLED=team, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
            ORDER_TIMEOUT_NOTICE_RECOVERY_ENABLED=True,
            BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=True, REQUIRE_RECHARGE_PROOF=True,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        rounds = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_order_matures_once_and_all_roles_see_settlement')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                PayrollEventBarrier.objects.get_or_create(pk=1)
                fixture.setUp()
                if team:
                    fixture.service.fulfillment_provider_count = 2
                    fixture.service.save(update_fields=['fulfillment_provider_count'])
                save_grab_window(30, current_rules()['version'], lambda *_: None)
                fixture.ok(fixture.recharge())
                fixture.login(fixture.boss)
                with patch.object(open_committed_grab_order, 'delay') as enqueue:
                    bought = fixture.ok(fixture.client.post('/api/orders/create/', {
                        'service_id': fixture.service.pk, 'support_contact_id': fixture.card.pk,
                        'dispatch_route': 'PUBLIC', 'dispatch_mode': 'AUTO_GRAB',
                        'client_request_id': 'book-open-grab-wallet-payment',
                    }, format='json'))
                enqueue.assert_called_once_with(bought['id'])
                self.assertEqual(open_committed_grab_order.run(bought['id']), 'OPENED')
                round_ = OrderGrabRound.objects.get(pool__order_id=bought['id'])
                state = round_.team_state if team else round_.single_state
                self.assertEqual((state.status, round_.pool.order.grab_opening_intent.state),
                                 ('OPEN', 'OBSERVED'))
                self.assertEqual(round_.pool.required_provider_count, 2 if team else 1)
                rounds[store.slug] = (fixture, round_, state)
        return rounds

    def exercise_open_grab_timeout(self, *, team=False):
        from datetime import timedelta

        from common.mysql_test_support import mysql_settlement_time
        from engagement.models import DefaultPaymentSource
        from orders.models import Order
        from orders.tasks import auto_cancel_pending_order, finalize_single_grab, finalize_team_grab
        from site_messages.models import OrderTimeoutNotice
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        rounds = self.prepare_paid_grab_orders(team=team)

        def resolve_due(store, *, command=False):
            _, round_, _ = rounds[store.slug]
            order_id = round_.pool.order_id
            deadline = round_.total_deadline + timedelta(seconds=1)
            with store_context(store), mysql_settlement_time(deadline):
                if not command:
                    return auto_cancel_pending_order.run(order_id)
                stdout = StringIO()
                call_command('store_command', '--store', store.slug, 'check_order_timeout', stdout=stdout)
                return stdout.getvalue()

        with store_context(left):
            self.assertTrue(pause_wallet_writes('single-window-timeout-cutover'))
        self.assertEqual(resolve_due(left), 'wallet_book_write_paused')
        self.assertIn('已取消 0 笔，暂停待处理 1 笔', resolve_due(left, command=True))
        self.assertEqual(resolve_due(right), 'cancelled')
        with store_context(left):
            _, left_round, left_state = rounds[left.slug]
            order = Order.objects.get(pk=left_round.pool.order_id)
            left_state.refresh_from_db()
            self.assertEqual((order.status, left_state.status), ('PENDING', 'OPEN'))
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(OrderTimeoutNotice.objects.filter(order=order).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='single-window-timeout-cutover')['changed'])
            self.assertTrue(resume_wallet_writes('single-window-timeout-cutover', expected_coin_units=100))
        self.assertIn('已取消 1 笔', resolve_due(left, command=True))

        for store, units in ((left, 100), (right, 10)):
            _, round_, _ = rounds[store.slug]
            with store_context(store):
                order = Order.objects.get(pk=round_.pool.order_id)
                finalize = finalize_team_grab if team else finalize_single_grab
                self.assertEqual(finalize.run(order.pk, round_.pk), 'CANCELLED')
                self.assertEqual((order.status, order.payment_status), ('CANCELLED', 'REFUNDED'))
                self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                                 [('PAY', -10000, 10), ('REFUND', 1000 * units, units)])
                source = DefaultPaymentSource.objects.get(snapshot__order=order)
                self.assertEqual((source.amount, source.refunded_amount, source.allocation.lot.remaining),
                                 (10000, 10000, 2100 * units))
                self.assertEqual(order.status_logs.filter(action='AUTO_CANCEL').count(), 1)
                self.assertEqual(OrderTimeoutNotice.objects.get(order=order).refund_id, order.refund_records.get().pk)

    def test_staff_grab_refund_waits_for_book_and_recovers_the_original_application(self):
        from datetime import timedelta
        from unittest.mock import patch

        from django.test import override_settings

        from console.models import AdminAuditLog
        from orders.grab_review import mark_round_review
        from orders.models import Order, OrderGrabReviewCancellation, OrderGrabRound
        from site_messages.models import CustomerCancellationNotice
        from site_messages.order_customer_cancel_notice import deliver
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        rounds = self.prepare_paid_grab_orders()
        self.enterContext(override_settings(CUSTOMER_CANCEL_NOTICE_RECOVERY_ENABLED=True))
        admin_body = {'action': 'CANCEL', 'reason': '隔离核对后取消原抢单', 'client_request_id': 'staff-book-grab-review'}
        buyer_body = {'reason': '请核对后取消订单', 'client_request_id': 'buyer-book-grab-review'}
        with store_context(left):
            self.assertTrue(pause_wallet_writes('staff-grab-review-conversion'))

        for store in (left, right):
            fixture, round_, state = rounds[store.slug]
            with store_context(store):
                mark_round_review(state, '隔离抢单待核对')
                fixture.login(fixture.boss)
            response = fixture.client.post(f'/api/orders/orders/{round_.pool.order_id}/cancel/', buyer_body, format='json')
            self.assertEqual(fixture.ok(response), {'status': 'PENDING'})
            with store_context(store):
                fixture.login(fixture.admin)

        def process(store, data=admin_body):
            fixture, round_, _ = rounds[store.slug]
            return fixture.client.post(f'/api/admin/grab-reviews/{round_.pool.order_id}/actions/', data, format='json')

        paused = process(left)
        self.assertEqual((paused.status_code, paused.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
        _, left_round, _ = rounds[left.slug]
        with store_context(left):
            order = left_round.pool.order
            original = OrderGrabReviewCancellation.objects.get(order=order)
            self.assertEqual((original.request_key, original.status), (buyer_body['client_request_id'], 'PENDING'))
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(CustomerCancellationNotice.objects.filter(order=order).exists())
            self.assertFalse(AdminAuditLog.objects.filter(resource='grab-review', object_id=str(order.pk)).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='staff-grab-review-conversion')['changed'])
            self.assertTrue(resume_wallet_writes('staff-grab-review-conversion', expected_coin_units=100))
        _, right_round, _ = rounds[right.slug]
        with store_context(right):
            Order.objects.filter(pk=right_round.pool.order_id).update(payment_status=Order.PaymentStatus.UNPAID)
        unknown_payment = process(right)
        self.assertEqual((unknown_payment.status_code, unknown_payment.data.get('errorCode')),
                         (409, 'REFUND_RECEIPT_REVIEW'), unknown_payment.data)
        with store_context(right):
            self.assertFalse(right_round.pool.order.refund_records.exists())
            Order.objects.filter(pk=right_round.pool.order_id).update(payment_status=Order.PaymentStatus.PAID)
        self.assertEqual(process(right).data.get('code'), 0)
        with patch('site_messages.order_customer_cancel_notice.deliver') as delayed:
            result = process(left)
        self.assertEqual((result.status_code, result.data.get('code')), (200, 0), result.data)
        delayed.assert_called_once()
        with store_context(left):
            self.assertTrue(pause_wallet_writes('staff-grab-review-original-receipt'))
        self.assertEqual(process(left).data, result.data)
        changed = process(left, {**admin_body, 'reason': '改用不同取消理由'})
        self.assertEqual(changed.status_code, 409, changed.data)

        for store, units in ((left, 100), (right, 10)):
            _, round_, state = rounds[store.slug]
            with store_context(store):
                order = round_.pool.order
                state.refresh_from_db()
                order.refresh_from_db()
                application = OrderGrabReviewCancellation.objects.get(order=order)
                self.assertEqual((order.status, state.status, application.status), ('CANCELLED', 'CANCELLED', 'CANCELLED'))
                audit = AdminAuditLog.objects.get(resource='grab-review', object_id=str(order.pk))
                self.assertEqual(audit.request_body, admin_body)
                refund = order.refund_records.get()
                credit = refund.customer_transaction
                self.assertEqual((credit.amount, credit.coin_units_per_coin), (1000 * units, units))
                notice = CustomerCancellationNotice.objects.get(order=order)
                self.assertEqual((notice.review_audit_id, notice.refund_id, notice.wallet_transaction_id),
                                 (audit.pk, refund.pk, credit.pk))
                if store == right:
                    self.assertIsNotNone(notice.message_id)
        with store_context(left):
            order = left_round.pool.order
            audit = AdminAuditLog.objects.get(resource='grab-review', object_id=str(order.pk))
            damaged_body = {**admin_body, 'client_request_id': 'changed-staff-audit-key'}
            AdminAuditLog.objects.filter(pk=audit.pk).update(request_body=damaged_body)
        wrong_audit = process(left, damaged_body)
        self.assertEqual((wrong_audit.status_code, wrong_audit.data.get('errorCode')),
                         (409, 'REFUND_RECEIPT_REVIEW'), wrong_audit.data)
        with store_context(left):
            AdminAuditLog.objects.filter(pk=audit.pk).update(request_body=admin_body)
            OrderGrabRound.objects.filter(pk=left_round.pk).update(total_deadline=left_round.total_deadline + timedelta(seconds=1))
        wrong_round = process(left)
        self.assertEqual((wrong_round.status_code, wrong_round.data.get('errorCode')),
                         (409, 'REFUND_RECEIPT_REVIEW'), wrong_round.data)
        with store_context(left):
            OrderGrabRound.objects.filter(pk=left_round.pk).update(total_deadline=left_round.total_deadline)
            OrderGrabReviewCancellation.objects.filter(order=order).update(request_key='wrong-buyer-application')
            notice = CustomerCancellationNotice.objects.get(order=order)
            deliver(notice.pk)
            notice.refresh_from_db()
            self.assertIsNone(notice.message_id)
            self.assertTrue(notice.skipped_reason)
            OrderGrabReviewCancellation.objects.filter(order=order).update(request_key=buyer_body['client_request_id'])
            Transaction.objects.filter(pk=order.refund_records.get().customer_transaction_id).update(amount=100001)
        broken = process(left)
        self.assertEqual((broken.status_code, broken.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'), broken.data)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False):
            broken = process(left)
            self.assertEqual((broken.status_code, broken.data.get('errorCode')),
                             (409, 'REFUND_RECEIPT_REVIEW'), broken.data)

    def test_timed_single_grab_wallet_return_retains_the_original_buyer_request(self):
        self.exercise_timed_grab_wallet_return()

    def test_timed_team_grab_wallet_return_retains_the_original_buyer_request(self):
        self.exercise_timed_grab_wallet_return(team=True)

    def exercise_timed_grab_wallet_return(self, *, team=False):
        from datetime import timedelta
        from time import sleep

        from django.test import override_settings

        from common.mysql_test_support import mysql_settlement_time
        from engagement.models import DefaultPaymentSource
        from orders.models import OrderGrabReceiptProbe
        from site_messages.models import CustomerCancellationNotice
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        rounds = self.prepare_paid_grab_orders(team=team)
        self.enterContext(override_settings(CUSTOMER_CANCEL_NOTICE_RECOVERY_ENABLED=True))
        body = {'reason': '原付款限时申请取消', 'client_request_id': 'original-buyer-grab-request'}

        def submit(store, payload=body):
            fixture, round_, _ = rounds[store.slug]
            return fixture.client.post(f'/api/orders/orders/{round_.pool.order_id}/cancel/', payload, format='json')

        sleep(.075)
        right_fixture, right_round, _ = rounds[right.slug]
        with store_context(right):
            buyer = right_fixture.accounts[right_fixture.boss.pk]
            original_cycle = buyer.business_cycle
            ClubAccount.objects.filter(pk=buyer.pk).update(business_cycle=original_cycle + 1)
            buyer.refresh_from_db()
            right_fixture.login(right_fixture.boss)
        wrong_buyer = submit(right)
        self.assertEqual((wrong_buyer.status_code, wrong_buyer.data.get('errorCode')), (409, 'REQUEST_ID_CONFLICT'))
        with store_context(right):
            self.assertFalse(OrderGrabReceiptProbe.objects.filter(round=right_round, kind='BOSS_CANCEL').exists())
            ClubAccount.objects.filter(pk=buyer.pk).update(business_cycle=original_cycle)
            buyer.refresh_from_db()
            right_fixture.login(right_fixture.boss)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('timed-grab-wallet-conversion'))
        paused = submit(left)
        self.assertEqual((paused.status_code, paused.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
        _, left_round, _ = rounds[left.slug]
        with store_context(left):
            left_order = left_round.pool.order
            probe = OrderGrabReceiptProbe.objects.get(round=left_round, request_key=body['client_request_id'])
            self.assertEqual((probe.kind, probe.state, probe.actor_business_cycle),
                             ('BOSS_CANCEL', 'BEFORE', left_order.business_cycle))
            self.assertFalse(left_order.refund_records.exists())
            self.assertFalse(CustomerCancellationNotice.objects.filter(order=left_order).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='timed-grab-wallet-conversion')['changed'])
            self.assertTrue(resume_wallet_writes('timed-grab-wallet-conversion', expected_coin_units=100))
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False):
            self.assertEqual(submit(right).data.get('data', {}).get('status'), 'CANCELLED')
        with store_context(right):
            self.assertTrue(pause_wallet_writes('timed-grab-legacy-receipt'))
            self.assertTrue(convert_live_wallets(pause_request_id='timed-grab-legacy-receipt')['changed'])
        with store_context(left), mysql_settlement_time(left_round.total_deadline + timedelta(seconds=1)):
            result = submit(left)
        self.assertEqual((result.status_code, result.data.get('code')), (200, 0), result.data)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('timed-grab-original-receipt'))
        self.assertEqual(submit(left).data, result.data)

        for store, round_, units in ((left, left_round, 100), (right, right_round, 10)):
            data = submit(store).data.get('data', {})
            with store_context(store):
                order = round_.pool.order
                refund = order.refund_records.get()
                credit = refund.customer_transaction
                self.assertEqual(data, {'id': order.pk, 'status': 'CANCELLED', 'payment_status': 'REFUNDED',
                    'amount': 10000, 'coin_units_per_coin': 10, 'client_request_id': body['client_request_id'],
                    'wallet_credit': {'amount': 1000 * units, 'coin_units_per_coin': units, 'transaction_id': credit.pk}})
                source = DefaultPaymentSource.objects.get(snapshot__order=order)
                self.assertEqual((source.refunded_amount, source.allocation.lot.remaining), (10000, 210000))
                self.assertEqual(order.status_logs.filter(action='CANCEL').count(), 1)
                self.assertFalse(order.status_logs.filter(action='AUTO_CANCEL').exists())

        other = submit(left, {**body, 'client_request_id': 'new-grab-request'})
        self.assertEqual(other.data.get('data'), {'status': 'CANCELLED'})
        changed = submit(left, {**body, 'reason': '不同取消说明'})
        self.assertEqual((changed.status_code, changed.data.get('errorCode')), (409, 'REQUEST_ID_CONFLICT'))
        with store_context(left):
            OrderGrabReceiptProbe.objects.filter(pk=probe.pk).update(actor_business_cycle=left_order.business_cycle + 1)
        broken = submit(left)
        self.assertEqual((broken.status_code, broken.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'))

    def test_unpooled_timeout_wallet_refund_waits_for_store_book_and_retries_from_command(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from common.mysql_test_support import mysql_settlement_time
        from engagement.models import DefaultPaymentSource
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.grab_round_facts import pool_exists
        from orders.models import Order, OrderGrabPoolOpeningIntent
        from orders.tasks import auto_cancel_pending_order
        from site_messages.models import OrderTimeoutNotice
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, ORDER_TIMEOUT_NOTICE_RECOVERY_ENABLED=True,
            BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=True, REQUIRE_RECHARGE_PROOF=True,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        orders = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_order_matures_once_and_all_roles_see_settlement')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                fixture.setUp()
                fixture.ok(fixture.recharge(trade_no='book-timeout-recharge', request_id='book-timeout-recharge'))
                fixture.login(fixture.boss)
                response = fixture.ok(fixture.client.post('/api/orders/create/', {
                    'service_id': fixture.service.pk, 'support_contact_id': fixture.card.pk, 'dispatch_route': 'PUBLIC',
                    'dispatch_mode': 'BOSS_SELECT', 'client_request_id': 'book-timeout-payment',
                }, format='json'))
                order = Order.objects.get(pk=response['id'])
                self.assertEqual((order.status, order.payment_status, order.requires_boss_selection), ('PENDING', 'PAID', True))
                self.assertIsNotNone(order.auto_cancel_at)
                self.assertFalse(pool_exists(order.pk))
                self.assertFalse(OrderGrabPoolOpeningIntent.objects.filter(order=order).exists())
                orders[store.slug] = (order.pk, order.auto_cancel_at)

        def run_task(store):
            order_id, deadline = orders[store.slug]
            with store_context(store), mysql_settlement_time(deadline + timedelta(seconds=1)):
                auto_cancel_pending_order.push_request(headers={'store_slug': store.slug}, called_directly=False)
                try:
                    return auto_cancel_pending_order(order_id)
                finally:
                    auto_cancel_pending_order.pop_request()

        def run_command(store):
            _, deadline = orders[store.slug]
            output = StringIO()
            with store_context(store), mysql_settlement_time(deadline + timedelta(seconds=1)):
                call_command('store_command', '--store', store.slug, 'check_order_timeout', stdout=output)
            return output.getvalue()

        left_order, left_deadline = orders[left.slug]
        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-timeout-cutover'))
        self.assertEqual(run_task(left), 'wallet_book_paused')
        self.assertIn('已取消 0 笔，暂停待处理 1 笔', run_command(left))
        self.assertEqual(run_task(right), 'cancelled')
        with store_context(left):
            order = Order.objects.get(pk=left_order)
            self.assertEqual((order.status, order.auto_cancel_at), ('PENDING', left_deadline))
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(order.status_logs.filter(action='AUTO_CANCEL').exists())
            self.assertFalse(OrderTimeoutNotice.objects.filter(order=order).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='book-timeout-cutover')['changed'])
        self.assertEqual(run_task(left), 'wallet_book_paused')
        with store_context(left):
            self.assertTrue(resume_wallet_writes('book-timeout-cutover', expected_coin_units=100))
        self.assertIn('已取消 1 笔', run_command(left))
        self.assertEqual(run_task(left), 'skip:status=CANCELLED')
        self.assertIn('共 0 笔，已取消 0 笔', run_command(left))

        for store, units in ((left, 100), (right, 10)):
            order_id, _ = orders[store.slug]
            with store_context(store):
                order = Order.objects.get(pk=order_id)
                self.assertEqual((order.status, order.payment_status), ('CANCELLED', 'REFUNDED'))
                refund = order.refund_records.get()
                source = DefaultPaymentSource.objects.get(snapshot__order=order)
                original = order.transactions.get(tx_type='PAY')
                self.assertEqual((original.amount, original.coin_units_per_coin), (-10000, 10))
                self.assertEqual((source.amount, source.refunded_amount, source.snapshot.coin_units_per_coin), (10000, 10000, 10))
                self.assertEqual((refund.amount, refund.customer_transaction.amount,
                                  refund.customer_transaction.coin_units_per_coin), (10000, 1000 * units, units))
                self.assertEqual((source.allocation.lot.remaining, source.allocation.lot.coin_units_per_coin), (2100 * units, units))
                self.assertEqual(order.status_logs.filter(action='AUTO_CANCEL').count(), 1)
                notice = OrderTimeoutNotice.objects.get(order=order)
                self.assertEqual((notice.refund_id, notice.refunded_to_wallet), (refund.pk, True))

    def test_manual_report_approval_waits_for_book_and_recovers_the_original_income(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.models import LegacyAccountMap
        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.tests.factories import make_console_user, make_provider
        from site_messages.models import Message, ReportApprovalNotice
        from site_messages.tasks import recover_order_assignment_notices
        from stores.models import StoreDomain
        from wallet.models import ProviderReport, SystemConfig, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            REPORT_APPROVAL_NOTICE_RECOVERY_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False))
        tenants = {}
        for store, host, count in ((left, 'sl.esports.club', 2), (right, 'xa.esports.club', 1)):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                SystemConfig.objects.update_or_create(key='club_income_rules_enabled', defaults={'value': '0'})
                user = make_provider(deposit_mode='CASH')
                provider = get_or_create_account_for_legacy_user(user)
                user.escort_profile.account = provider
                user.escort_profile.save(update_fields=['account'])
                reports = [ProviderReport.objects.create(provider=user, provider_account=provider, game_name='隔离手工报单',
                    amount=151, commission_rate=20, status='PENDING') for _ in range(count)]
                clients = []
                for _ in range(2):
                    staff = make_console_user(['report:audit', 'report:view'])
                    account = get_or_create_account_for_legacy_user(staff)
                    staff.admin_membership.account = account
                    staff.admin_membership.save(update_fields=['account'])
                    clients.append(APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0]))
                tenants[store.slug] = (reports, clients, provider)

        def approve(client, report):
            return client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json')

        (original, pending), (auditor, other_auditor), provider = tenants[left.slug]
        first = approve(auditor, original)
        self.assertEqual(first.data.get('code'), 0, first.data)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-manual-report'))
        blocked = approve(auditor, pending)
        self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        original_credit = first.data['data']['wallet_credit']
        self.assertEqual((original_credit['amount'], original_credit['coin_units_per_coin']), (120, 10))
        self.assertEqual(approve(auditor, original).data['data']['wallet_credit'], original_credit)
        self.assertEqual(approve(other_auditor, original).status_code, 409)

        (other_report,), (other_operator, _), other_provider = tenants[right.slug]
        self.assertEqual(approve(other_operator, other_report).data.get('code'), 0)
        with store_context(left):
            pending.refresh_from_db()
            self.assertEqual((pending.status, pending.transaction_id), ('PENDING', None))
            self.assertEqual(Wallet.objects.get(account=provider).balance, 120)
            self.assertFalse(ReportApprovalNotice.objects.filter(report=pending).exists())
            Transaction.objects.filter(pk=original_credit['transaction_id']).update(amount=119, balance_after=119)
        damaged = approve(auditor, original)
        self.assertEqual((damaged.status_code, damaged.data.get('errorCode')), (409, 'REPORT_PAYMENT_REVIEW'), damaged.data)
        with store_context(left):
            Transaction.objects.filter(pk=original_credit['transaction_id']).update(amount=120, balance_after=120)
            self.assertTrue(convert_live_wallets(pause_request_id='book-manual-report')['changed'])
            self.assertTrue(resume_wallet_writes('book-manual-report', expected_coin_units=100))
            original.refresh_from_db()
            auditor_map = LegacyAccountMap.objects.get(account_id=original.auditor_account_id)
            LegacyAccountMap.objects.filter(pk=auditor_map.pk).update(legacy_user_id=10**12 + auditor_map.pk)
        invalid_operator = approve(auditor, pending)
        self.assertEqual((invalid_operator.status_code, invalid_operator.data.get('errorCode')),
                         (409, 'REPORT_PAYMENT_REVIEW'), invalid_operator.data)
        with store_context(left):
            pending.refresh_from_db()
            self.assertIsNone(pending.transaction_id)
            self.assertEqual(Wallet.objects.get(account=provider).balance, 1200)
            LegacyAccountMap.objects.filter(pk=auditor_map.pk).update(legacy_user_id=auditor_map.legacy_user_id)

        with patch('site_messages.report_approval_notice.deliver'):
            current = approve(auditor, pending)
        self.assertEqual(current.data.get('code'), 0, current.data)
        new_credit = current.data['data']['wallet_credit']
        self.assertEqual((new_credit['amount'], new_credit['coin_units_per_coin']), (1200, 100))
        with store_context(left):
            self.assertEqual(ReportApprovalNotice.objects.get(report=pending).status, 'PENDING')
            recover_order_assignment_notices()
            recover_order_assignment_notices()
            self.assertTrue(pause_wallet_writes('book-manual-report-replay'))
        self.assertEqual(approve(auditor, pending).data['data']['wallet_credit'], new_credit)
        self.assertEqual(approve(auditor, original).data['data']['wallet_credit'], original_credit)

        for store, account, expected, ending in ((left, provider, [(120, 10), (1200, 100)], (2400, 100)),
                                                  (right, other_provider, [(120, 10)], (120, 10))):
            with store_context(store):
                self.assertEqual(list(Transaction.objects.filter(wallet__account=account, tx_type='INCOME')
                    .order_by('pk').values_list('amount', 'coin_units_per_coin')), expected)
                self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(account=account), ending)
                self.assertEqual(ReportApprovalNotice.objects.filter(account=account, status='SENT').count(), len(expected))
                self.assertEqual(Message.objects.filter(recipient_account=account, title='报单审核通过').count(), len(expected))

    def test_linked_report_review_keeps_audited_evidence_while_wallet_is_paused(self):
        from datetime import timedelta
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from common.mysql_test_support import mysql_settlement_time
        from engagement.tasks import confirm_due_consumption
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.models import Order
        from orders.tests.test_release_flow import screenshot
        from stores.models import StoreDomain
        from wallet.models import ProviderReport, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            ORDINARY_SERVICE_FUNDING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False, REQUIRE_ORDER_EVIDENCE_IMAGES=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        reports = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_precise_single_addon_settles_actual_principal_and_original_commission')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                self.assertTrue(pause_wallet_writes('linked-review-conversion'))
                self.assertTrue(convert_live_wallets(pause_request_id='linked-review-conversion')['changed'])
                self.assertTrue(resume_wallet_writes('linked-review-conversion', expected_coin_units=100))
                fixture.setUp()
                order, _, _, recipient, shop, _, _ = fixture._buy_precise_addon(settlement_hours=1)
                fixture.login(fixture.provider)
                fixture.ok(fixture.client.post(f'/api/orders/orders/{order.pk}/complete/', {
                    'completion_image': screenshot(),
                }, format='multipart'))
                report = ProviderReport.objects.get(order=order, provider=fixture.provider)
                fixture.ok(fixture.client.post(f'/api/wallet/reports/{report.pk}/images/', {
                    'image': screenshot(), 'kind': 'RESULT',
                }, format='multipart'))
                fixture.ok(fixture.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
                report.refresh_from_db()
                order.refresh_from_db()
                self.assertEqual(report.status, 'PENDING')
                self.assertIsNone(order.settled_at)
                due = max(order.completed_at, report.submitted_at) + timedelta(hours=1, seconds=1)
                reports[store.slug] = (fixture, order.pk, report.pk, recipient.pk, shop.pk, due)

        def approve(store):
            fixture, _, report_id, _, _, at = reports[store.slug]
            with store_context(store), mysql_settlement_time(at):
                fixture.login(fixture.admin)
                result = fixture.ok(fixture.client.post(f'/api/admin/reports/{report_id}/approve/', {}, format='json'))
                self.assertEqual(result['status'], 'APPROVED')

        left_fixture, order_id, report_id, recipient_id, shop_id, left_due = reports[left.slug]
        with store_context(left):
            self.assertTrue(pause_wallet_writes('linked-review-stop'))
        approve(left)
        with store_context(left):
            self.assertIsNone(Order.objects.get(pk=order_id).settled_at)
            report = ProviderReport.objects.get(pk=report_id)
            self.assertEqual((report.status, report.auditor_account_id), ('APPROVED', left_fixture.accounts[left_fixture.admin.pk].pk))
            self.assertFalse(Wallet.objects.filter(pk__in=(recipient_id, shop_id)).exclude(balance=0).exists())
        approve(right)
        with store_context(left), mysql_settlement_time(left_due + timedelta(seconds=1)):
            self.assertEqual(confirm_due_consumption(), 0)
            self.assertTrue(resume_wallet_writes('linked-review-stop', expected_coin_units=100))
            self.assertEqual(confirm_due_consumption(), 1)
            self.assertEqual(confirm_due_consumption(), 0)

        for store in (left, right):
            _, order_id, _, recipient_id, shop_id, _ = reports[store.slug]
            with store_context(store):
                self.assertIsNotNone(Order.objects.get(pk=order_id).settled_at)
                self.assertEqual((Wallet.objects.get(pk=recipient_id).balance, Wallet.objects.get(pk=shop_id).balance), (2325, 175))
                self.assertEqual(Transaction.objects.filter(order_id=order_id, tx_type__in=('INCOME', 'SHOP_INCOME')).count(), 4)

    def test_hourly_completion_waits_for_wallet_and_replays_the_original_refund(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from engagement.confirmation import process_order
        from orders.models import Order
        from orders.tests.test_fulfillment_receipts import picture
        from orders.tests.test_release_flow import screenshot
        from orders.tests.test_reservation_money_lifecycle import ReservationMoneyLifecycleTest
        from site_messages.models import OrderRefundNotice
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, ProviderReport, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
            ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', EARLY_COMPLETION_HOURS_ENABLED=True,
            WALLET_HUNDREDTHS_API_ENABLED=True,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        order_fixtures = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = ReservationMoneyLifecycleTest(
                methodName='test_hourly_early_completion_recalculates_original_percentage_on_retained_service')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                self.assertTrue(pause_wallet_writes('hourly-book-conversion'))
                self.assertTrue(convert_live_wallets(pause_request_id='hourly-book-conversion')['changed'])
                self.assertTrue(resume_wallet_writes('hourly-book-conversion', expected_coin_units=100))
                fixture.setUp()
                order, url = fixture.start_precise_hourly_order(commission_rate=7, native_book=True)
                fixture.confirm_hours(url + 'early-completion/hours/', 2100, 'hourly-provider-actual')
                fixture.login(fixture.boss)
                agreed = fixture.confirm_hours(url + 'early-completion/hours/', 2100, 'hourly-boss-actual')
                self.assertEqual((agreed['billable_seconds'], agreed['refund_amount']), (1800, 500))
                fixture.login(fixture.admin)
                bypass = fixture.client.post(f'/api/admin/orders/{order.pk}/complete/', {}, format='json')
                self.assertEqual(bypass.data['code'], 400, bypass.data)
                fixture.login(fixture.provider)
                self.assertEqual(Wallet.objects.get(account_id=order.customer_account_id).balance, 199000)
                order_fixtures[store.slug] = (fixture, order.pk, url)

        key = 'hourly-completion-original'

        def complete(store, image=None):
            fixture, _, url = order_fixtures[store.slug]
            return fixture.client.post(url + 'complete/', {
                'client_request_id': key, 'completion_image': image or screenshot(),
            }, format='multipart')

        _, left_order_id, _ = order_fixtures[left.slug]
        with store_context(left):
            self.assertTrue(pause_wallet_writes('hourly-refund-stop'))
        paused = complete(left)
        self.assertEqual((paused.status_code, paused.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
        with store_context(left):
            self.assertEqual(Order.objects.get(pk=left_order_id).status, Order.Status.IN_SERVICE)
            self.assertFalse(IdempotencyKey.objects.filter(request_id=key).exists())
            self.assertFalse(Transaction.objects.filter(order_id=left_order_id, tx_type='REFUND').exists())
            self.assertFalse(OrderRefundNotice.objects.filter(refund__order_id=left_order_id).exists())
        fixture, _, _ = order_fixtures[right.slug]
        with override_settings(WALLET_HUNDREDTHS_API_ENABLED=False):
            self.assertEqual(fixture.ok(complete(right))['refund_summary']['amount'], 50)
        with store_context(right):
            self.assertTrue(pause_wallet_writes('hourly-original-legacy-view'))
        right_replay = fixture.ok(complete(right))
        self.assertEqual((right_replay['request_replayed'], right_replay['refund_summary']['amount']), (True, 50))
        with store_context(right):
            self.assertTrue(resume_wallet_writes('hourly-original-legacy-view', expected_coin_units=100))
        with store_context(left):
            self.assertTrue(resume_wallet_writes('hourly-refund-stop', expected_coin_units=100))
        fixture, _, _ = order_fixtures[left.slug]
        self.assertEqual(fixture.ok(complete(left))['refund_summary']['amount'], 500)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('hourly-refund-recovery'))
        replay = fixture.ok(complete(left))
        self.assertTrue(replay['request_replayed'])
        self.assertEqual((replay['coin_units_per_coin'], replay['refund_summary']['amount']), (100, 500))
        changed = complete(left, picture('red'))
        self.assertEqual(changed.status_code, 409, changed.data)
        with store_context(left):
            order = Order.objects.get(pk=left_order_id)
            credit = order.refund_records.get().customer_transaction
            Transaction.objects.filter(pk=credit.pk).update(amount=499)
        damaged = complete(left)
        self.assertEqual(damaged.status_code, 409, damaged.data)
        with store_context(left):
            Transaction.objects.filter(pk=credit.pk).update(amount=500)
            self.assertTrue(resume_wallet_writes('hourly-refund-recovery', expected_coin_units=100))

        for store in (left, right):
            fixture, order_id, _ = order_fixtures[store.slug]
            with store_context(store):
                order = Order.objects.get(pk=order_id)
                self.assertEqual(Wallet.objects.get(account_id=order.customer_account_id).balance, 199500)
                refund = order.refund_records.get()
                delivered = OrderRefundNotice.objects.filter(refund=refund, wallet_transaction=refund.customer_transaction,
                    message__isnull=False)
                self.assertCountEqual(delivered.values_list('account_id', flat=True),
                    [order.customer_account_id, order.provider_account_id])
                report = ProviderReport.objects.get(order=order, provider=fixture.provider)
                fixture.ok(fixture.client.post(f'/api/wallet/reports/{report.pk}/images/',
                    {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
                fixture.ok(fixture.client.post(f'/api/wallet/reports/{report.pk}/submit/'))
                fixture.login(fixture.admin)
                fixture.ok(fixture.client.post(f'/api/admin/reports/{report.pk}/approve/'))
                process_order(order.pk)
                process_order(order.pk)
                self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                    [('PAY', -1000, 100), ('REFUND', 500, 100), ('INCOME', 465, 100), ('SHOP_INCOME', 35, 100)])

    def test_continuation_reward_waits_for_wallet_and_reuses_the_original_income(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.models import OrderContinuation, OrderContinuationReward
        from orders.tasks import award_continuations
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            ORDINARY_SERVICE_FUNDING_ENABLED=True, ORDER_CONTINUATION_REWARD_ENABLED=True,
            BOSS_FUNDING_SELECTION_ENABLED=False, REQUIRE_ORDER_EVIDENCE_IMAGES=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        claims = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_precise_default_principal_continuation_pays_one_exact_reward')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                fixture.setUp()
                order, path, claim_id = fixture._prepare_verified_continuation()
                payment = order.transactions.get(tx_type='PAY')
                earned = order.transactions.get(tx_type='INCOME')
                self.assertEqual((payment.amount, payment.coin_units_per_coin), (-18900, 10))
                self.assertEqual(earned.coin_units_per_coin, 10)
                claims[store.slug] = (fixture, order.pk, path, claim_id, earned.wallet.balance)

        def retry(store):
            fixture, _, _, claim_id, _ = claims[store.slug]
            with store_context(store):
                fixture.login(fixture.admin)
                return fixture.client.post(f'/api/admin/continuations/{claim_id}/retry/', {
                    'reason': '核对同店原续单与奖励',
                }, format='json')

        _, _, _, left_claim, _ = claims[left.slug]
        with store_context(left):
            self.assertTrue(pause_wallet_writes('continuation-reward-conversion'))
            self.assertEqual(award_continuations.run(), 0)
        paused_retry = retry(left)
        self.assertEqual((paused_retry.status_code, paused_retry.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), paused_retry.data)
        with store_context(left):
            row = OrderContinuation.objects.get(pk=left_claim)
            self.assertEqual((row.status, row.reward_state, row.reward_review_reason), ('VERIFIED', 'PENDING', ''))
            self.assertFalse(row.rewards.exists())
            self.assertTrue(convert_live_wallets(pause_request_id='continuation-reward-conversion')['changed'])
            self.assertTrue(resume_wallet_writes('continuation-reward-conversion', expected_coin_units=100))

        with store_context(right):
            self.assertEqual(award_continuations.run(), 1)
            self.assertTrue(pause_wallet_writes('continuation-reward-recovery'))
        fixture, _, _, _, _ = claims[right.slug]
        replay = fixture.ok(retry(right))
        self.assertEqual((replay['reward_state'], replay['rewards'][0]['amount']), ('PAID', 500))
        right_reward_tx = replay['rewards'][0]['transaction_id']
        with store_context(right):
            Transaction.objects.filter(pk=right_reward_tx).update(amount=499)
        damaged = retry(right)
        self.assertEqual((damaged.status_code, damaged.data['data']['reward_state']), (409, 'REVIEW'))
        self.assertIsNone(damaged.data['data']['rewards'][0]['amount'])
        with store_context(right):
            Transaction.objects.filter(pk=right_reward_tx).update(amount=500)
        with store_context(left):
            self.assertEqual(award_continuations.run(), 1)
            self.assertEqual(award_continuations.run(), 0)

        for store, units, factor in ((left, 100, 10), (right, 10, 1)):
            fixture, order_id, path, claim_id, before = claims[store.slug]
            with store_context(store):
                reward = OrderContinuationReward.objects.select_related('transaction__wallet').get(continuation_id=claim_id)
                self.assertTrue(reward.has_verified_payment())
                tx = reward.transaction
                self.assertEqual((reward.amount, tx.order_id, tx.amount, tx.coin_units_per_coin), (500, order_id, 500 * factor, units))
                self.assertEqual((tx.balance_before, tx.balance_after, tx.wallet.balance),
                                 (before * factor, (before + 500) * factor, (before + 500) * factor))
                self.assertEqual(Transaction.objects.filter(order_id=order_id, tx_type='REWARD').count(), 1)
                self.assertIsNotNone(reward.notice_completed_at)
                self.assertEqual(reward.notice_message.recipient_account_id, reward.provider_id)
                fixture.login(fixture.provider)
                read = fixture.ok(fixture.client.get(path))
                self.assertEqual((read['reward_state'], read['rewards'][0]['amount'],
                    read['rewards'][0].get('coin_units_per_coin', 10)), ('PAID', 500 * factor, units))

    def test_subsidy_settlement_retry_waits_for_wallet_and_pays_the_original_share(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings

        from engagement.tasks import retry_completion_subsidies
        from orders.models import Order
        from orders.tests.test_safebox_settlement_clocks import SafeBoxSettlementApiTest
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate, get_platform_wallet
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
        from wallet.settlement_clocks import receipt as clock_receipt
        from wallet.services import get_wallet

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            VIP_SAFE_BOX_SUBSIDY_ENABLED=True, VIP_SAFE_BOX_SEGMENT_CAPTURE_ENABLED=True, REQUIRE_ORDER_EVIDENCE_IMAGES=True,
            ORDINARY_SERVICE_FUNDING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
            GRAB_SINGLE_WINDOW_ENABLED=True, GRAB_POOL_ENTRY_SNAPSHOT_ENABLED=True, GRAB_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=True,
            PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        orders, operators = {}, {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = SafeBoxSettlementApiTest(
                methodName='test_legacy_zero_payment_subsidy_uses_precise_available_pool_and_preserves_deposits')
            self.addCleanup(fixture.doCleanups)

            def client_for(account, bound_host=host):
                client = SafeBoxSettlementApiTest.client_for(account)
                client.defaults['HTTP_HOST'] = bound_host
                return client

            fixture.client_for = client_for
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                fixture.setUp()
                order, operator, provider, player, account = fixture._prepare_legacy_safebox_order()
                get_wallet(user=player, account=account)
                fixture._approve_safebox_report(order, operator, provider, player)
                self.assertIsNone(Order.objects.get(pk=order.pk).settled_at)
                self.assertEqual(retry_completion_subsidies.run(), 0)
                self.assertTrue(pause_wallet_writes('subsidy-wallet-conversion'))
                self.assertTrue(convert_live_wallets(pause_request_id='subsidy-wallet-conversion')['changed'])
                self.assertTrue(resume_wallet_writes('subsidy-wallet-conversion', expected_coin_units=100))
                fixture.ok(operator.post('/api/admin/wallets/platform-topup/', {
                    'reference': 'isolated-subsidy-bank-receipt', 'client_request_id': 'subsidy-fund-original',
                    'amount': 80010, 'coin_units_per_coin': 100,
                }, format='json'))
                orders[store.slug] = (order.pk, account.pk)
                operators[store.slug] = operator

        order_id, _ = orders[left.slug]
        with store_context(left):
            self.assertTrue(pause_wallet_writes('subsidy-payment-stop'))
            self.assertEqual(retry_completion_subsidies.run(), 0)
            order = Order.objects.get(pk=order_id)
            self.assertIsNone(order.settled_at)
            self.assertIsNone(order.platform_subsidy.shares.get().paid_at)
            self.assertEqual(list(order.transactions.values_list('tx_type', flat=True)), ['PAY'])
            self.assertEqual(get_platform_wallet().balance, 80010)
        funds_path = '/api/admin/wallets/platform-funds/'
        original = operators[left.slug].get(funds_path)
        self.assertEqual(original.data['code'], 0, original.data)
        pending = original.data['data']['pending']
        self.assertEqual((original.data['data']['balance'], pending['order_count'], pending['amount']),
                         (80010, 1, 80000))
        self.assertEqual([(row['id'], row['amount']) for row in pending['orders']], [(order_id, 80000)])
        with store_context(right):
            self.assertEqual(retry_completion_subsidies.run(), 1)
            self.assertEqual(retry_completion_subsidies.run(), 0)
        with store_context(left):
            self.assertTrue(resume_wallet_writes('subsidy-payment-stop', expected_coin_units=100))
            self.assertEqual(retry_completion_subsidies.run(), 1)
            self.assertEqual(retry_completion_subsidies.run(), 0)
        from orders.subsidies import _direct_subject_id
        for store in (left, right):
            order_id, provider_id = orders[store.slug]
            current = operators[store.slug].get(funds_path)
            self.assertEqual(current.data['code'], 0, current.data)
            funds = current.data['data']
            self.assertEqual((funds['balance'], funds['pending']['order_count'], funds['pending']['orders']), (10, 0, []))
            with store_context(store):
                order = Order.objects.get(pk=order_id)
                subsidy = order.platform_subsidy
                share = subsidy.shares.get()
                self.assertEqual((Wallet.objects.get(account_id=provider_id).balance, get_platform_wallet().balance),
                                 (80000, 10))
                self.assertEqual(share.amount, 8000)
                self.assertIsNotNone(share.paid_at)
                self.assertIsNotNone(clock_receipt(order, 'MANIFEST', _direct_subject_id(subsidy.pk), 'PLAN'))
                self.assertIsNotNone(clock_receipt(order, 'MANIFEST', _direct_subject_id(subsidy.pk), 'FINALIZE'))
                self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                                 [('PAY', 0, 10), ('SUBSIDY_EXPENSE', -80000, 100), ('INCOME', 80000, 100)])

    def test_completed_main_aftersale_refund_waits_for_wallet_and_recovers_its_case(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from console.models import AdminAuditLog
        from console.payroll_models import PayrollEventBarrier
        from engagement.models import DefaultPaymentSource
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.case_wallet_refund import AUDIT_RESOURCE, MARKER
        from orders.models import AfterSale
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
            BOSS_FUNDING_SELECTION_ENABLED=False, ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        original = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_open_aftersale_pauses_due_settlement_until_staff_resolves_it')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                PayrollEventBarrier.objects.get_or_create(pk=1)
                fixture.setUp()
                fixture.service.commission_rate = 0
                fixture.service.save(update_fields=['commission_rate'])
                order = fixture.new_order()
                fixture.finish(order)
                fixture.login(fixture.boss)
                case = fixture.ok(fixture.client.post(f'/api/orders/orders/{order.pk}/aftersale/', {
                    'reason': '隔离完成单未结算本金申请全退', 'client_request_id': 'original-case-episode',
                }, format='json'))
                fixture.login(fixture.admin)
                quote = fixture.ok(fixture.client.get(f'/api/admin/orders/{order.pk}/refund-preview/'))
                body = {'resolution': '本次原服务订单全额原路退回', 'client_request_id': 'original-case-refund',
                        'plan_token': quote['plan_token'], 'refund_amount': quote['refund_amount'],
                        'coin_units_per_coin': quote.get('coin_units_per_coin', 10)}
                original[store.slug] = (fixture, order, case['id'], body)

        def case_url(case_id):
            return f'/api/admin/aftersales/{case_id}/refund/'

        left_fixture, left_order, left_case, left_body = original[left.slug]
        right_fixture, right_order, right_case, right_body = original[right.slug]
        with store_context(left):
            self.assertTrue(pause_wallet_writes('completed-case-before-refund'))
        paused = left_fixture.client.post(case_url(left_case), left_body, format='json')
        self.assertEqual((paused.status_code, paused.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
        with store_context(left):
            self.assertFalse(left_order.refund_records.exists())
            self.assertEqual(AfterSale.objects.get(pk=left_case).status, 'OPEN')
            self.assertTrue(convert_live_wallets(pause_request_id='completed-case-before-refund')['changed'])
            self.assertTrue(resume_wallet_writes('completed-case-before-refund', expected_coin_units=100))

        with store_context(right):
            right_order.transactions.filter(tx_type='PAY').update(status=Transaction.Status.FAILED)
        unknown_payment = right_fixture.client.post(case_url(right_case), right_body, format='json')
        self.assertEqual((unknown_payment.status_code, unknown_payment.data.get('errorCode')),
                         (409, 'REFUND_RECEIPT_REVIEW'))
        with store_context(right):
            self.assertFalse(right_order.refund_records.exists())
            self.assertEqual(AfterSale.objects.get(pk=right_case).status, 'OPEN')
            right_order.transactions.filter(tx_type='PAY').update(status=Transaction.Status.SUCCESS)
        with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=False):
            result_right = right_fixture.ok(right_fixture.client.post(case_url(right_case), right_body, format='json'))
        self.assertEqual(result_right['status'], 'REFUNDED')
        with store_context(right):
            self.assertTrue(pause_wallet_writes('right-case-after-refund'))
            self.assertTrue(convert_live_wallets(pause_request_id='right-case-after-refund')['changed'])
            self.assertEqual(list(right_order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                             [('PAY', -10000, 10), ('REFUND', 10000, 10)])
        self.assertEqual(right_fixture.ok(right_fixture.client.post(case_url(right_case), right_body, format='json')),
                         result_right)

        result_left = left_fixture.ok(left_fixture.client.post(case_url(left_case), left_body, format='json'))
        self.assertEqual(result_left['status'], 'REFUNDED')
        with store_context(left):
            self.assertTrue(pause_wallet_writes('left-case-after-refund'))
            self.assertEqual(list(left_order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                             [('PAY', -10000, 10), ('REFUND', 100000, 100)])
            sources = DefaultPaymentSource.objects.filter(snapshot__order=left_order)
            self.assertEqual(list(sources.values_list('amount', 'refunded_amount')), [(10000, 10000)])
        self.assertEqual(left_fixture.ok(left_fixture.client.post(case_url(left_case), left_body, format='json')),
                         result_left)
        changed = left_fixture.client.post(case_url(left_case), {**left_body, 'coin_units_per_coin': 100}, format='json')
        self.assertEqual((changed.status_code, changed.data.get('errorCode')), (409, 'REFUND_REQUEST_CONFLICT'))
        wrong_path = left_fixture.client.post(f'/api/admin/orders/{left_order.pk}/refund/',
            {**left_body, 'reason': left_body['resolution']}, format='json')
        self.assertNotEqual(wrong_path.data.get('code'), 0, wrong_path.data)
        with store_context(left):
            refund = left_order.refund_records.get()
            self.assertEqual(AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE, object_id=str(refund.pk)).count(), 1)
            case = AfterSale.objects.get(pk=left_case)
            AfterSale.objects.filter(pk=left_case).update(client_request_id='different-case-episode')
        wrong_episode = left_fixture.client.post(case_url(left_case), left_body, format='json')
        self.assertEqual((wrong_episode.status_code, wrong_episode.data.get('errorCode')), (409, 'REFUND_REQUEST_CONFLICT'))
        with store_context(left):
            AfterSale.objects.filter(pk=left_case).update(client_request_id=case.client_request_id, history=case.history[1:])
        missing_open = left_fixture.client.post(case_url(left_case), left_body, format='json')
        self.assertEqual((missing_open.status_code, missing_open.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'))
        with store_context(left):
            AfterSale.objects.filter(pk=left_case).update(history=case.history)
            Transaction.objects.filter(pk=refund.customer_transaction_id).update(amount=100001)
        damaged = left_fixture.client.post(case_url(left_case), left_body, format='json')
        self.assertEqual((damaged.status_code, damaged.data.get('errorCode')), (409, 'REFUND_RECEIPT_REVIEW'))
        with store_context(left):
            refund.benefit_effects.pop(MARKER)
            refund.save(update_fields=['benefit_effects'])
            Transaction.objects.filter(pk=refund.customer_transaction_id).update(amount=100000)
        wrong_path = left_fixture.client.post(f'/api/admin/orders/{left_order.pk}/refund/',
            {**left_body, 'reason': left_body['resolution']}, format='json')
        self.assertNotEqual(wrong_path.data.get('code'), 0, wrong_path.data)

    def test_signed_main_refund_waits_for_wallet_and_replays_the_original_execution(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from console.models import AdminAuditLog
        from console.payroll_event_barrier import lock_payment_refund_events
        from console.payroll_models import PayrollEventBarrier
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.legacy_negotiation_wallet import EVIDENCE_KEY
        from orders.models import NegotiationExecution, NegotiationProposal
        from stores.db import transaction
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            REQUIRE_ORDER_EVIDENCE_IMAGES=True, REQUIRE_RECHARGE_PROOF=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
            BOSS_FUNDING_SELECTION_ENABLED=True, ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
            PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
            NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
            PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        agreements = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_legacy_signed_partial_refund_posts_in_hundredths_after_wallet_cutover')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                PayrollEventBarrier.objects.get_or_create(pk=1)
                fixture.setUp()
                order, profile, pay, prefix, case_path = fixture.open_legacy_partial_refund_case()
                proposal = fixture.sign_legacy_partial_refund(case_path, prefix,
                    fixture.legacy_partial_refund_body(profile, 20, 120, {}))
                body = {'proposal_id': proposal['id'], 'client_request_id': 'signed-refund-before-cutover'}
                signed = NegotiationProposal.objects.get(pk=proposal['id'])
                agreements[store.slug] = (fixture, order, pay, case_path + 'negotiation-execution/', body, signed)

        left_fixture, left_order, left_pay, left_path, left_body, left_signed = agreements[left.slug]
        right_fixture, right_order, right_pay, right_path, right_body, _ = agreements[right.slug]
        with store_context(left):
            original_balance = Wallet.objects.get(pk=left_pay.wallet_id).balance
            self.assertTrue(pause_wallet_writes('signed-refund-conversion'))
        paused = left_fixture.client.post(left_path, left_body, format='json')
        self.assertEqual((paused.status_code, paused.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
        self.assertEqual(left_fixture.ok(left_fixture.client.get(left_path, left_body))['status'], 'NOT_FOUND')
        with store_context(left):
            self.assertFalse(left_order.refund_records.exists())
            self.assertFalse(NegotiationExecution.objects.filter(proposal=left_signed).exists())
            self.assertFalse(AdminAuditLog.objects.filter(path=left_path, status_code=200).exists())
            self.assertEqual(Wallet.objects.get(pk=left_pay.wallet_id).balance, original_balance)
            self.assertTrue(convert_live_wallets(pause_request_id='signed-refund-conversion')['changed'])
            self.assertTrue(resume_wallet_writes('signed-refund-conversion', expected_coin_units=100))

        right_result = right_fixture.ok(right_fixture.client.post(right_path, right_body, format='json'))
        self.assertEqual((right_result['refund_units'], right_result.get('coin_units_per_coin', 10)), (20, 10))
        with store_context(right):
            self.assertEqual(Wallet.objects.get(pk=right_pay.wallet_id).balance, original_balance + 20)
            self.assertEqual(list(right_order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                             [('PAY', -150, 10), ('REFUND', 20, 10)])
            self.assertTrue(pause_wallet_writes('verify-legacy-signed-refund'))
        self.assertEqual(right_fixture.ok(right_fixture.client.post(right_path, right_body, format='json')), right_result)

        waiting = Event()

        def enter_payroll():
            waiting.set()
            lock_payment_refund_events()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with store_context(left):
                role = left_fixture.admin.admin_membership.roles.first()
                permissions = role.permissions
                with transaction.atomic():
                    lock_payment_refund_events()
                    with patch('console.payroll_event_barrier.lock_payment_refund_events', side_effect=enter_payroll):
                        request = executor.submit(left_fixture.client.post, left_path, left_body, format='json')
                        self.assertTrue(waiting.wait(8))
                        role.permissions = [permission for permission in permissions if permission != 'order:refund']
                        role.save(update_fields=['permissions'])
                revoked = request.result(8)
                self.assertEqual(revoked.status_code, 403, revoked.data)
                self.assertFalse(left_order.refund_records.exists())
                role.permissions = permissions
                role.save(update_fields=['permissions'])

        result = left_fixture.ok(left_fixture.client.post(left_path, left_body, format='json'))
        self.assertEqual((result['refund_units'], result['coin_units_per_coin'], result['wallet_amount'],
                          result['wallet_coin_units_per_coin']), (20, 10, 200, 100))
        with store_context(left):
            self.assertTrue(pause_wallet_writes('verify-signed-refund-while-paused'))
        self.assertEqual(left_fixture.ok(left_fixture.client.post(left_path, left_body, format='json')), result)
        self.assertEqual(left_fixture.ok(left_fixture.client.get(left_path, left_body)), result)
        wrong_key = left_fixture.client.post(left_path, {**left_body, 'client_request_id': 'different-key'}, format='json')
        self.assertEqual(wrong_key.status_code, 400, wrong_key.data)
        extra_fields = left_fixture.client.post(left_path, {**left_body, 'refund_units': 21}, format='json')
        self.assertEqual(extra_fields.status_code, 400, extra_fields.data)
        with store_context(left):
            persisted = NegotiationProposal.objects.get(pk=left_signed.pk)
            self.assertEqual((persisted.terms_hash, persisted.refund_units, persisted.accepted_at),
                             (left_signed.terms_hash, 20, left_signed.accepted_at))
            self.assertEqual(list(left_order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                             [('PAY', -150, 10), ('REFUND', 200, 100)])
            self.assertEqual(left_order.refund_records.count(), 1)
            self.assertEqual(AdminAuditLog.objects.filter(path=left_path, status_code=200).count(), 1)
            self.assertEqual(Wallet.objects.get(pk=left_pay.wallet_id).balance, original_balance * 10 + 200)
            refund = left_order.refund_records.get()
            refund.benefit_effects.pop(EVIDENCE_KEY)
            refund.save(update_fields=['benefit_effects'])
            credit = Transaction.objects.get(pk=result['customer_transaction_id'])
            Transaction.objects.filter(pk=credit.pk).update(amount=20, coin_units_per_coin=10,
                                                            balance_after=credit.balance_before + 20)
        self.assertNotEqual(left_fixture.client.post(left_path, left_body, format='json').data.get('code'), 0)
        self.assertNotEqual(left_fixture.client.get(left_path, left_body).data.get('code'), 0)

    def test_addon_refund_waits_for_wallet_and_replays_the_original_proposal(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from console.models import AdminAuditLog
        from console.payroll_models import PayrollEventBarrier
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.addon_refund_execution import verify_precise_execution
        from orders.models import OrderAddonRefund
        from site_messages.models import AddonRefundNotice
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
            ORDINARY_SERVICE_FUNDING_ENABLED=True, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            ADDON_REFUND_NOTICE_RECOVERY_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True,
            BOSS_FUNDING_SELECTION_ENABLED=False, REQUIRE_ORDER_EVIDENCE_IMAGES=True,
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        proposals = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_precise_addon_refund_keeps_fractional_original_commission')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                PayrollEventBarrier.objects.get_or_create(pk=1)
                self.assertTrue(pause_wallet_writes('addon-refund-original-conversion'))
                self.assertTrue(convert_live_wallets(pause_request_id='addon-refund-original-conversion')['changed'])
                self.assertTrue(resume_wallet_writes('addon-refund-original-conversion', expected_coin_units=100))
                fixture.setUp()
                order, payment, buyer, _, _, _, _ = fixture._buy_precise_addon(
                    addon_price=150 if store == left else 200)
                fixture.login(fixture.admin)
                case_request = 'cutover-addon-refund-case'
                case = fixture.ok(fixture.client.post('/api/admin/aftersales/open-negotiation/', {
                    'order_id': order.pk, 'reason': '隔离同店暂停期间核对加购',
                    'affected_provider_account_ids': [payment.intent.provider_id],
                    'affected_segment_ids': [payment.intent.segment_id], 'addon_payment_id': payment.pk,
                    'client_request_id': case_request,
                }, format='json'))
                path = f'/api/admin/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/'
                proposal = fixture.ok(fixture.client.post(path, {
                    'case_id': case['id'], 'request_id': 'cutover-addon-refund-proposal', 'case_request_id': case_request,
                    'create_only': True, 'amount_raw': 1400, 'coin_units_per_coin': 100,
                    'explanation': '原付款本金按双方确认退回',
                }, format='json'))
                decision = f'/api/orders/orders/{order.pk}/addons/payments/{payment.pk}/refund-proposals/{proposal["id"]}/'
                for user in (fixture.boss, fixture.provider):
                    fixture.login(user)
                    fixture.ok(fixture.client.post(decision, {'accepted': True}, format='json'))
                fixture.login(fixture.admin)
                proposals[store.slug] = (fixture, f'{path}{proposal["id"]}/', proposal['id'], buyer.pk)

        def execute(store):
            fixture, path, _, _ = proposals[store.slug]
            return fixture.client.post(path + 'execute/', {}, format='json')

        with store_context(left):
            self.assertTrue(pause_wallet_writes('addon-refund-execute-stop'))
        paused = execute(left)
        self.assertEqual((paused.status_code, paused.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
        left_fixture, path, proposal_id, buyer_id = proposals[left.slug]
        self.assertFalse(left_fixture.ok(left_fixture.client.get(path + 'execution-receipt/'))['refund_executed'])
        with store_context(left):
            self.assertFalse(OrderAddonRefund.objects.filter(proposal_id=proposal_id).exists())
            self.assertEqual(Wallet.objects.get(pk=buyer_id).balance, 0)

        right_fixture, _, _, _ = proposals[right.slug]
        original_right = right_fixture.ok(execute(right))
        with store_context(right):
            self.assertTrue(pause_wallet_writes('addon-refund-replay-stop'))
        self.assertEqual(right_fixture.ok(execute(right)), original_right)
        with store_context(right):
            role = right_fixture.admin.admin_membership.roles.get()
            permissions = role.permissions
        verified, resume_read = Event(), Event()

        def wait_after_verification(refund):
            result = verify_precise_execution(refund)
            verified.set()
            if not resume_read.wait(10):
                raise TimeoutError('等待店内撤权测试完成')
            return result

        def replay_in_worker():
            try:
                return execute(right)
            finally:
                connections.close_all()

        with patch('orders.addon_refund_execution.verify_precise_execution', side_effect=wait_after_verification):
            with ThreadPoolExecutor(max_workers=1) as worker:
                replay = worker.submit(replay_in_worker)
                try:
                    self.assertTrue(verified.wait(10))
                    with store_context(right):
                        role.permissions = [permission for permission in permissions if permission != 'order:refund']
                        role.save(update_fields=['permissions'])
                finally:
                    resume_read.set()
                self.assertEqual(replay.result(timeout=10).status_code, 403)
        with store_context(right):
            role.permissions = permissions
            role.save(update_fields=['permissions'])
            right_credit = original_right['execution_receipt']['buyer_transaction_id']
            Transaction.objects.filter(pk=right_credit).update(amount=1399)
        self.assertNotEqual(execute(right).status_code, 200)
        with store_context(right):
            Transaction.objects.filter(pk=right_credit).update(amount=1400)
            buyer_id = proposals[right.slug][3]
            buyer = Wallet.objects.get(pk=buyer_id)
            Wallet.objects.filter(pk=buyer_id).update(user_id=None)
        self.assertNotEqual(execute(right).status_code, 200)
        with store_context(right):
            Wallet.objects.filter(pk=buyer_id).update(user_id=buyer.user_id)
        with store_context(left):
            self.assertTrue(resume_wallet_writes('addon-refund-execute-stop', expected_coin_units=100))
        original_left = left_fixture.ok(execute(left))
        self.assertEqual(left_fixture.ok(execute(left)), original_left)

        for store, original in ((left, original_left), (right, original_right)):
            _, _, proposal_id, buyer_id = proposals[store.slug]
            with store_context(store):
                refund = OrderAddonRefund.objects.get(proposal_id=proposal_id)
                credit = refund.buyer_transaction
                self.assertEqual((credit.amount, credit.coin_units_per_coin, Wallet.objects.get(pk=buyer_id).balance),
                                 (1400, 100, 1400))
                self.assertEqual(original['execution_receipt']['buyer_transaction_id'], credit.pk)
                self.assertEqual(list(refund.payment.allocations.order_by('pk').values_list('refunded_amount', 'lot__remaining')),
                                 [(1, 1), (1399, 1399)])
                self.assertEqual(AdminAuditLog.objects.filter(resource='addon-refund', object_id=str(refund.pk)).count(), 1)
                self.assertEqual(AddonRefundNotice.objects.filter(refund=refund, message__isnull=False).count(), 2)

    def test_owner_pending_order_cancellation_waits_and_preserves_original_receipt(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from engagement.models import DefaultPaymentSource
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.grab_round_facts import pool_exists
        from orders.models import Order, OrderGrabPoolOpeningIntent
        from site_messages.models import CustomerCancellationNotice
        from stores.db import transaction
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
            CUSTOMER_CANCEL_NOTICE_RECOVERY_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
            ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
            ORDINARY_SERVICE_FUNDING_ENABLED=True, REQUIRE_RECHARGE_PROOF=True,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        orders = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_order_matures_once_and_all_roles_see_settlement')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                fixture.setUp()
                fixture.ok(fixture.recharge(trade_no='book-owner-cancel-recharge', request_id='book-owner-cancel-recharge'))
                fixture.login(fixture.boss)
                paid = fixture.ok(fixture.client.post('/api/orders/create/', {
                    'service_id': fixture.service.pk, 'support_contact_id': fixture.card.pk, 'dispatch_route': 'PUBLIC',
                    'dispatch_mode': 'BOSS_SELECT', 'client_request_id': 'book-owner-cancel-payment',
                }, format='json'))
                order = Order.objects.get(pk=paid['id'])
                self.assertEqual((order.status, order.payment_status), ('PENDING', 'PAID'))
                self.assertFalse(pool_exists(order.pk))
                self.assertFalse(OrderGrabPoolOpeningIntent.objects.filter(order=order).exists())
                detail = fixture.ok(fixture.client.get(f'/api/orders/orders/{order.pk}/'))
                self.assertTrue(detail['wallet_cancel_receipt_available'])
                with transaction.atomic():
                    OrderGrabPoolOpeningIntent.objects.create(order=order, payment=order.transactions.get(tx_type='PAY'),
                        paid_amount=order.amount)
                    detail = fixture.ok(fixture.client.get(f'/api/orders/orders/{order.pk}/'))
                    self.assertFalse(detail['wallet_cancel_receipt_available'])
                    transaction.set_rollback(True)
                orders[store.slug] = (fixture, order.pk)

        original_body = {'reason': '本次无需服务', 'client_request_id': 'book-owner-cancel-original'}

        def cancel(store, body=None):
            fixture, order_id = orders[store.slug]
            return fixture.client.post(f'/api/orders/orders/{order_id}/cancel/', body or original_body, format='json')

        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-owner-cancel-conversion'))
        paused = cancel(left)
        self.assertEqual((paused.status_code, paused.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
        with store_context(left):
            order = Order.objects.get(pk=orders[left.slug][1])
            self.assertEqual(order.status, 'PENDING')
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=original_body['client_request_id']).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='book-owner-cancel-conversion')['changed'])

        right_fixture, _ = orders[right.slug]
        original_right = right_fixture.ok(cancel(right))
        with store_context(right):
            self.assertTrue(pause_wallet_writes('book-owner-cancel-old-replay'))
            self.assertTrue(convert_live_wallets(pause_request_id='book-owner-cancel-old-replay')['changed'])
        self.assertEqual(right_fixture.ok(cancel(right)), original_right)
        changed = cancel(right, {**original_body, 'reason': '更改原申请原因'})
        self.assertEqual((changed.status_code, changed.data.get('errorCode')), (409, 'REQUEST_ID_CONFLICT'))
        with store_context(right):
            credit_id = original_right['wallet_credit']['transaction_id']
            Transaction.objects.filter(pk=credit_id).update(amount=9999)
        damaged = cancel(right)
        self.assertEqual((damaged.status_code, damaged.data.get('errorCode')), (409, 'FUND_RESULT_UNAVAILABLE'))
        with store_context(right):
            Transaction.objects.filter(pk=credit_id).update(amount=10000)
            source = DefaultPaymentSource.objects.select_related('allocation__lot').get(snapshot__order_id=orders[right.slug][1])
            allocation = source.allocation
            other_lot = PointFundingLot.objects.create(account_id=allocation.lot.account_id,
                source_key='damaged-cancellation-lot', kind=allocation.lot.kind, remaining=0, gift_remaining=0)
            type(allocation).objects.filter(pk=allocation.pk).update(lot=other_lot)
        damaged_sources = cancel(right)
        self.assertEqual((damaged_sources.status_code, damaged_sources.data.get('errorCode')), (409, 'FUND_RESULT_UNAVAILABLE'))
        with store_context(right):
            type(allocation).objects.filter(pk=allocation.pk).update(lot_id=allocation.lot_id)

        with store_context(left):
            self.assertTrue(resume_wallet_writes('book-owner-cancel-conversion', expected_coin_units=100))
        left_fixture, _ = orders[left.slug]
        original_left = left_fixture.ok(cancel(left))
        self.assertEqual(left_fixture.ok(cancel(left)), original_left)
        self.assertEqual((original_right['amount'], original_right.get('coin_units_per_coin', 10),
                          original_left['amount'], original_left['coin_units_per_coin']), (10000, 10, 100000, 100))
        for store, expected_units, returned in ((left, 100, 100000), (right, 10, 10000)):
            _, order_id = orders[store.slug]
            with store_context(store):
                order = Order.objects.get(pk=order_id)
                refund = order.refund_records.get()
                tx = refund.customer_transaction
                self.assertEqual((refund.amount, tx.amount, tx.coin_units_per_coin, tx.wallet.balance),
                                 (10000, returned, expected_units, 210000))
                result = original_left if store == left else original_right
                self.assertEqual(result['wallet_credit'],
                                 {'amount': returned, 'coin_units_per_coin': expected_units, 'transaction_id': tx.pk})
                self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                                 [('PAY', -10000, 10), ('REFUND', returned, expected_units)])
                self.assertEqual(list(DefaultPaymentSource.objects.filter(snapshot__order=order)
                                      .values_list('amount', 'refunded_amount')), [(10000, 10000)])
                self.assertEqual(order.status_logs.filter(action='CANCEL').count(), 1)
                self.assertEqual(CustomerCancellationNotice.objects.filter(order=order, refund=refund, message__isnull=False).count(), 1)
                fee = order.platform_service_fees.get()
                self.assertEqual((fee.payment.coin_units_per_coin, fee.cancellation_refund_id,
                                  fee.original_coin_hundredths, fee.fee_coin_hundredths), (10, refund.pk, 100000, 0))
                self.assertEqual(fee.settled_at, tx.created_at)

    def test_staff_pending_order_cancellation_waits_and_replays_only_with_cancel_permission(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from console.models import AdminAuditLog
        from engagement.models import DefaultPaymentSource
        from engagement.test_real_matured_settlement import MaturedSettlementRealTest
        from orders.customer_wallet_cancellation import ORIGINAL_SOURCES
        from orders.models import Order, OrderGrabPoolOpeningIntent
        from stores.db import transaction
        from stores.models import StoreDomain
        from wallet.book_write_gate import admit_wallet_write, lock_wallet_book_gate
        from wallet.models import IdempotencyKey, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            LEGACY_FORCE_AUTH_COMPAT=False, STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()),
            ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'], LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, BOSS_FUNDING_SELECTION_ENABLED=False,
            ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
            ORDINARY_SERVICE_FUNDING_ENABLED=True, REQUIRE_RECHARGE_PROOF=True,
            KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False))
        orders = {}
        for store, host in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=host, defaults={'store': store, 'active': True})
            fixture = MaturedSettlementRealTest(methodName='test_order_matures_once_and_all_roles_see_settlement')
            fixture.client = APIClient(HTTP_HOST=host)
            self.addCleanup(fixture.doCleanups)
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                fixture.setUp()
                fixture.ok(fixture.recharge(trade_no='staff-cancel-bank', request_id='staff-cancel-recharge'))
                fixture.login(fixture.boss)
                paid = fixture.ok(fixture.client.post('/api/orders/create/', {
                    'service_id': fixture.service.pk, 'support_contact_id': fixture.card.pk, 'dispatch_route': 'PUBLIC',
                    'dispatch_mode': 'BOSS_SELECT', 'client_request_id': 'staff-cancel-payment',
                }, format='json'))
                order = Order.objects.get(pk=paid['id'])
                self.assertEqual((order.status, order.payment_status), ('PENDING', 'PAID'))
                role = fixture.admin.admin_membership.roles.get()
                role.permissions = ['order:cancel', 'order:view']
                role.save(update_fields=['permissions'])
                fixture.login(fixture.admin)
                detail = fixture.ok(fixture.client.get(f'/api/admin/orders/{order.pk}/'))
                self.assertTrue(detail['wallet_cancel_receipt_available'])
                orders[store.slug] = (fixture, order.pk, role)

        payload = {'reason': '经老板确认取消待接单', 'client_request_id': 'book-staff-cancel-original'}

        def cancel(store, body=None):
            fixture, order_id, _ = orders[store.slug]
            return fixture.client.post(f'/api/admin/orders/{order_id}/cancel/', body or payload, format='json')

        with store_context(left):
            self.assertTrue(pause_wallet_writes('book-staff-cancel-conversion'))
        paused = cancel(left)
        self.assertEqual((paused.status_code, paused.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), paused.data)
        with store_context(left):
            order = Order.objects.get(pk=orders[left.slug][1])
            self.assertEqual(order.status, 'PENDING')
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=payload['client_request_id']).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='book-staff-cancel-conversion')['changed'])

        right_fixture, _, right_role = orders[right.slug]
        right_result = right_fixture.ok(cancel(right))
        with store_context(right):
            self.assertTrue(pause_wallet_writes('book-staff-cancel-replay'))
            self.assertTrue(convert_live_wallets(pause_request_id='book-staff-cancel-replay')['changed'])
        self.assertEqual(right_fixture.ok(cancel(right)), right_result)
        self.assertEqual(cancel(right, {**payload, 'reason': '更改原取消说明'}).status_code, 409)
        with store_context(right):
            right_role.permissions = ['order:refund', 'order:view']
            right_role.save(update_fields=['permissions'])
        self.assertEqual(cancel(right).status_code, 403)
        right_order_id = orders[right.slug][1]
        other_action = right_fixture.client.post(f'/api/admin/orders/{right_order_id}/refund/', payload, format='json')
        self.assertEqual(other_action.data.get('errorCode'), 'REFUND_REQUEST_CONFLICT', other_action.data)
        with store_context(right):
            original_refund = Order.objects.get(pk=right_order_id).refund_records.get()
            effects = dict(original_refund.benefit_effects)
            effects.pop(ORIGINAL_SOURCES)
            type(original_refund).objects.filter(pk=original_refund.pk).update(benefit_effects=effects)
        conflicted = right_fixture.client.post(f'/api/admin/orders/{right_order_id}/refund/', payload, format='json')
        self.assertEqual(conflicted.data.get('errorCode'), 'REFUND_REQUEST_CONFLICT', conflicted.data)
        with store_context(right):
            type(original_refund).objects.filter(pk=original_refund.pk).update(benefit_effects=original_refund.benefit_effects)

        with store_context(left):
            self.assertTrue(resume_wallet_writes('book-staff-cancel-conversion', expected_coin_units=100))
        left_fixture, left_order_id, left_role = orders[left.slug]
        with store_context(left):
            order = Order.objects.get(pk=left_order_id)
            opening = OrderGrabPoolOpeningIntent.objects.create(order=order, payment=order.transactions.get(tx_type='PAY'),
                paid_amount=order.amount)
        declined = cancel(left)
        self.assertEqual((declined.status_code, declined.data.get('errorCode')), (409, 'CANCEL_STATE_CHANGED'))
        with store_context(left):
            opening.delete()
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=payload['client_request_id']).exists())
        admission_attempted = Event()

        def before_admission():
            admission_attempted.set()
            return admit_wallet_write()

        def cancel_in_worker():
            try:
                return cancel(left)
            finally:
                connections.close_all()

        with patch('wallet.book_write_gate.admit_wallet_write', side_effect=before_admission):
            with ThreadPoolExecutor(max_workers=1) as worker:
                with store_context(left), transaction.atomic():
                    self.assertEqual(lock_wallet_book_gate(exclusive=True)[0], False)
                    waiting = worker.submit(cancel_in_worker)
                    self.assertTrue(admission_attempted.wait(10))
                    left_role.permissions = ['order:view']
                    left_role.save(update_fields=['permissions'])
                self.assertEqual(waiting.result(timeout=10).status_code, 403)
        with store_context(left):
            self.assertFalse(Order.objects.get(pk=left_order_id).refund_records.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=payload['client_request_id']).exists())
            left_role.permissions = ['order:cancel', 'order:view']
            left_role.save(update_fields=['permissions'])
        left_result = left_fixture.ok(cancel(left))
        self.assertEqual(left_fixture.ok(cancel(left)), left_result)
        self.assertEqual((right_result['amount'], right_result.get('coin_units_per_coin', 10),
                          left_result['amount'], left_result['coin_units_per_coin']), (10000, 10, 100000, 100))
        for store, units, returned in ((left, 100, 100000), (right, 10, 10000)):
            fixture, order_id, _ = orders[store.slug]
            with store_context(store):
                order = Order.objects.get(pk=order_id)
                refund = order.refund_records.get()
                tx = refund.customer_transaction
                self.assertEqual((refund.amount, tx.amount, tx.coin_units_per_coin, tx.wallet.balance),
                                 (10000, returned, units, 210000))
                operator = fixture.accounts[fixture.admin.pk]
                self.assertEqual(refund.operator_account_id, operator.pk)
                self.assertEqual(list(order.status_logs.filter(action='CANCEL').values_list('operator_account_id', flat=True)),
                                 [operator.pk])
                self.assertEqual(DefaultPaymentSource.objects.get(snapshot__order=order).refunded_amount, 10000)
                self.assertEqual(AdminAuditLog.objects.filter(resource='order-cancellation', object_id=str(order_id)).count(), 1)
                fee = order.platform_service_fees.get()
                self.assertEqual((fee.payment.coin_units_per_coin, fee.cancellation_refund_id,
                                  fee.original_coin_hundredths, fee.fee_coin_hundredths), (10, refund.pk, 100000, 0))
                self.assertEqual(fee.settled_at, tx.created_at)
                if units == 100:
                    from orders.platform_service_fee_evidence import accrued_amount

                    with transaction.atomic():
                        Transaction.objects.filter(pk=tx.pk).update(coin_units_per_coin=10, amount=tx.amount // 10,
                            balance_before=tx.balance_before // 10, balance_after=tx.balance_after // 10)
                        self.assertIsNone(accrued_amount(order.platform_service_fees.get()))
                        transaction.set_rollback(True)

    def test_order_quote_during_cutover_reads_one_unit_and_keeps_legacy_wallet_unbound(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event, current_thread
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from engagement.funding_wallet import funding_quote
        from orders.tests.factories import make_console_user, make_service
        from orders.tests.test_gift_lifecycle_mysql import GiftLifecycleMySQLTest
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, _ = self.stores
        host = 'sl.esports.club'
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=[host],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False,
            BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=True,
            PRESTART_SCOPE_SNAPSHOT_ENABLED=True, GRAB_SINGLE_WINDOW_ENABLED=True,
            GRAB_COMMITTED_OPENING_ENABLED=True, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True))
        StoreDomain.objects.update_or_create(hostname=host, defaults={'store': left, 'active': True})
        buyer = GiftLifecycleMySQLTest._store(self, left, host)
        with store_context(left):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            service = make_service(price=150, commission_rate=7)
            user = make_console_user(['wallet:adjust', 'order:dispatch'])
            staff = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = staff
            user.admin_membership.save(update_fields=['account'])
            staff_token, _ = issue_account_tokens(staff)
        operator = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {staff_token}')
        path = '/api/orders/quote/'
        data = {'service_id': service.pk, 'dispatch_mode': 'BOSS_SELECT', 'dispatch_route': 'PUBLIC'}
        wallet_read, continue_reading = Event(), Event()

        def before_funding(wallet, *args, **kwargs):
            if current_thread().name.startswith('order-quote'):
                wallet_read.set()
                if not continue_reading.wait(10):
                    raise TimeoutError('报价余额构成读取等待超时')
            return funding_quote(wallet, *args, **kwargs)

        def fetch_original():
            try:
                return buyer['client'].post(path, data, format='json')
            finally:
                connections.close_all()

        with patch('engagement.funding_wallet.funding_quote', side_effect=before_funding):
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix='order-quote') as worker:
                pending = worker.submit(fetch_original)
                try:
                    self.assertTrue(wallet_read.wait(10))
                    with store_context(left):
                        pause = 'order-quote-wallet-conversion'
                        self.assertTrue(pause_wallet_writes(pause))
                        self.assertTrue(convert_live_wallets(pause_request_id=pause)['changed'])
                        self.assertTrue(resume_wallet_writes(pause, expected_coin_units=100))
                    adjusted = operator.post(f"/api/admin/wallets/{buyer['wallet'].pk}/adjust/", {
                        'amount': 1, 'coin_units_per_coin': 100, 'balance_kind': 'GIFT',
                        'remark': '隔离赠送一百分位', 'client_request_id': 'order-quote-wallet-adjust'}, format='json')
                    self.assertEqual(adjusted.data['code'], 0, adjusted.data)
                finally:
                    continue_reading.set()
                original = pending.result(timeout=10)
        self.assertEqual(original.data['code'], 0, original.data)
        quote = original.data['data']
        self.assertEqual((quote['wallet_balance'], quote['prepaid_balance'], quote['amount'], quote.get('coin_units_per_coin', 10)),
                         (100000, 100000, 150, 10))
        with store_context(left):
            Wallet.objects.filter(pk=buyer['wallet'].pk).update(account=None)
        current = buyer['client'].post(path, data, format='json').data['data']
        self.assertEqual((current['wallet_balance'], current['prepaid_balance'], current['gift_balance'],
                          current['amount'], current['coin_units_per_coin']), (1000001, 1000000, 1, 1500, 100))
        dispatch = operator.get('/api/admin/orders/dispatch-quote/', {'service_id': service.pk, 'customer_id': buyer['boss'].pk})
        self.assertEqual(dispatch.data['code'], 0, dispatch.data)
        staff_quote = dispatch.data['data']
        self.assertEqual((staff_quote['amount'], staff_quote['prepaid_balance'], staff_quote['coin_units_per_coin']),
                         (1500, 1000000, 100))
        with store_context(left):
            self.assertIsNone(Wallet.objects.get(pk=buyer['wallet'].pk).account_id)
            unknown = ClubAccount.objects.create_account(username='order-quote-no-wallet', account_type='BOSS')
            token, _ = issue_account_tokens(unknown)
        missing_client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')
        for response in (missing_client.post(path, data, format='json'), operator.get('/api/admin/orders/dispatch-quote/',
                            {'service_id': service.pk, 'customer_id': unknown.pk})):
            self.assertEqual((response.status_code, response.data.get('errorCode')), (503, 'WALLET_BOOK_READ_UNAVAILABLE'))
        with store_context(left):
            self.assertFalse(Wallet.objects.filter(account=unknown).exists())

    def test_wallet_read_keeps_balance_batches_and_transactions_in_one_snapshot(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.tests.factories import make_console_user, make_user
        from stores.models import StoreDomain
        from wallet.models import WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
        from wallet.views import _wallet_overview

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False))
        owners = {}
        for store, hostname in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            self.seed(store)
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                token, _ = issue_account_tokens(Wallet.objects.get(pk=61001).account)
            owners[store.slug] = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {token}')
        with store_context(left):
            user = make_console_user(['wallet:adjust'])
            staff = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = staff
            user.admin_membership.save(update_fields=['account'])
            staff_token, _ = issue_account_tokens(staff)
        operator = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {staff_token}')
        adjustment = '/api/admin/wallets/61001/adjust/'
        previous = operator.post(adjustment, {'amount': 1, 'coin_units_per_coin': 10, 'balance_kind': 'PREPAID',
            'remark': '切换前的原流水', 'client_request_id': 'wallet-read-before-cutover'}, format='json')
        self.assertEqual(previous.data['code'], 0, previous.data)

        history_path = '/api/wallet/transactions/'
        wallet_read, continue_reading = Event(), Event()

        def wait_before_parts(wallet, *args, **kwargs):
            if wallet._state.db == left.database_alias:
                wallet_read.set()
                if not continue_reading.wait(10):
                    raise TimeoutError('余额构成读取等待超时')
            return _wallet_overview(wallet, *args, **kwargs)

        def read_original():
            try:
                return owners[left.slug].get(history_path)
            finally:
                connections.close_all()

        with patch('wallet.views._wallet_overview', side_effect=wait_before_parts), ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(read_original)
            try:
                self.assertTrue(wallet_read.wait(10))
                unrelated = owners[right.slug].get('/api/wallet/info/')
                self.assertEqual((unrelated.data['data']['balance'], unrelated.data['data']['coin_units_per_coin']), (79, 10))
                with store_context(left):
                    self.assertTrue(pause_wallet_writes('isolation-wallet-read-cutover'))
                    self.assertTrue(convert_live_wallets(pause_request_id='isolation-wallet-read-cutover')['changed'])
                    self.assertTrue(resume_wallet_writes('isolation-wallet-read-cutover', expected_coin_units=100))
                adjusted = operator.post(adjustment, {'amount': 1, 'coin_units_per_coin': 100, 'balance_kind': 'GIFT',
                    'remark': '切换后精确到百分位', 'client_request_id': 'wallet-read-after-cutover'}, format='json')
                self.assertEqual(adjusted.data['code'], 0, adjusted.data)
            finally:
                continue_reading.set()
            original = pending.result(timeout=10)
        data = original.data['data']
        self.assertEqual((data['balance'], data['prepaid_balance'], data['gift_balance'],
                          data['coin_units_per_coin'], data['total']), (80, 77, 3, 10, 1))
        self.assertEqual([(row['amount'], row['coin_units_per_coin']) for row in data['transactions']], [(1, 10)])
        current = owners[left.slug].get(history_path).data['data']
        self.assertEqual((current['balance'], current['prepaid_balance'], current['gift_balance'],
                          current['coin_units_per_coin'], current['total']), (801, 770, 31, 100, 2))
        self.assertEqual([(row['amount'], row['coin_units_per_coin']) for row in current['transactions']], [(1, 100), (1, 10)])

        with store_context(left):
            unknown = ClubAccount.objects.create_account(username='wallet-read-without-a-book', account_type='BOSS')
            unknown_token, _ = issue_account_tokens(unknown)
            provider_token, _ = issue_account_tokens(Wallet.objects.get(pk=61002).account)
            legacy_user = make_user()
            mapped = get_or_create_account_for_legacy_user(legacy_user)
            mapped_token, _ = issue_account_tokens(mapped)
            Wallet.objects.filter(user=legacy_user).update(balance=301)
            PointFundingLot.objects.create(account=mapped, source_key='wallet-read-mapped-principal',
                kind=PointFundingLot.Kind.PREPAID, remaining=200, coin_units_per_coin=100)
            PointFundingLot.objects.create(account=mapped, source_key='wallet-read-mapped-gift',
                kind=PointFundingLot.Kind.GIFT, remaining=101, coin_units_per_coin=100)
        for path in ('/api/wallet/info/', history_path):
            missing = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {unknown_token}').get(path)
            self.assertEqual((missing.status_code, missing.data.get('errorCode')), (503, 'WALLET_BOOK_READ_UNAVAILABLE'))
        legacy = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {mapped_token}').get('/api/wallet/info/')
        self.assertEqual((legacy.data['data']['prepaid_balance'], legacy.data['data']['gift_balance']), (200, 101))
        provider = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {provider_token}').get('/api/wallet/info/')
        self.assertEqual((provider.data['data']['balance'], provider.data['data']['frozen_amount'],
                          provider.data['data']['coin_units_per_coin']), (1999, 1111, 100))
        with store_context(left):
            self.assertFalse(Wallet.objects.filter(account=unknown).exists())
            self.assertIsNone(Wallet.objects.get(user=legacy_user).account_id)

    def test_admin_funds_and_provider_benefits_keep_their_original_snapshot_during_cutover(self):
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        from threading import Event, current_thread
        from unittest.mock import patch

        from django.db import InterfaceError
        from django.db.models.query import QuerySet
        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.subsidies import subsidy_funds
        from orders.tests.factories import make_console_user, make_provider
        from stores.models import StoreDomain
        from wallet.models import DisposeRecord, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, WALLET_HUNDREDTHS_API_ENABLED=True,
            VIP_SAFE_BOX_SUBSIDY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False,
            LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory())))
        funds_path = '/api/admin/wallets/platform-funds/'
        benefits_path = '/api/wallet/provider-benefits/'
        staff, providers, profiles, wallets = {}, {}, {}, {}
        for store, hostname in zip(self.stores, ('sl.esports.club', 'xa.esports.club'), strict=True):
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                user = make_console_user(['wallet:view', 'wallet:adjust', 'transaction:view', 'dispose:view',
                                          'escort:view', 'escort:dispose', 'escort:deposit_topup'])
                account = get_or_create_account_for_legacy_user(user)
                user.admin_membership.account = account
                user.admin_membership.save(update_fields=['account'])
                operator_token, _ = issue_account_tokens(account)
                provider_user = make_provider(pk=62001, deposit_mode='CASH', deposit_paid=0)
                provider = get_or_create_account_for_legacy_user(provider_user)
                profile = provider_user.escort_profile
                profile.account = provider
                profile.save(update_fields=['account'])
                profiles[store.slug] = profile
                provider_token, _ = issue_account_tokens(provider)
            staff[store.slug] = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {operator_token}')
            providers[store.slug] = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {provider_token}')

        def ok(response):
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data['code'], 0, response.data)
            return response.data['data']

        old_topup = {'amount': 200, 'coin_units_per_coin': 10, 'reference': 'isolated-platform-funds-before',
                     'client_request_id': 'isolated-platform-funds-before'}
        old_reward = {'amount': 20, 'coin_units_per_coin': 10, 'dispose_type': 'REWARD', 'reason': '切换前奖罚快照',
                      'client_request_id': 'isolated-dispose-before'}
        for store in self.stores:
            operator = staff[store.slug]
            ok(operator.post('/api/admin/wallets/platform-topup/', old_topup, format='json'))
            profile = profiles[store.slug]
            ok(operator.post(f'/api/admin/escorts/{profile.pk}/dispose/', old_reward, format='json'))
            with store_context(store):
                wallets[store.slug] = Wallet.objects.get(user_id=profile.user_id).pk

        funds_observed, benefits_observed, continue_reads = Event(), Event(), Event()
        page_observed = {Wallet: Event(), Transaction: Event()}
        original_count = QuerySet.count
        original_aggregate = QuerySet.aggregate
        wallet_id = wallets[left.slug]
        wallet_list = '/api/admin/wallets/'
        ledger_list = '/api/admin/transactions/'
        wallet_query = {'account_type': 'PROVIDER'}
        ledger_query = {'wallet_id': wallet_id, 'tx_type': 'REWARD'}

        def after_funds_balance(wallet):
            if current_thread().name.startswith('wallet-snapshot'):
                funds_observed.set()
                if not continue_reads.wait(15):
                    raise TimeoutError('平台资金快照测试等待超时')
            return subsidy_funds(wallet)

        def after_benefits_totals(queryset, *args, **kwargs):
            totals = original_aggregate(queryset, *args, **kwargs)
            if queryset.model is DisposeRecord and current_thread().name.startswith('wallet-snapshot'):
                benefits_observed.set()
                if not continue_reads.wait(15):
                    raise TimeoutError('奖罚快照测试等待超时')
            return totals

        def after_page_count(queryset):
            count = original_count(queryset)
            if queryset.model in page_observed and current_thread().name.startswith('wallet-snapshot'):
                page_observed[queryset.model].set()
                if not continue_reads.wait(15):
                    raise TimeoutError('钱包或流水分页快照测试等待超时')
            return count

        def read(client, path, query=None):
            try:
                return APIClient(**client.defaults).get(path, query)
            finally:
                connections.close_all()

        with (patch('orders.subsidies.subsidy_funds', side_effect=after_funds_balance),
              patch.object(QuerySet, 'aggregate', autospec=True, side_effect=after_benefits_totals),
              patch.object(QuerySet, 'count', autospec=True, side_effect=after_page_count),
              ThreadPoolExecutor(max_workers=4, thread_name_prefix='wallet-snapshot') as workers):
            left_staff = staff[left.slug]
            old_funds = workers.submit(read, left_staff, funds_path)
            old_benefits = workers.submit(read, providers[left.slug], benefits_path)
            old_wallets = workers.submit(read, left_staff, wallet_list, wallet_query)
            old_ledger = workers.submit(read, left_staff, ledger_list, ledger_query)
            try:
                self.assertTrue(funds_observed.wait(10))
                self.assertTrue(benefits_observed.wait(10))
                for event in page_observed.values():
                    self.assertTrue(event.wait(10))
                with store_context(left):
                    switch = 'admin-funds-provider-benefits-cutover'
                    self.assertTrue(pause_wallet_writes(switch))
                    self.assertTrue(convert_live_wallets(pause_request_id=switch)['changed'])
                    self.assertTrue(resume_wallet_writes(switch, expected_coin_units=100))
                profile = profiles[left.slug]
                ok(left_staff.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                    'amount': 40, 'reference': 'isolated-snapshot-cash-deposit', 'reason': '切换后实缴押金',
                    'client_request_id': 'isolated-snapshot-cash-deposit',
                }, format='json'))
                ok(left_staff.post(f'/api/admin/escorts/{profile.pk}/dispose/', {
                    **old_reward, 'amount': 7, 'coin_units_per_coin': 100, 'client_request_id': 'isolated-dispose-after',
                }, format='json'))
            finally:
                continue_reads.set()
            before_funds = ok(old_funds.result(timeout=10))
            before_benefits = ok(old_benefits.result(timeout=10))
            before_wallets = ok(old_wallets.result(timeout=10))
            before_ledger = ok(old_ledger.result(timeout=10))

        def ledger_rows(page):
            return [(row['amount'], row['coin_units_per_coin'], row['balance_after']) for row in page['list']]

        self.assertEqual([(row['id'], row['balance'], row['coin_units_per_coin']) for row in before_wallets['list']],
                         [(wallet_id, 20, 10)])
        self.assertEqual((before_ledger['total'], ledger_rows(before_ledger)), (1, [(20, 10, 20)]))
        current_wallet = ok(left_staff.get(f'{wallet_list}{wallet_id}/', wallet_query))
        self.assertEqual((current_wallet['balance'], current_wallet['coin_units_per_coin']), (207, 100))
        current_ledger = ok(left_staff.get(ledger_list, ledger_query))
        self.assertEqual((current_ledger['total'], ledger_rows(current_ledger)), (2, [(7, 100, 207), (20, 10, 20)]))
        historic_tx = current_ledger['list'][-1]['id']
        historic_entry = ok(left_staff.get(f'{ledger_list}{historic_tx}/'))
        self.assertEqual((historic_entry['amount'], historic_entry['coin_units_per_coin']), (20, 10))
        disposes = ok(left_staff.get('/api/admin/dispose-records/'))
        self.assertEqual([(row['amount'], row.get('coin_units_per_coin', 10)) for row in disposes['list']],
                         [(7, 100), (20, 10)])
        for old in (before_funds, ok(staff[right.slug].get(funds_path))):
            self.assertEqual((old['balance'], old['deposits'], old['available'], old.get('coin_units_per_coin', 10)),
                             (200, 0, 200, 10))
        for old in (before_benefits, ok(providers[right.slug].get(benefits_path))):
            self.assertEqual((old['summary']['total_reward'], old['summary'].get('dispose_coin_units_per_coin', 10),
                              old['pagination']['dispose']['total']), (20, 10, 1))
            self.assertEqual([(r['amount'], r.get('coin_units_per_coin', 10)) for r in old['dispose_records']], [(20, 10)])
        current_funds = ok(left_staff.get(funds_path))
        self.assertEqual((current_funds['balance'], current_funds['deposits'], current_funds['available'],
                          current_funds['coin_units_per_coin']), (2400, 400, 2000, 100))
        current_benefits = ok(providers[left.slug].get(benefits_path))
        self.assertEqual((current_benefits['summary']['total_reward'],
                          current_benefits['summary']['dispose_coin_units_per_coin'],
                          current_benefits['pagination']['dispose']['total']), (207, 100, 2))
        self.assertEqual([(r['amount'], r.get('coin_units_per_coin', 10))
                          for r in current_benefits['dispose_records']], [(7, 100), (20, 10)])
        self.assertEqual(providers[left.slug].get(funds_path).status_code, 403)
        with store_context(right):
            right_wallet_id = wallets[right.slug]
            Wallet.objects.filter(pk=right_wallet_id).update(account=None)
        legacy_wallet = ok(staff[right.slug].get(f'{wallet_list}{right_wallet_id}/', wallet_query))
        self.assertEqual((legacy_wallet['account_id'], legacy_wallet['balance'], legacy_wallet['coin_units_per_coin']),
                         (None, 20, 10))
        with store_context(right):
            self.assertIsNone(Wallet.objects.get(pk=right_wallet_id).account_id)
        with override_settings(PLATFORM_SYSTEM_USERNAME='isolated-missing-platform-wallet'):
            for store, expected_unit in ((left, 100), (right, 10)):
                unknown = ok(staff[store.slug].get(funds_path))
                self.assertEqual((unknown['funds_status'], unknown['wallet_id'], unknown['available'],
                                  unknown['coin_units_per_coin']), ('NOT_INITIALIZED', None, None, expected_unit))
                with store_context(store):
                    self.assertFalse(Wallet.objects.filter(user__username='isolated-missing-platform-wallet').exists())
        with patch('wallet.book_snapshot.read_wallet_book', side_effect=InterfaceError('隔离测试连接不可用')):
            for response in (left_staff.get(funds_path), left_staff.get(ledger_list, ledger_query),
                             left_staff.get(f'{wallet_list}{wallet_id}/', wallet_query),
                             providers[left.slug].get(benefits_path)):
                self.assertEqual((response.status_code, response.data.get('errorCode')),
                                 (503, 'WALLET_BOOK_READ_UNAVAILABLE'))
            self.assertEqual(left_staff.get(benefits_path).data['code'], 403)
            with override_settings(VIP_SAFE_BOX_SUBSIDY_ENABLED=False):
                self.assertEqual(ok(left_staff.get(funds_path)), {'enabled': False})

    def test_provider_wallet_reads_preserve_units_and_do_not_bind_legacy_wallet(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.tests.factories import make_provider
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, SystemConfig, WALLET_COIN_UNITS_KEY, WalletBookWriteGate

        left, _ = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False))
        StoreDomain.objects.update_or_create(hostname='sl.esports.club', defaults={'store': left, 'active': True})
        with store_context(left):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            for key, value in ((WALLET_COIN_UNITS_KEY, '100'), ('withdraw_tax_rate', '0')):
                SystemConfig.objects.update_or_create(key=key, defaults={'value': value})
            user = make_provider(deposit_mode='CASH', deposit_paid=25, deposit_paid_tail_hundredths=7)
            provider = get_or_create_account_for_legacy_user(user)
            profile = user.escort_profile
            profile.account = provider
            profile.save(update_fields=['account'])
            wallet = Wallet.objects.get(user=user)
            self.assertEqual((wallet.account_id, wallet.coin_units_per_coin), (None, 100))
            Wallet.objects.filter(pk=wallet.pk).update(balance=12000)
            Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.INCOME,
                amount=20, coin_units_per_coin=10, balance_before=0, balance_after=20)
            Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.INCOME,
                amount=1, coin_units_per_coin=100, balance_before=200, balance_after=201)
            token, _ = issue_account_tokens(provider)
            uninitialized = ClubAccount.objects.create_account(username='wallet-provider-without-book', account_type='PROVIDER')
            uninitialized_token, _ = issue_account_tokens(uninitialized)
        client = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {token}')
        income = client.get('/api/wallet/income/')
        self.assertEqual(income.data['code'], 0, income.data)
        self.assertEqual((income.data['data']['total_income'], income.data['data']['coin_units_per_coin']), (201, 100))
        self.assertEqual([(row['amount'], row['coin_units_per_coin']) for row in income.data['data']['transactions']],
                         [(1, 100), (20, 10)])
        quote = client.get('/api/wallet/withdraw/', {'amount': 10009, 'coin_units_per_coin': 100})
        self.assertEqual(quote.data['code'], 0, quote.data)
        self.assertEqual((quote.data['data']['payout_fen'], quote.data['data']['retained_hundredths']), (1000, 9))
        deposit = client.get('/api/wallet/deposit/')
        self.assertEqual(deposit.data['code'], 0, deposit.data)
        data = deposit.data['data']
        self.assertEqual((data['deposit_paid'], data['coin_units_per_coin'], data['balance']), (257, 100, 12000))
        self.assertFalse(data['wallet_deposit_allowed'])
        self.assertEqual(data['refund_eligibility']['deposit_paid'], 257)
        forbidden_payment = client.post('/api/wallet/deposit/', {
            'amount': 1, 'client_request_id': 'wallet-direct-cash-after-cutover',
        }, format='json')
        self.assertEqual((forbidden_payment.status_code, forbidden_payment.data.get('errorCode')),
                         (409, 'CASH_DEPOSIT_OFFLINE_REQUIRED'), forbidden_payment.data)
        missing = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {uninitialized_token}')
        for path in ('/api/wallet/income/', '/api/wallet/withdraw/'):
            response = missing.get(path)
            self.assertEqual((response.status_code, response.data.get('errorCode')), (503, 'WALLET_BOOK_READ_UNAVAILABLE'))
        with store_context(left):
            wallet.refresh_from_db()
            self.assertIsNone(wallet.account_id)
            self.assertEqual(wallet.balance, 12000)
            self.assertFalse(IdempotencyKey.objects.filter(request_id='wallet-direct-cash-after-cutover').exists())
            self.assertFalse(Wallet.objects.filter(account=uninitialized).exists())

    def test_withdrawal_submission_waits_for_resume_and_keeps_the_original_receipt(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.tokens import issue_account_tokens
        from stores.models import StoreDomain
        from wallet.models import IdempotencyKey, SystemConfig, WalletBookWriteGate
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False, LEGACY_FORCE_AUTH_COMPAT=False))
        providers = {}
        for store, hostname in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                account = ClubAccount.objects.create_account(username='gate-withdrawal-owner', account_type='PROVIDER')
                Wallet.objects.create(pk=61001, account=account, balance=1200)
                for key, value in (('min_withdraw_amount', '0'), ('withdraw_tax_rate', '0'), ('withdraw_balance_threshold', '0')):
                    SystemConfig.objects.update_or_create(key=key, defaults={'value': value})
                token, _ = issue_account_tokens(account)
            providers[store.slug] = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {token}')

        path = '/api/wallet/withdraw/'
        requested = {'amount': 1000, 'coin_units_per_coin': 10, 'payee_method': 'WECHAT', 'payee_account': 'isolated-only',
                     'payee_name': '隔离核对收款人', 'client_request_id': 'isolated-wallet-gate-withdrawal'}
        with store_context(left):
            self.assertTrue(pause_wallet_writes('withdrawal-before-switch'))
        blocked = providers[left.slug].post(path, requested, format='json')
        self.assertEqual((blocked.status_code, blocked.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        other = providers[right.slug].post(path, requested, format='json')
        self.assertEqual(other.data['code'], 0, other.data)
        with store_context(left):
            self.assertFalse(IdempotencyKey.objects.filter(request_id=requested['client_request_id']).exists())
            self.assertFalse(WithdrawRequest.objects.exists())
            self.assertEqual(Wallet.objects.get(pk=61001).frozen_amount, 0)
            self.assertTrue(convert_live_wallets(pause_request_id='withdrawal-before-switch')['changed'])
            self.assertTrue(resume_wallet_writes('withdrawal-before-switch', expected_coin_units=100))

        stale = providers[left.slug].post(path, requested, format='json')
        self.assertEqual(stale.data['errorCode'], 'WITHDRAW_QUOTE_CHANGED', stale.data)
        quote = providers[left.slug].get(path, {'amount': 10009, 'coin_units_per_coin': 100}).data['data']
        native = {**requested, 'amount': 10009, 'coin_units_per_coin': 100,
                  'expected_payout_fen': 1000, 'expected_retained_hundredths': 9,
                  'expected_config_version': quote['config_version']}
        result = providers[left.slug].post(path, native, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('withdrawal-after-switch'))
        original = providers[left.slug].post(path, native, format='json')
        self.assertEqual(original.data['errorCode'], 'FUND_ALREADY_PROCESSED', original.data)
        self.assertEqual(original.data['fundResult']['data'], result.data['data'])
        with store_context(left):
            row = WithdrawRequest.objects.get()
            wallet = Wallet.objects.get(pk=61001)
            self.assertEqual((row.amount, row.coin_units_per_coin, row.payout_fen, row.retained_hundredths), (10009, 100, 1000, 9))
            self.assertEqual((wallet.balance, wallet.frozen_amount), (1991, 10009))
            self.assertEqual(list(wallet.transactions.values_list('amount', 'coin_units_per_coin')), [(-10009, 100)])
            self.assertTrue(self.audit(left)['balances_verified'])
            self.assertTrue(resume_wallet_writes('withdrawal-after-switch', expected_coin_units=100))
        with store_context(right):
            self.assertEqual(Wallet.objects.values_list('balance', 'frozen_amount', 'coin_units_per_coin')
                             .get(pk=61001), (200, 1000, 10))

    def test_store_withdrawal_review_defers_new_changes_and_replays_original_release(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.tests.factories import make_console_user
        from stores.models import StoreDomain
        from wallet.models import SystemConfig, WalletBookWriteGate, WithdrawalRelease
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, _ = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club'],
            LICENSE_ACCOUNT_ADMISSION_ENABLED=False))
        StoreDomain.objects.update_or_create(hostname='sl.esports.club', defaults={'store': left, 'active': True})
        with store_context(left):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            account = ClubAccount.objects.create_account(username='store-review-wallet-owner', account_type='PROVIDER')
            wallet = Wallet.objects.create(account=account, balance=10000)
            token, _ = issue_account_tokens(account)
            user = make_console_user(['withdraw:view', 'withdraw:audit'])
            staff = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = staff
            user.admin_membership.save(update_fields=['account'])
            staff_token, _ = issue_account_tokens(staff)
            for key, value in (('min_withdraw_amount', '0'), ('withdraw_tax_rate', '0'), ('withdraw_balance_threshold', '0')):
                SystemConfig.objects.update_or_create(key=key, defaults={'value': value})
        owner = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {token}')
        reviewer = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {staff_token}')

        def claim(key):
            posted = owner.post('/api/wallet/withdraw/', {'amount': 1000, 'payee_method': 'WECHAT',
                'payee_account': 'isolated-only', 'payee_name': '核对收款人', 'client_request_id': key}, format='json')
            self.assertEqual(posted.data['code'], 0, posted.data)
            pk = posted.data['data']['request']['id']
            base = f'/api/admin/withdrawals/{pk}/'
            claimed = reviewer.post(base + 'claim/', {}, format='json')
            self.assertEqual(claimed.data['code'], 0, claimed.data)
            return pk, base, {'expected_claimed_at': claimed.data['data']['claimed_at']}

        initial_id, initial_path, initial = claim('isolated-book-store-initial')
        rejected_id, rejected_path, rejection = claim('isolated-book-store-rejected')
        pending_id, pending_path, pending = claim('isolated-book-store-pending')
        reason = '隔离店内核对原提现'
        self.assertEqual(reviewer.post(initial_path + 'approve/', initial, format='json').data['code'], 0)
        rejection = {**rejection, 'audit_remark': reason}
        self.assertEqual(reviewer.post(rejected_path + 'reject/', rejection, format='json').data['code'], 0)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('withdrawal-store-review-pause'))
        pending_rejection = {**pending, 'audit_remark': reason}
        for action, body in (('approve', pending), ('reject', pending_rejection)):
            stopped = reviewer.post(f'{pending_path}{action}/', body, format='json')
            self.assertEqual((stopped.status_code, stopped.data.get('errorCode')), (503, 'WALLET_BOOK_WRITE_PAUSED'), stopped.data)
        self.assertEqual(reviewer.post(initial_path + 'approve/', initial, format='json').data['code'], 0)
        self.assertEqual(reviewer.post(rejected_path + 'reject/', rejection, format='json').data['code'], 0)
        from stores.db import transaction

        with store_context(left), transaction.atomic():
            debit_id = WithdrawRequest.objects.get(pk=initial_id).transaction_id
            Transaction.objects.filter(pk=debit_id).update(status='FAILED')
            self.assertEqual(reviewer.post(initial_path + 'approve/', initial, format='json').status_code, 409)
            WithdrawalRelease.objects.filter(withdrawal_id=rejected_id).update(actor_kind='PLATFORM', actor_account=None,
                platform_actor_id='11111111-1111-1111-1111-111111111111')
            self.assertNotEqual(reviewer.post(rejected_path + 'reject/', rejection, format='json').data['code'], 0)
            transaction.set_rollback(True)
        with store_context(left):
            self.assertFalse(WithdrawalRelease.objects.filter(withdrawal_id=pending_id).exists())
            self.assertTrue(convert_live_wallets(pause_request_id='withdrawal-store-review-pause')['changed'])
            self.assertTrue(resume_wallet_writes('withdrawal-store-review-pause', expected_coin_units=100))
        completed = reviewer.post(pending_path + 'reject/', pending_rejection, format='json')
        self.assertEqual(completed.data['code'], 0, completed.data)
        with store_context(left):
            release = WithdrawalRelease.objects.get(withdrawal_id=pending_id)
            self.assertEqual((release.amount, release.coin_units_per_coin,
                              release.original_transaction.amount, release.original_transaction.coin_units_per_coin),
                             (10000, 100, -1000, 10))
            self.assertEqual(Wallet.objects.values_list('balance', 'frozen_amount').get(pk=wallet.pk), (90000, 10000))
            self.assertTrue(self.audit(left)['balances_verified'])

    def test_platform_withdrawal_pause_protects_payout_and_recovers_original_tail(self):
        from tempfile import TemporaryDirectory

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.tests.factories import make_console_user
        from stores.db import transaction
        from stores.models import PlatformAccount, PlatformRoleGrant, PlatformWithdrawalAuditReceipt, StoreDomain
        from stores.platform_auth import issue_tokens
        from wallet.models import SystemConfig, WalletBookWriteGate, WithdrawalPlatformEvent, get_platform_wallet
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'admin.esports.club'],
            LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False))
        StoreDomain.objects.update_or_create(hostname='sl.esports.club', defaults={'store': left, 'active': True})
        finance = PlatformAccount(username='isolated-gate-finance', phone='13800001111', is_phone_verified=True)
        finance.set_password('test-only-password')
        finance.save()
        grant = PlatformRoleGrant.objects.create(account=finance, role='FINANCE', scope_slug=left.slug)
        PlatformRoleGrant.objects.create(account=finance, role='ORDER_VIEWER', scope_slug=right.slug)
        finance_token, _ = issue_tokens(finance, 'SMS', finance.phone)
        with store_context(left):
            WalletBookWriteGate.objects.get_or_create(pk=1)
            account = ClubAccount.objects.create_account(username='payout-gate-wallet-owner', account_type='PROVIDER')
            wallet = Wallet.objects.create(account=account, balance=15000)
            token, _ = issue_account_tokens(account)
            user = make_console_user(['withdraw:view', 'withdraw:audit'])
            staff = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = staff
            user.admin_membership.save(update_fields=['account'])
            staff_token, _ = issue_account_tokens(staff)
            for key, value in (('min_withdraw_amount', '0'), ('withdraw_tax_rate', '5'), ('withdraw_balance_threshold', '0')):
                SystemConfig.objects.update_or_create(key=key, defaults={'value': value})
            self.assertTrue(pause_wallet_writes('isolated-payout-book-switch'))
            self.assertTrue(convert_live_wallets(pause_request_id='isolated-payout-book-switch')['changed'])
            self.assertTrue(resume_wallet_writes('isolated-payout-book-switch', expected_coin_units=100))
        owner = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {token}')
        reviewer = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {staff_token}')
        payer = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION=f'Bearer {finance_token}')
        endpoint = '/api/wallet/withdraw/'
        quote = owner.get(endpoint, {'amount': 105273, 'coin_units_per_coin': 100}).data['data']
        request = owner.post(endpoint, {'amount': 105273, 'coin_units_per_coin': 100,
            'expected_config_version': quote['config_version'],
            'payee_method': 'WECHAT', 'payee_account': 'isolated-only', 'payee_name': '隔离实付核对',
            'client_request_id': 'isolated-payout-application'}, format='json')
        self.assertEqual(request.data['code'], 0, request.data)
        pk = request.data['data']['request']['id']
        review_path = f'/api/admin/withdrawals/{pk}/'
        claim = reviewer.post(review_path + 'claim/', {}, format='json')
        self.assertEqual(claim.data['code'], 0, claim.data)
        reviewed = reviewer.post(review_path + 'approve/', {'expected_claimed_at': claim.data['data']['claimed_at']}, format='json')
        self.assertEqual(reviewed.data['code'], 0, reviewed.data)
        action_path = f'/api/admin/platform/withdrawals/{left.slug}/{pk}/'
        approve = {'client_request_id': 'isolated-payout-final-review'}
        with store_context(left):
            self.assertTrue(pause_wallet_writes('isolated-payout-final-review-pause'))
        paused_approve = payer.post(action_path + 'approve', approve, format='json')
        self.assertEqual((paused_approve.status_code, paused_approve.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), paused_approve.data)
        with store_context(left):
            self.assertFalse(WithdrawalPlatformEvent.objects.exists())
            self.assertTrue(resume_wallet_writes('isolated-payout-final-review-pause', expected_coin_units=100))
        approved = payer.post(action_path + 'approve', approve, format='json')
        self.assertEqual(approved.data['code'], 0, approved.data)
        paid_body = {'client_request_id': 'isolated-payout-cash-receipt', 'paid_amount_fen': 10000,
                     'payout_reference': 'isolated-receipt-paid', 'paid_at': timezone.now().isoformat()}
        with store_context(left):
            self.assertTrue(pause_wallet_writes('isolated-payout-commit-pause'))
        restored = payer.post(action_path + 'approve', approve, format='json')
        self.assertEqual((restored.data['code'], restored.data['data']['replayed']), (0, True))
        paused_paid = payer.post(action_path + 'paid', paid_body, format='json')
        self.assertEqual((paused_paid.status_code, paused_paid.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), paused_paid.data)
        with store_context(left):
            self.assertEqual(Wallet.objects.get(pk=wallet.pk).frozen_amount, 105273)
            self.assertEqual(WithdrawalPlatformEvent.objects.count(), 1)
            self.assertTrue(resume_wallet_writes('isolated-payout-commit-pause', expected_coin_units=100))
        paid = payer.post(action_path + 'paid', paid_body, format='json')
        self.assertEqual(paid.data['code'], 0, paid.data)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('isolated-payout-replay-pause'))
            row = WithdrawRequest.objects.get(pk=pk)
            wallet.refresh_from_db()
            shop = get_platform_wallet()
            self.assertEqual((row.tail_return_transaction.amount, row.tail_return_transaction.coin_units_per_coin,
                              wallet.balance, wallet.frozen_amount, shop.balance), (9, 100, 44736, 0, 5264))
        replay = payer.post(action_path + 'paid', paid_body, format='json')
        self.assertEqual((replay.data['code'], replay.data['data']['replayed'], replay.data['data']['status']), (0, True, 'PAID'))
        self.assertEqual(PlatformWithdrawalAuditReceipt.objects.filter(store=left).count(), 2)
        with store_context(left), transaction.atomic():
            fee = Transaction.objects.get(tx_type='WITHDRAW_TAX')
            Transaction.objects.filter(pk=fee.pk).update(amount=5263, balance_after=fee.balance_before + 5263)
            disputed = payer.post(action_path + 'paid', paid_body, format='json')
            self.assertEqual((disputed.status_code, disputed.data.get('errorCode')),
                             (409, 'WITHDRAWAL_RECEIPT_REVIEW'), disputed.data)
            transaction.set_rollback(True)
        revoked = False

        def revoke_during_funds_verification(execute, sql, params, many, context):
            nonlocal revoked
            value = execute(sql, params, many, context)
            if not revoked and sql.lstrip().upper().startswith('SELECT') and Transaction._meta.db_table in sql:
                revoked = True
                PlatformRoleGrant.objects.filter(pk=grant.pk).update(is_active=False)
            return value

        with connections[left.database_alias].execute_wrapper(revoke_during_funds_verification):
            denied = payer.post(action_path + 'paid', paid_body, format='json')
        self.assertTrue(revoked)
        self.assertEqual(denied.status_code, 403, denied.data)
        with store_context(left):
            self.assertEqual(WithdrawalPlatformEvent.objects.count(), 2)
            self.assertEqual(Transaction.objects.filter(tx_type='WITHDRAW_TAIL').count(), 1)
            self.assertEqual(Transaction.objects.filter(tx_type='WITHDRAW_TAX').count(), 1)
            self.assertTrue(self.audit(left)['balances_verified'])
            self.assertTrue(resume_wallet_writes('isolated-payout-replay-pause', expected_coin_units=100))

    def test_offline_cash_deposit_pause_keeps_original_receipt_without_wallet_creation(self):
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.test import override_settings
        from rest_framework.test import APIClient

        from club_accounts.services import get_or_create_account_for_legacy_user
        from club_accounts.tokens import issue_account_tokens
        from orders.tests.factories import make_console_user, make_provider
        from stores.db import transaction
        from stores.models import StoreDomain
        from wallet.models import CashDepositTopup, IdempotencyKey, WalletBookWriteGate, get_platform_wallet
        from wallet.precision_upgrade import convert_live_wallets, pause_wallet_writes, resume_wallet_writes
        from wallet.services import get_wallet

        left, right = self.stores
        self.enterContext(override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True,
            STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory()), ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
            LEGACY_FORCE_AUTH_COMPAT=False, LICENSE_ACCOUNT_ADMISSION_ENABLED=False))
        staff = {}
        for store, hostname in ((left, 'sl.esports.club'), (right, 'xa.esports.club')):
            StoreDomain.objects.update_or_create(hostname=hostname, defaults={'store': store, 'active': True})
            with store_context(store):
                WalletBookWriteGate.objects.get_or_create(pk=1)
                provider = make_provider(pk=62001, deposit_mode='CASH', deposit_paid=0)
                account = get_or_create_account_for_legacy_user(provider)
                profile = provider.escort_profile
                profile.account = account
                profile.save(update_fields=['account'])
                wallet = get_wallet(account=account, user=provider)
                Wallet.objects.filter(pk=wallet.pk).update(balance=1200)
                user = make_console_user(['escort:view', 'escort:deposit_topup'])
                operator = get_or_create_account_for_legacy_user(user)
                user.admin_membership.account = operator
                user.admin_membership.save(update_fields=['account'])
                token, _ = issue_account_tokens(operator)
            staff[store.slug] = APIClient(HTTP_HOST=hostname, HTTP_AUTHORIZATION=f'Bearer {token}')
        with store_context(left):
            self.assertTrue(pause_wallet_writes('isolated-cash-deposit-switch'))
            self.assertTrue(convert_live_wallets(pause_request_id='isolated-cash-deposit-switch')['changed'])
            self.assertTrue(resume_wallet_writes('isolated-cash-deposit-switch', expected_coin_units=100))

        path = '/api/admin/escorts/62001/deposit-topups/'
        original = {'amount': 40, 'reference': 'isolated-offline-cash-proof', 'reason': '线下实收凭据已核对',
                    'client_request_id': 'isolated-book-cash-deposit'}
        next_cash = {**original, 'amount': 50, 'reference': 'isolated-offline-next-cash-proof',
                     'client_request_id': 'isolated-book-cash-deposit-next'}
        posted = staff[left.slug].post(path, original, format='json')
        self.assertEqual(posted.data['code'], 0, posted.data)
        with store_context(left):
            self.assertTrue(pause_wallet_writes('isolated-cash-deposit-post-pause'))
        blocked = staff[left.slug].post(path, next_cash, format='json')
        self.assertEqual((blocked.status_code, blocked.data.get('errorCode')),
                         (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        with patch('wallet.refund_deposit.get_platform_wallet', side_effect=AssertionError('原凭据读取无需建系统钱包')):
            replay = staff[left.slug].post(path, original, format='json')
            self.assertEqual(replay.data['data'], posted.data['data'])
        conflict = staff[left.slug].post(path, {**original, 'amount': 41}, format='json')
        self.assertEqual(conflict.status_code, 409, conflict.data)
        with store_context(left), transaction.atomic():
            topup = CashDepositTopup.objects.get()
            Transaction.objects.filter(pk=topup.platform_transaction_id).update(wallet=Wallet.objects.get(account=topup.account))
            bad_posting = staff[left.slug].post(path, original, format='json')
            self.assertEqual(bad_posting.status_code, 409, bad_posting.data)
            transaction.set_rollback(True)
        self.assertEqual(staff[right.slug].post(path, original, format='json').data['code'], 0)
        with store_context(left):
            self.assertFalse(IdempotencyKey.objects.filter(request_id=next_cash['client_request_id']).exists())
            self.assertEqual((CashDepositTopup.objects.count(), get_platform_wallet().balance), (1, 400))
            self.assertTrue(resume_wallet_writes('isolated-cash-deposit-post-pause', expected_coin_units=100))
        self.assertEqual(staff[left.slug].post(path, next_cash, format='json').data['code'], 0)
        for store, paid, balance, unit in ((left, 90, 12000, 100), (right, 40, 1200, 10)):
            with store_context(store):
                topup = CashDepositTopup.objects.select_related('profile').order_by('-pk').first()
                self.assertEqual(topup.profile.deposit_paid, paid)
                self.assertEqual(Wallet.objects.values_list('balance', 'coin_units_per_coin').get(account=topup.account),
                                 (balance, unit))
                self.assertEqual(get_platform_wallet().balance, paid * (unit // 10))


@skipUnless('store_b' in settings.DATABASES, 'Requires two store databases')
class WalletPrecisionAuditTests(TestCase):
    databases = {'default', 'store_b'} & settings.DATABASES.keys()
    if settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES:
        databases.add('store_a')

    @classmethod
    def setUpClass(cls):
        for alias in cls.databases:
            if connections[alias].vendor == 'mysql':
                require_disposable_mysql(connections[alias])
        super().setUpClass()

    def make_stores(self):
        if not settings.ISOLATED_CONTROL_PLANE:
            return resolve_store(), xinan_store()
        return [Store.objects.update_or_create(slug=slug, defaults={
            'database_alias': alias,
            'name': name,
            'status': Store.Status.ACTIVE,
            'initialized_at': timezone.now(),
        })[0] for slug, alias, name in (
            ('shenglang', 'store_a', '声浪电竞'), ('xinan', 'store_b', '兴安电竞'),
        )]

    def seed(self, store, *, legacy_balance, broken=False):
        with store_context(store):
            account = ClubAccount.objects.create_account(username='wallet-precision-audit', password='test-only',
                                                         account_type=ClubAccount.AccountType.BOSS)
            wallet = Wallet.objects.create(pk=50001, account=account, balance=legacy_balance - 3)
            source = PointFundingLot.objects.create(account=account, source_key='wallet-precision-audit',
                kind=PointFundingLot.Kind.RECHARGE, remaining=legacy_balance - 3, gift_remaining=3)
            original = Transaction.objects.create(pk=50001, wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                amount=legacy_balance, balance_before=0, balance_after=legacy_balance)
            Transaction.objects.create(pk=50002, wallet=wallet, tx_type=Transaction.TxType.TOPUP, amount=-3,
                balance_before=legacy_balance, balance_after=legacy_balance - (4 if broken else 3), reversal_of=original)
            return wallet, source

    def report(self, store, **options):
        stdout = StringIO()
        call_command('audit_wallet_precision', store=store.slug, wallet_after_id=50000,
                     transaction_after_id=50000, stdout=stdout, **options)
        return json.loads(stdout.getvalue())

    def test_old_units_are_projected_exactly_and_rows_are_never_rewritten(self):
        first, second = self.make_stores()
        left, left_lot = self.seed(first, legacy_balance=2_147_483_647)
        right, _ = self.seed(second, legacy_balance=81, broken=True)

        initial = self.report(first, include_review_ids=True)
        self.assertEqual(initial['source_unit'], 'COIN_TENTHS')
        self.assertEqual(initial['wallets']['balance_coin_hundredths'], 21_474_836_440)
        self.assertEqual(initial['wallets']['known_mixed_gift_coin_hundredths'], 30)
        self.assertEqual(initial['transactions']['success_inflow_coin_hundredths'], 21_474_836_470)
        self.assertEqual(initial['transactions']['success_net_coin_hundredths'], 21_474_836_440)
        self.assertEqual(initial['review'], [])
        observed = self.report(second, include_review_ids=True)
        self.assertEqual(observed['wallets']['balance_coin_hundredths'], 780)
        self.assertEqual(observed['review'], [{'kind': 'TRANSACTION', 'id': 50002, 'reason': 'BALANCE_DELTA'}])
        self.assertEqual(self.report(first, limit=1)['transactions']['next_after_id'], 50001)
        self.assertTrue(self.report(first, limit=1)['transactions']['has_more'])

        with store_context(first):
            left.refresh_from_db()
            left_lot.refresh_from_db()
            value = Transaction.objects.get(pk=50002)
            self.assertEqual((left.balance, left_lot.gift_remaining, value.amount), (2_147_483_644, 3, -3))
        with store_context(second):
            right.refresh_from_db()
            self.assertEqual(right.balance, 78)

    def test_wallet_and_ledger_accept_wider_columns(self):
        store, _ = self.make_stores()
        wallet, _ = self.seed(store, legacy_balance=81)
        previous = wallet.balance
        large_credit = 2_147_483_648
        with store_context(store):
            Wallet.objects.filter(pk=wallet.pk).update(balance=previous + large_credit, total_recharge=large_credit)
            credit = Transaction.objects.create(wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                amount=large_credit, balance_before=previous, balance_after=previous + large_credit)
            wallet.refresh_from_db()
            credit.refresh_from_db()
            self.assertEqual((wallet.balance, wallet.total_recharge), (previous + large_credit, large_credit))
            self.assertEqual((credit.amount, credit.balance_before, credit.balance_after),
                (large_credit, previous, previous + large_credit))

    def test_cumulative_reversal_check_covers_transactions_outside_the_current_page(self):
        store, _ = self.make_stores()
        wallet, lot = self.seed(store, legacy_balance=81)
        with store_context(store):
            original = Transaction.objects.get(pk=50001)
            Transaction.objects.create(pk=50003, wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                amount=22, balance_before=78, balance_after=100)
            Transaction.objects.create(pk=50004, wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                amount=-79, balance_before=100, balance_after=21, reversal_of=original)
            Wallet.objects.filter(pk=wallet.pk).update(balance=21)
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=21)

        report = self.report(store, limit=2, include_review_ids=True)
        self.assertTrue(report['transactions']['has_more'])
        self.assertEqual(report['review'], [
            {'kind': 'TRANSACTION', 'id': 50002, 'reason': 'REVERSAL_TOTAL'},
        ])

    def test_reversal_of_legacy_transaction_normalizes_each_posting_before_summing(self):
        store, _ = self.make_stores()
        wallet, lot = self.seed(store, legacy_balance=81)
        with store_context(store):
            original = Transaction.objects.get(pk=50001)
            Transaction.objects.create(pk=50003, wallet=wallet, tx_type=Transaction.TxType.TOPUP,
                coin_units_per_coin=100, amount=-780, balance_before=780, balance_after=0, reversal_of=original)
            Wallet.objects.filter(pk=wallet.pk).update(balance=0, coin_units_per_coin=100)
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=0, gift_remaining=0)

        report = self.report(store, include_review_ids=True)
        self.assertEqual(report['source_unit'], 'MIXED')
        self.assertEqual(report['transactions']['success_inflow_coin_hundredths'], 810)
        self.assertEqual(report['transactions']['success_outflow_coin_hundredths'], 810)
        self.assertEqual(report['transactions']['success_net_coin_hundredths'], 0)
        self.assertEqual(report['review'], [])
