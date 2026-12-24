from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from queue import Empty, SimpleQueue
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connections
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.models import F
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount, LegacyAccountMap, WechatIdentity
from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
from console.ban_utils import apply_ban
from console.models import AdminMembership, AdminRole
from orders.models import Order, OrderFinancialLock, ProviderDispatchLock, Reservation
from orders.services import ensure_provider_dispatch_locks
from orders.tests.factories import make_provider, make_service, make_service_category, make_user
from stores.context import resolve_store, store_context
from stores.db import transaction
from users.models import EscortProfile
from wallet.models import IdempotencyKey, IncomeHold, Transaction, Wallet, get_platform_wallet
from wallet.services import get_wallet

from .models import PointFundingLot, ProviderFeedGift, ProviderFeedPublication
from .provider_feed_gift import GIFT_SCOPE
from .provider_feed_moderation import _take_down
from .test_provider_feed_favorites import (
    AUTHOR, BOSS, HOST_A, HOST_B, OTHER_BOSS, PUBLICATION, REVIEWER, _client, _publication, _store,
)


FEED_URL = '/api/club/provider-feed/'
CATALOG_ID = 8401
STARTING_BALANCE = 50000
ORDINARY_PRICE = 2100
PRECISE_PRICE = 2007


def _gift_catalog(store, *, price=ORDINARY_PRICE, units=10, rate=20):
    with store_context(store):
        buyer = make_user()
        provider = make_provider(account_id=AUTHOR)
        for account_id, user, balance in ((BOSS, buyer, STARTING_BALANCE), (AUTHOR, provider, 0)):
            LegacyAccountMap.objects.create(account_id=account_id, legacy_user_id=user.pk, legacy_role=user.role)
            wallet = get_wallet(account_id=account_id, user=user)
            wallet.balance, wallet.coin_units_per_coin = balance, units
            wallet.save(update_fields=['balance', 'coin_units_per_coin'])
        PointFundingLot.objects.create(
            account_id=BOSS, source_key='feed-gift-test-principal', remaining=STARTING_BALANCE, coin_units_per_coin=units,
        )
        platform = get_platform_wallet()
        platform.coin_units_per_coin = units
        platform.save(update_fields=['coin_units_per_coin'])
        make_service(pk=CATALOG_ID, name='隔离测试礼物', price=price, commission_rate=rate,
                     service_category=make_service_category(is_gift=True))


def _gift_url(publication=PUBLICATION):
    return f'{FEED_URL}publications/{publication}/gifts/'


def _payload(key='feed-gift-original', *, amount=ORDINARY_PRICE, units=10):
    return {'client_request_id': key, 'published_version': 1, 'gift_service_id': CATALOG_ID,
            'expected_amount': amount, 'coin_units_per_coin': units}


def _send(client, payload, publication=PUBLICATION):
    return client.post(_gift_url(publication), payload, format='json')


def _receipt(client, payload, publication=PUBLICATION):
    original = payload.copy()
    request_id = original.pop('client_request_id')
    return client.post(_gift_url(publication) + 'receipt/', {
        'client_request_id': request_id, 'payload': original,
    }, format='json')


class GiftAssertions:
    def assert_paid(self, store, body, payload, *, income, shop):
        self.assertEqual(body['code'], 0, body)
        data = body['data']
        self.assertEqual(data['source_publication'], {'id': PUBLICATION, 'published_version': 1})
        amount = payload['expected_amount']
        units = payload['coin_units_per_coin']
        self.assertEqual(data['gift_payment'], {'amount': amount, 'coin_units_per_coin': units})
        with store_context(store):
            source = ProviderFeedGift.objects.select_related('order', 'publication__approval__review').get()
            order = source.order
            self.assertEqual((order.pk, order.customer_account_id, order.provider_account_id),
                             (data['id'], BOSS, AUTHOR))
            self.assertEqual((order.business_cycle, order.gift_provider_business_cycle), (1, 1))
            self.assertIsNone(order.source_order_id)
            self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
            self.assertEqual(order.inviter_commission, 0)
            self.assertEqual(source.publication.approval.review.draft_version, 1)
            ledger = Transaction.objects.filter(order=order, status=Transaction.Status.SUCCESS)
            debit = ledger.get(wallet__account_id=BOSS, tx_type=Transaction.TxType.GIFT)
            credit = ledger.get(wallet__account_id=AUTHOR, tx_type=Transaction.TxType.GIFT)
            retained = ledger.get(wallet=get_platform_wallet(), tx_type=Transaction.TxType.SHOP_INCOME)
            self.assertEqual([debit.amount, credit.amount, retained.amount], [-amount, income, shop])
            self.assertEqual(debit.amount + credit.amount + retained.amount, 0)
            self.assertEqual({debit.coin_units_per_coin, credit.coin_units_per_coin, retained.coin_units_per_coin}, {units})
            self.assertEqual(debit.balance_after, STARTING_BALANCE - amount)
            hold = IncomeHold.objects.get(income_transaction=credit)
            self.assertEqual(hold.amount, income)
            self.assertEqual(hold.freeze_transaction.amount, -income)
            self.assertEqual(Wallet.objects.get(account_id=AUTHOR).frozen_amount, income)
            self.assertEqual(PointFundingLot.objects.get(account_id=BOSS).remaining, STARTING_BALANCE - amount)
            saved = IdempotencyKey.objects.get(account_id=BOSS, scope=GIFT_SCOPE)
            self.assertEqual(saved.request_id, payload['client_request_id'])
            self.assertEqual(saved.response, body)
            self.assertEqual(Order.objects.filter(is_gift_snapshot=True, customer_account_id=BOSS).count(), 1)

    def assert_unpaid(self, store):
        with store_context(store):
            self.assertFalse(ProviderFeedGift.objects.exists())
            self.assertFalse(Order.objects.filter(is_gift_snapshot=True, customer_account_id=BOSS).exists())
            self.assertFalse(IdempotencyKey.objects.filter(scope=GIFT_SCOPE).exists())
            self.assertFalse(Transaction.objects.filter(tx_type=Transaction.TxType.GIFT).exists())
            self.assertEqual(Wallet.objects.get(account_id=BOSS).balance, STARTING_BALANCE)
            self.assertEqual(PointFundingLot.objects.get(account_id=BOSS).remaining, STARTING_BALANCE)


@override_settings(
    ISOLATED_CONTROL_PLANE=True, ALLOWED_HOSTS=[HOST_A, HOST_B], LEGACY_FORCE_AUTH_COMPAT=False,
    LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, STORE_CERTIFICATE_ENFORCEMENT_ENABLED=False,
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class ProviderFeedGiftTests(GiftAssertions, TestCase):
    databases = {'default', 'store_a', 'store_b'}

    @classmethod
    def setUpTestData(cls):
        cls.a = _store('feed-gift-a', 'store_a', HOST_A)
        cls.b = _store('feed-gift-b', 'store_b', HOST_B)
        _publication(cls.a, PUBLICATION, '甲店赠礼动态')
        _publication(cls.b, PUBLICATION, '乙店赠礼动态')
        _gift_catalog(cls.a)
        _gift_catalog(cls.b, price=PRECISE_PRICE, units=100, rate=7)

    def test_two_stores_use_their_own_same_number_and_keep_original_money(self):
        buyer_a = _client(self.a, HOST_A)
        buyer_b = _client(self.b, HOST_B)
        payload_a = _payload()
        payload_b = _payload(amount=PRECISE_PRICE * 10, units=100)
        first = _send(buyer_a, payload_a)
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(_receipt(buyer_b, payload_a).data['data'], {'status': 'UNKNOWN'})
        second = _send(buyer_b, payload_b)
        self.assertEqual(second.status_code, 200, second.content)
        for client, payload, response in ((buyer_a, payload_a, first), (buyer_b, payload_b, second)):
            receipt = _receipt(client, payload)
            self.assertEqual(receipt.data['data'], {'status': 'COMMITTED', 'fundResult': response.data})
            self.assertIn('no-store', receipt['Cache-Control'])
        wrong_shop = _client(self.b, HOST_A)
        self.assertEqual(_send(wrong_shop, payload_a).status_code, 401)
        self.assertEqual(_receipt(wrong_shop, payload_a).status_code, 401)
        other_buyer = _client(self.a, HOST_A, OTHER_BOSS)
        self.assertEqual(_receipt(other_buyer, payload_a).data['data'], {'status': 'UNKNOWN'})
        self.assert_paid(self.a, first.data, payload_a, income=1680, shop=420)
        self.assert_paid(self.b, second.data, payload_b, income=18666, shop=1404)

    def test_after_takedown_the_old_payment_is_recoverable_and_fresh_payment_is_denied(self):
        buyer = _client(self.a, HOST_A)
        payload = _payload()
        first = _send(buyer, payload)
        self.assertEqual(first.data['code'], 0, first.content)
        with store_context(self.a), transaction.atomic():
            _take_down(PUBLICATION, 1, '动态赠礼定向下架')
        _publication(self.a, PUBLICATION + 1, '本店另一条已发布动态')
        self.assertEqual(_send(buyer, _payload('fresh-gift-after-removal')).status_code, 404)
        self.assertEqual(_send(buyer, payload).data['fundResult'], first.data)
        self.assertEqual(_receipt(buyer, payload).data['data']['fundResult'], first.data)
        for changed in (
            _send(buyer, {**payload, 'published_version': 2}),
            _send(buyer, payload, PUBLICATION + 1),
            _receipt(buyer, {**payload, 'published_version': 2}),
            _receipt(buyer, payload, PUBLICATION + 1),
        ):
            self.assertEqual(changed.data['errorCode'], 'REQUEST_ID_CONFLICT')
        with store_context(self.a):
            with self.assertRaises(ProtectedError):
                ProviderFeedPublication.objects.get(pk=PUBLICATION).delete()
        self.assert_paid(self.a, first.data, payload, income=1680, shop=420)

    def test_new_gifts_require_a_current_buyer_visible_author_and_correct_version(self):
        buyer = _client(self.a, HOST_A)
        payload = _payload()
        self.assertEqual(_send(APIClient(HTTP_HOST=HOST_A), payload).status_code, 401)
        self.assertEqual(_send(_client(self.a, HOST_A, AUTHOR), payload).status_code, 403)
        self.assertEqual(_send(buyer, {**payload, 'provider_id': OTHER_BOSS}).status_code, 400)
        outdated = _send(buyer, {**payload, 'published_version': 2})
        self.assertEqual(outdated.status_code, 409)
        self.assertEqual(outdated.data['errorCode'], 'PROVIDER_FEED_VERSION_CHANGED')
        with store_context(self.a):
            ClubAccount.objects.filter(pk=BOSS).update(business_cycle=F('business_cycle') + 1)
        self.assertEqual(_send(buyer, payload).status_code, 401)
        self.assertEqual(_receipt(buyer, payload).status_code, 401)
        buyer = _client(self.a, HOST_A)
        with store_context(self.a):
            apply_ban(ClubAccount.objects.get(pk=AUTHOR), '动态赠礼定向封禁')
        self.assertEqual(_send(buyer, payload).status_code, 404)
        self.assert_unpaid(self.a)

    def test_receipt_recovery_precedes_current_license_and_rejects_another_gift_route(self):
        buyer = _client(self.a, HOST_A)
        payload = _payload()
        first = _send(buyer, payload)
        self.assertEqual(first.data['code'], 0, first.content)
        regular = {'client_request_id': payload['client_request_id'], 'gift_service_id': CATALOG_ID,
                   'provider_id': AUTHOR, 'expected_amount': ORDINARY_PRICE}
        original_number = regular.pop('client_request_id')
        regular_path = '/orders/gifts/send/'
        regular_receipt = buyer.post('/api/orders/gifts/receipt/', {
            'path': regular_path, 'client_request_id': original_number, 'payload': regular,
        }, format='json')
        self.assertEqual(regular_receipt.data['errorCode'], 'REQUEST_ID_CONFLICT')
        regular_replay = buyer.post('/api' + regular_path, {**regular, 'client_request_id': original_number}, format='json')
        self.assertEqual(regular_replay.data['errorCode'], 'REQUEST_ID_CONFLICT')
        with self.settings(LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True):
            denied = _send(buyer, _payload('new-denied-gift'))
            self.assertEqual(denied.data['errorCode'], 'LICENSE_GIFTS_UNAVAILABLE')
            self.assertEqual(_send(buyer, payload).data['fundResult'], first.data)
            self.assertEqual(_receipt(buyer, payload).data['data']['fundResult'], first.data)
        self.assert_paid(self.a, first.data, payload, income=1680, shop=420)

    def test_receipt_write_failure_rolls_back_money_and_original_publication_link(self):
        buyer = _client(self.a, HOST_A)
        payload = _payload()
        with patch('orders.views.fund_success', side_effect=DatabaseError('fixture receipt failure')):
            with self.assertRaises(DatabaseError):
                _send(buyer, payload)
        self.assert_unpaid(self.a)
        self.assertEqual(_receipt(buyer, payload).data['data'], {'status': 'UNKNOWN'})
        self.assert_paid(self.a, _send(buyer, payload).data, payload, income=1680, shop=420)


@skipUnless(
    connections['default'].vendor == 'mysql' and 'store_a' in connections,
    'Requires the registered isolated MySQL tenants',
)
@override_settings(
    ALLOWED_HOSTS=[HOST_A], LEGACY_FORCE_AUTH_COMPAT=False, PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=True,
    LICENSE_BENEFIT_ENFORCEMENT_ENABLED=False, STORE_CERTIFICATE_ENFORCEMENT_ENABLED=False,
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
)
class ProviderFeedGiftMySQLTests(GiftAssertions, TransactionTestCase):
    databases = {'default', 'store_a'} & settings.DATABASES.keys()

    def setUp(self):
        for alias in self.databases:
            require_disposable_mysql(connections[alias])
        media = self.enterContext(TemporaryDirectory(prefix='pilot-gift-avatar-'))
        domains = self.enterContext(TemporaryDirectory(prefix='pilot-feed-domain-index-'))
        self.enterContext(self.settings(MEDIA_ROOT=media, STORE_DOMAIN_INDEX_DIR=domains))
        self.store = _store('feed-gift-a', 'store_a', HOST_A)
        self.store.initialized_at = timezone.now()
        self.store.save(update_fields=['initialized_at'])
        # Publish this store's initial routing snapshot before either competing transaction.
        resolve_store(self.store.slug)
        self.draft_id = _publication(self.store, PUBLICATION, '并发赠礼动态')
        _gift_catalog(self.store)
        self.buyer = _client(self.store, HOST_A)
        with store_context(self.store):
            ensure_provider_dispatch_locks([AUTHOR], include_capacity=False)
            self.profile_id = EscortProfile.objects.get(account_id=AUTHOR).pk

    def _submit_concurrently(self, pool, payload, model, pk=None):
        def submit():
            try:
                return _send(_client(self.store, HOST_A), payload)
            finally:
                connections.close_all()

        pending = pool.submit(submit)
        self._wait_for_lock(pending, model, pk)
        return pending

    def _wait_for_lock(self, pending, model, pk=None, *, attempts=None):
        observer = connections[self.store.database_alias]
        deadline = monotonic() + 8
        session_id = None
        while monotonic() < deadline and not pending.done():
            if attempts is not None and session_id is None:
                try:
                    session_id = attempts.get_nowait()
                except Empty:
                    pass
            if attempts is None or session_id is not None:
                waiting = mysql_locking_sessions(observer, model._meta.db_table, row_id=pk, session_id=session_id)
                if waiting:
                    return waiting[0]
            sleep(0.025)
        if pending.done():
            response = pending.result()
            self.fail(f'Expected the request to wait, got HTTP {response.status_code}: {response.content!r}')
        self.fail(f'No request waited for the {model._meta.db_table} row {pk}')

    def test_author_withdraws_before_waiting_gift_and_no_money_is_posted(self):
        author = _client(self.store, HOST_A, AUTHOR)
        payload = _payload()
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                withdrawn = author.delete(f'{FEED_URL}drafts/{self.draft_id}/')
                self.assertEqual(withdrawn.status_code, 200, withdrawn.content)
                pending = self._submit_concurrently(pool, payload, ClubAccount, AUTHOR)
            refused = pending.result(timeout=15)
        self.assertEqual(refused.status_code, 404, refused.content)
        self.assertEqual(_receipt(self.buyer, payload).data['data'], {'status': 'UNKNOWN'})
        self.assert_unpaid(self.store)

    def test_simultaneous_same_number_recovers_one_original_gift(self):
        payload = _payload()
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            OrderFinancialLock.objects.get_or_create(pk=1)
            with transaction.atomic():
                first = _send(self.buyer, payload)
                self.assertEqual(first.data['code'], 0, first.content)
                pending = self._submit_concurrently(pool, payload, OrderFinancialLock, 1)
            recovered = pending.result(timeout=15)
        self.assertEqual(recovered.data['errorCode'], 'FUND_ALREADY_PROCESSED')
        self.assertEqual(recovered.data['fundResult'], first.data)
        self.assert_paid(self.store, first.data, payload, income=1680, shop=420)

    def test_waiting_gift_leaves_buyer_account_available_to_wallet_holder(self):
        payload = _payload()
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                # The same wallet -> account sequence as retirement and recharge.
                Wallet.objects.select_for_update().get(account_id=BOSS)
                pending = self._submit_concurrently(pool, payload, Wallet)
                buyer = ClubAccount.objects.select_for_update(nowait=True).get(pk=BOSS)
                buyer.can_view = False
                buyer.save(update_fields=['can_view'])
            refused = pending.result(timeout=15)
        self.assertEqual(refused.status_code, 403, refused.content)
        self.assert_unpaid(self.store)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True)
    def test_waiting_gift_leaves_author_account_available_to_profile_holder(self):
        payload = _payload()
        with store_context(self.store), ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                # Deposit-refund applications hold the profile before the provider account.
                profile = EscortProfile.objects.select_for_update().get(account_id=AUTHOR)
                pending = self._submit_concurrently(pool, payload, EscortProfile, profile.pk)
                author = ClubAccount.objects.select_for_update(nowait=True).get(pk=AUTHOR)
                author.can_view = False
                author.save(update_fields=['can_view'])
            refused = pending.result(timeout=15)
        self.assertEqual(refused.status_code, 404, refused.content)
        self.assert_unpaid(self.store)

    def test_reverse_migration_refuses_to_delete_a_paid_publication_link(self):
        payload = _payload()
        paid = _send(self.buyer, payload)
        self.assertEqual(paid.data['code'], 0, paid.content)
        connection = connections[self.store.database_alias]
        executor = MigrationExecutor(connection)
        migration_key = ('engagement', '0071_provider_feed_gift')
        migration = executor.loader.get_migration(*migration_key)
        prior_state = executor.loader.project_state([('engagement', '0070_provider_feed_evaluation_review')])
        # Exercise 0071 alone; never reverse a test database's downstream migrations.
        with self.assertRaisesMessage(IrreversibleError, '已有动态赠礼原发布关联'):
            executor.unapply_migration(prior_state, migration)
        self.assertIn(migration_key, executor.recorder.applied_migrations())
        self.assertEqual(_receipt(self.buyer, payload).data['data']['fundResult'], paid.data)
        self.assert_paid(self.store, paid.data, payload, income=1680, shop=420)

    def _race(self, first, second, *, held_model, held_pk, mode='for update', probe_wallet=False):
        """Pause the first real request after its lock, until the other connection waits on this author."""
        alias = self.store.database_alias
        attempts = SimpleQueue()
        pending = None

        def observe_waiter(execute, sql, params, many, context):
            if (ProviderDispatchLock._meta.db_table in sql and 'for update' in sql.lower()
                    and AUTHOR in (params or ())):
                attempts.put(context['connection'].connection.thread_id())
            return execute(sql, params, many, context)

        def compete():
            try:
                with connections[alias].execute_wrapper(observe_waiter):
                    return second()
            finally:
                connections.close_all()

        def after_first_lock(execute, sql, params, many, context):
            nonlocal pending
            result = execute(sql, params, many, context)
            if (pending is None and held_model._meta.db_table in sql and mode in sql.lower()
                    and held_pk in (params or ())):
                pending = pool.submit(compete)
                waiter = self._wait_for_lock(pending, ProviderDispatchLock, attempts=attempts)
                holder = context['connection'].connection.thread_id()
                print(f'{self.store.slug} provider={AUTHOR} holder={holder} waiter={waiter} '
                      f'held={held_model._meta.db_table} wait={ProviderDispatchLock._meta.db_table}', flush=True)
                if probe_wallet:
                    Wallet.objects.select_for_update(nowait=True).get(account_id=BOSS)
            return result

        with ThreadPoolExecutor(max_workers=1) as pool:
            with connections[alias].execute_wrapper(after_first_lock):
                original = first()
            self.assertIsNotNone(pending, getattr(original, 'content', None))
            return original, pending.result(timeout=15)

    @staticmethod
    def _png():
        png = BytesIO()
        Image.new('RGB', (12, 12), '#087f68').save(png, format='PNG')
        return png.getvalue()

    def _upload(self, actor_id=AUTHOR):
        staff = actor_id == REVIEWER
        client = _client(self.store, 'admin.esports.club' if staff else HOST_A, actor_id)
        path = f'/api/admin/escorts/{self.profile_id}/' if staff else '/api/users/escorts/me/'
        image = SimpleUploadedFile('avatar.png', self._png(), content_type='image/png')
        return client.patch(path, {'avatar': image}, format='multipart')

    def _assert_upload(self, uploaded, *, staff=False):
        self.assertEqual(uploaded.status_code, 200, uploaded.content)
        self.assertEqual(uploaded.data['code'], 0, uploaded.content)
        with store_context(self.store):
            profile = EscortProfile.objects.get(pk=self.profile_id)
            self.assertTrue(profile.avatar.storage.exists(profile.avatar.name))
            self.assertEqual(profile.avatar_source, 'STAFF_UPLOAD' if staff else 'UPLOAD')
            url = urlsplit(profile.account.avatar_url)
            self.assertEqual(url.hostname, HOST_A)
            self.assertEqual(url.path, urlsplit(profile.avatar.url).path)
            self.assertEqual(parse_qs(url.query), {'store': [self.store.slug]})
            self.assertEqual(profile.account.avatar_url, uploaded.data['data']['avatar_url'])
            self.assertEqual(profile.user.avatar_url, profile.account.avatar_url)

    def _assert_gift_and_replay(self, paid, payload):
        self.assertEqual(paid.data['code'], 0, paid.content)
        self.assertEqual(_send(self.buyer, payload).data['fundResult'], paid.data)
        self.assertEqual(_receipt(self.buyer, payload).data['data'], {'status': 'COMMITTED', 'fundResult': paid.data})
        self.assert_paid(self.store, paid.data, payload, income=1680, shop=420)

    def _avatar_waits_for_gift(self, actor_id):
        payload = _payload()
        paid, uploaded = self._race(lambda: _send(self.buyer, payload), lambda: self._upload(actor_id),
                                   held_model=EscortProfile, held_pk=self.profile_id)
        self._assert_upload(uploaded, staff=actor_id == REVIEWER)
        self._assert_gift_and_replay(paid, payload)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True)
    def test_self_avatar_waits_for_gift_without_locking_author_first(self):
        self._avatar_waits_for_gift(AUTHOR)

    def _grant_staff(self, permissions):
        with store_context(self.store):
            user = make_user(role='OPERATOR')
            role = AdminRole.objects.create(code='feed-lock-staff', name='隔离经办人', permissions=permissions)
            LegacyAccountMap.objects.create(account_id=REVIEWER, legacy_user_id=user.pk, legacy_role=user.role)
            AdminMembership.objects.create(account_id=REVIEWER, user=user).roles.add(role)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True, ALLOWED_HOSTS=[HOST_A, 'admin.esports.club'])
    def test_staff_avatar_waits_for_gift_without_locking_author_first(self):
        self._grant_staff(['escort:view', 'escort:edit'])
        self._avatar_waits_for_gift(REVIEWER)
        from console.models import AdminAuditLog
        with store_context(self.store):
            self.assertTrue(AdminAuditLog.objects.filter(operator_account_id=REVIEWER, resource='escorts',
                object_id=str(self.profile_id), method='PATCH', status_code=200).exists())

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True)
    def test_gift_waits_for_self_avatar_before_taking_the_wallet(self):
        payload = _payload()
        uploaded, paid = self._race(self._upload, lambda: _send(self.buyer, payload),
                                    held_model=ProviderDispatchLock, held_pk=AUTHOR, probe_wallet=True)
        self._assert_upload(uploaded)
        self._assert_gift_and_replay(paid, payload)

    def _reservation(self, *, teammate=None):
        from console.capacity_config import save_capacity
        from console.reservation_deadlines import save_deadlines
        with store_context(self.store):
            from engagement.services import config as membership_config
            membership_config()
            save_capacity(3, 0, lambda *_: None)
            save_deadlines(30, 60, 0, lambda *_: None)
            EscortProfile.objects.filter(pk=self.profile_id).update(deposit_mode='EARNINGS')
            if teammate is None:
                service = make_service(price=1000)
            else:
                from console.room_confirmation_config import save_room_confirmation
                save_room_confirmation(60, 0, lambda *_: None)
                service = make_service(price=1000, billing_provider_count=2, fulfillment_provider_count=2, price_unit='小时')
        start = (timezone.now() + timedelta(days=2)).replace(hour=10, minute=0, second=0, microsecond=0)
        payload = {
            'provider_account_id': AUTHOR, 'service_id': service.pk, 'game_rounds': 1 if teammate else 2,
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=2)).isoformat(),
        }
        if teammate:
            payload['provider_account_ids'] = [AUTHOR, teammate]
        result = self.buyer.post('/api/orders/reservations/', payload, format='json')
        self.assertEqual(result.data['code'], 0, result.content)
        return result.data['data']['id']

    def _confirm(self, booking, provider=AUTHOR):
        client = _client(self.store, HOST_A, provider)
        return client.post(f'/api/orders/reservations/{booking}/confirm/', {}, format='json')

    def test_confirmation_holds_author_account_without_blocking_its_next_profile_lock(self):
        booking = self._reservation()
        confirmed, uploaded = self._race(lambda: self._confirm(booking), self._upload,
                                         held_model=ClubAccount, held_pk=AUTHOR, mode='lock in share mode')
        self.assertEqual(confirmed.data['code'], 0, confirmed.content)
        self._assert_upload(uploaded)
        with store_context(self.store):
            self.assertEqual(Reservation.objects.get(pk=booking).status, 'CONFIRMED')
            self.assertFalse(Order.objects.exists())

    def test_conversion_holds_author_account_without_blocking_its_next_profile_lock(self):
        booking = self._reservation()
        confirmed = self._confirm(booking)
        self.assertEqual(confirmed.data['code'], 0, confirmed.content)
        path = f'/api/orders/reservations/{booking}/convert/'
        payload = {'client_request_id': 'avatar-reservation-conversion'}
        converted, uploaded = self._race(lambda: self.buyer.post(path, payload, format='json'), self._upload,
                                         held_model=ClubAccount, held_pk=AUTHOR, mode='lock in share mode')
        self.assertEqual(converted.data['code'], 0, converted.content)
        self._assert_upload(uploaded)
        with store_context(self.store):
            reservation = Reservation.objects.get(pk=booking)
            self.assertEqual(reservation.status, 'CONVERTED')
            debit = Transaction.objects.get(order_id=reservation.order_id, wallet__account_id=BOSS, tx_type='PAY')
            self.assertEqual((debit.amount, debit.balance_after), (-2000, STARTING_BALANCE - 2000))

    @override_settings(PRESTART_HANDOFF_ENABLED=True, ALLOWED_HOSTS=[HOST_A, 'admin.esports.club'])
    def test_prestart_replacement_waits_for_unchanged_teammates_avatar(self):
        from club_accounts.services import get_or_create_account_for_legacy_user
        providers = []
        with store_context(self.store):
            for _ in range(2):
                user = make_provider(deposit_mode='EARNINGS')
                account = get_or_create_account_for_legacy_user(user)
                EscortProfile.objects.filter(user=user).update(account=account)
                providers.append(account.pk)
        outgoing, incoming = providers
        self._grant_staff(['order:view', 'order:dispatch'])
        booking = self._reservation(teammate=outgoing)
        for member in (AUTHOR, outgoing):
            confirmed = self._confirm(booking, member)
            self.assertEqual(confirmed.data['code'], 0, confirmed.content)
        converted = self.buyer.post(f'/api/orders/reservations/{booking}/convert/',
            {'client_request_id': 'paid-team-avatar', 'expected_amount': 4000}, format='json')
        self.assertEqual(converted.data['code'], 0, converted.content)
        order_id = converted.data['data']['order']['id']
        with store_context(self.store):
            debit = Transaction.objects.get(order_id=order_id, wallet__account_id=BOSS, tx_type='PAY')
        staff = _client(self.store, 'admin.esports.club', REVIEWER)
        payload = {'reason': '更换开工前的另一名陪玩', 'transfers': [{'old_provider_id': outgoing, 'new_provider_id': incoming}]}
        uploaded, changed = self._race(self._upload,
            lambda: staff.post(f'/api/admin/orders/{order_id}/transfer/', payload, format='json'),
            held_model=ProviderDispatchLock, held_pk=AUTHOR)
        self._assert_upload(uploaded)
        self.assertEqual(changed.data['code'], 0, changed.content)
        with store_context(self.store):
            order = Order.objects.get(pk=order_id)
            self.assertCountEqual(order.providers.filter(released_at__isnull=True).values_list('provider_account_id', flat=True),
                                  [AUTHOR, incoming])
            self.assertEqual(order.prestart_handoffs.count(), 1)
            self.assertEqual(Transaction.objects.get(order=order, tx_type='PAY').pk, debit.pk)
            self.assertEqual((debit.amount, Wallet.objects.get(account_id=BOSS).balance), (-4000, STARTING_BALANCE - 4000))

    def _wechat_avatar_callback(self):
        self.enterContext(self.settings(WECHAT_H5_AVATAR_SYNC_ENABLED=True, WECHAT_H5_APPID='feed-lock-test',
            WECHAT_H5_SECRET='isolated-only', WECHAT_H5_ALLOWED_ORIGINS=['https://' + HOST_A]))
        with store_context(self.store):
            ClubAccount.objects.filter(pk=AUTHOR).update(is_openid_bound=True)
            WechatIdentity.objects.create(account_id=AUTHOR, channel='OFFICIAL_H5', appid=settings.WECHAT_H5_APPID,
                                          openid='feed-avatar-fixture')
        provider = _client(self.store, HOST_A, AUTHOR)
        start = provider.post('/api/users/h5-login/start/', {
            'audience': 'provider', 'purpose': 'sync_avatar', 'return_origin': 'https://' + HOST_A,
        }, format='json')
        self.assertEqual(start.data['code'], 0, start.content)
        flow = start.data['data']
        state = parse_qs(urlsplit(flow['authorization_url']).query)['state'][0]
        callback = APIClient(HTTP_HOST=HOST_A)
        avatar = 'https://thirdwx.qlogo.cn/mmopen/feed-avatar/132'
        proof = {'openid': 'feed-avatar-fixture', 'access_token': 'fixture-exchange'}
        self.enterContext(patch('users.h5_login.exchange_code', return_value=proof))
        self.enterContext(patch('users.h5_login._wechat_http_get', return_value={'openid': proof['openid'], 'headimgurl': avatar}))
        cdn = self.enterContext(patch('users.h5_login.urllib.request.build_opener'))
        cdn.return_value.open.return_value = BytesIO(self._png())
        return (lambda: callback.get('/api/users/h5-login/callback/', {'code': 'fixture', 'state': state}),
                lambda: callback.get('/api/users/h5-login/status/', {'ticket': flow['ticket'], 'poll_token': flow['poll_token']}),
                avatar)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENFORCE_ENABLED=True)
    def test_gift_waits_for_verified_wechat_avatar_and_recovers_its_original_payment(self):
        sync, status, avatar = self._wechat_avatar_callback()
        payload = _payload()
        synced, paid = self._race(sync, lambda: _send(self.buyer, payload),
                                  held_model=ProviderDispatchLock, held_pk=AUTHOR)
        self.assertIn('微信授权已完成'.encode(), synced.content)
        with store_context(self.store):
            profile = EscortProfile.objects.get(pk=self.profile_id)
            self.assertEqual((profile.account.avatar_url, profile.user.avatar_url, profile.avatar_source),
                             (avatar, avatar, 'WECHAT'))
            self.assertIsNotNone(profile.wechat_avatar_verified_at)
        self.assertEqual(status().data['data'], {'status': 'CONFIRMED', 'avatarSynced': True})
        self._assert_gift_and_replay(paid, payload)

    def test_wechat_proof_is_rechecked_if_the_original_binding_changes_while_waiting(self):
        sync, status, _ = self._wechat_avatar_callback()

        def rebind():
            with store_context(self.store), transaction.atomic():
                ProviderDispatchLock.objects.select_for_update().get(account_id=AUTHOR)
                WechatIdentity.objects.filter(account_id=AUTHOR).update(openid='different-fixture')

        _, denied = self._race(rebind, sync, held_model=ProviderDispatchLock, held_pk=AUTHOR)
        self.assertIn('请使用已绑定的本人微信'.encode(), denied.content)
        self.assertEqual(status().data['data'], {'status': 'PENDING'})
        with store_context(self.store):
            profile = EscortProfile.objects.get(pk=self.profile_id)
            self.assertFalse(profile.account.avatar_url)
            self.assertIsNone(profile.wechat_avatar_verified_at)
