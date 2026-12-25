import shutil
import tempfile
from unittest import skipUnless

from django.conf import settings
from django.db import close_old_connections, connection
from django.db.models import F
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase, APITransactionTestCase

from club_accounts.models import ClubAccount
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog
from orders.gift_liability import GiftLiabilityForbidden, register_gift_liability
from orders.gift_liability_models import OrderGiftLiability, OrderGiftLiabilityEvent
from orders.models import Order, OrderWorkStint
from orders.tests.factories import make_console_user, make_order, make_provider, make_service, make_user
from stores.context import resolve_store, store_context
from stores.tests_hosts import xinan_store
from wallet.models import Transaction, Wallet

COLLECTION_URL = '/api/admin/orders/gift-liabilities'


def _media_root():
    return tempfile.mkdtemp(prefix='gift-liability-tests-')


class GiftLiabilityFixture:
    def make_staff(self, perms):
        user = make_console_user(perms)
        account = get_or_create_account_for_legacy_user(user)
        user.admin_membership.account = account
        user.admin_membership.save(update_fields=['account'])
        account.refresh_from_db()
        return account

    def make_provider_with_wallet(self, balance=5000, coin_units_per_coin=100):
        provider = make_provider(deposit_mode='EARNINGS')
        account = get_or_create_account_for_legacy_user(provider)
        provider.escort_profile.account = account
        provider.escort_profile.save(update_fields=['account'])
        Wallet.objects.filter(user=provider).update(
            account=account, balance=balance, coin_units_per_coin=coin_units_per_coin)
        return provider, account

    def make_gift_order(self, provider, provider_account, boss, boss_account, *, status=Order.Status.PENDING):
        return make_order(
            boss, service=make_service(), provider=provider, status=status,
            payment_status=Order.PaymentStatus.PAID,
            customer_account=boss_account, provider_account=provider_account, in_service_at=None)

    def client_for(self, account):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
        return client


    def register(self, order, *, client_request_id='register-1', amount=2600, reference='OFFLINE-001',
                 reason='赠单事前登记', client=None, provider_account=None):
        payload = {
            'order_id': order.pk,
            'provider_account_id': (provider_account or self.provider_account).pk,
            'amount_hundredths': amount,
            'offline_reference': reference,
            'reason': reason,
            'client_request_id': client_request_id,
        }
        return (client or self.requester_client).post(COLLECTION_URL, payload, format='json')

    def review(self, liability_id, decision='APPROVE', *, client_request_id='review-1', reason='核对无误',
               client=None):
        return (client or self.reviewer_client).post(
            f'{COLLECTION_URL}/{liability_id}/review/',
            {'decision': decision, 'reason': reason, 'client_request_id': client_request_id}, format='json')

    def charge(self, liability_id, *, client_request_id='charge-1', client=None):
        return (client or self.reviewer_client).post(
            f'{COLLECTION_URL}/{liability_id}/charge/', {'client_request_id': client_request_id}, format='json')

    def release(self, liability_id, *, client_request_id='release-1', reason='不再赠单', client=None):
        return (client or self.reviewer_client).post(
            f'{COLLECTION_URL}/{liability_id}/release/',
            {'release_reason': reason, 'client_request_id': client_request_id}, format='json')

    def mark_performed(self, order):
        now = timezone.now()
        Order.objects.filter(pk=order.pk).update(status=Order.Status.IN_SERVICE, in_service_at=now)
        OrderWorkStint.objects.create(order=order, account=self.provider_account, started_at=now)
        order.refresh_from_db()
        return order


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
class GiftLiabilityApiTests(GiftLiabilityFixture, APITestCase):
    @classmethod
    def setUpClass(cls):
        cls._media_root = _media_root()
        cls._media_override = override_settings(MEDIA_ROOT=cls._media_root)
        cls._media_override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._media_override.disable()
        shutil.rmtree(cls._media_root, ignore_errors=True)

    def setUp(self):
        self.boss = make_user()
        self.boss_account = get_or_create_account_for_legacy_user(self.boss)
        self.provider, self.provider_account = self.make_provider_with_wallet()
        self.provider_wallet = Wallet.objects.get(account=self.provider_account)
        self.requester = self.make_staff(['order:refund', 'order:view'])
        self.reviewer = self.make_staff(['order:refund', 'order:view'])
        self.viewer = self.make_staff(['order:view'])
        self.requester_client = self.client_for(self.requester)
        self.reviewer_client = self.client_for(self.reviewer)
        self.viewer_client = self.client_for(self.viewer)

    def test_t154_register_approve_and_pre_service_charge_refused(self):
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        response = self.register(order)
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data']
        self.assertEqual(data['status'], OrderGiftLiability.Status.PENDING)
        self.assertEqual(data['amount_hundredths'], 2600)
        self.assertEqual(data['provider_account_id'], self.provider_account.pk)
        self.assertEqual(data['requested_by_id'], self.requester.pk)
        liability_id = data['id']
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)
        self.assertEqual(OrderGiftLiabilityEvent.objects.filter(liability_id=liability_id).count(), 1)
        self.assertEqual(AdminAuditLog.objects.filter(resource='order-gift-liability').count(), 1)

        self_review = self.review(liability_id, client=self.requester_client, client_request_id='self-review')
        self.assertEqual(self_review.status_code, 403, self_review.data)
        self.assertEqual(self_review.data['errorCode'], 'GIFT_LIABILITY_FORBIDDEN')
        self.assertEqual(OrderGiftLiability.objects.get(pk=liability_id).status,
                         OrderGiftLiability.Status.PENDING)

        approved = self.review(liability_id, client_request_id='review-approve')
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data['data']['status'], OrderGiftLiability.Status.APPROVED)
        self.assertEqual(approved.data['data']['reviewer_id'], self.reviewer.pk)
        self.assertIsNotNone(approved.data['data']['decided_at'])
        self.assertEqual(
            set(OrderGiftLiabilityEvent.objects.filter(liability_id=liability_id).values_list('kind', flat=True)),
            {'REGISTERED', 'APPROVED'})

        early = self.charge(liability_id, client_request_id='charge-before-service')
        self.assertEqual(early.status_code, 409, early.data)
        self.assertEqual(early.data['errorCode'], 'GIFT_LIABILITY_NOT_PERFORMED')
        row = OrderGiftLiability.objects.get(pk=liability_id)
        self.assertEqual(row.status, OrderGiftLiability.Status.APPROVED)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 0)

    def test_unperformed_cancelled_order_releases_without_charging(self):
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        registered = self.register(order, client_request_id='cancel-register')
        liability_id = registered.data['data']['id']
        self.assertEqual(self.review(liability_id, client_request_id='cancel-review').status_code, 200)
        Order.objects.filter(pk=order.pk).update(status=Order.Status.CANCELLED)
        before_events = OrderGiftLiabilityEvent.objects.filter(liability=liability_id).count()
        charge = self.charge(liability_id, client_request_id='cancel-charge')
        self.assertEqual(charge.status_code, 200, charge.data)
        self.assertEqual(charge.data['data']['status'], OrderGiftLiability.Status.RELEASED)
        self.assertFalse(charge.data['data']['charged'])
        self.assertEqual(charge.data['data']['release_reason'], '未接单/超时取消不扣人')
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 0)
        self.assertEqual(OrderGiftLiabilityEvent.objects.filter(
            liability_id=liability_id, kind=OrderGiftLiabilityEvent.Kind.RELEASED).count(), 1)
        retry = self.charge(liability_id, client_request_id='cancel-charge-2')
        self.assertEqual(retry.status_code, 409, retry.data)
        self.assertEqual(retry.data['errorCode'], 'GIFT_LIABILITY_CONFLICT')
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)
        self.assertEqual(OrderGiftLiabilityEvent.objects.filter(liability=liability_id).count(), before_events + 1)

        cancelled_order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        cancelled_id = self.register(cancelled_order, client_request_id='approve-cancel-register').data['data']['id']
        Order.objects.filter(pk=cancelled_order.pk).update(status=Order.Status.CANCELLED)
        approved = self.review(cancelled_id, client_request_id='approve-cancel-review')
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data['data']['status'], OrderGiftLiability.Status.RELEASED)
        self.assertEqual(approved.data['data']['release_reason'], '订单已取消/超时，未接单不扣人')

    def test_performed_then_cancelled_still_charges_and_shortfall_applies(self):
        order = self.make_gift_order(
            self.provider, self.provider_account, self.boss, self.boss_account, status=Order.Status.GRABBED)
        liability_id = self.register(order, client_request_id='perf-cancel-register').data['data']['id']
        self.assertEqual(self.review(liability_id, client_request_id='perf-cancel-review').status_code, 200)
        self.mark_performed(order)
        Order.objects.filter(pk=order.pk).update(status=Order.Status.CANCELLED)
        charged = self.charge(liability_id, client_request_id='perf-cancel-charge')
        self.assertEqual(charged.status_code, 200, charged.data)
        self.assertEqual(charged.data['data']['status'], OrderGiftLiability.Status.CHARGED)
        self.assertTrue(charged.data['data']['charged'])
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 2400)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 1)
        self.assertFalse(OrderGiftLiabilityEvent.objects.filter(
            liability_id=liability_id, kind=OrderGiftLiabilityEvent.Kind.RELEASED).exists())

        self.provider_wallet.balance = 1000
        self.provider_wallet.save(update_fields=['balance'])
        short_order = self.make_gift_order(
            self.provider, self.provider_account, self.boss, self.boss_account, status=Order.Status.GRABBED)
        short_id = self.register(short_order, client_request_id='perf-cancel-short-register').data['data']['id']
        self.assertEqual(self.review(short_id, client_request_id='perf-cancel-short-review').status_code, 200)
        self.mark_performed(short_order)
        Order.objects.filter(pk=short_order.pk).update(status=Order.Status.CANCELLED)
        short = self.charge(short_id, client_request_id='perf-cancel-short-charge')
        self.assertEqual(short.status_code, 409, short.data)
        self.assertEqual(short.data['errorCode'], 'GIFT_LIABILITY_SHORTFALL')
        self.assertEqual(short.data['data']['liability']['status'], OrderGiftLiability.Status.APPROVED)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 1000)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 1)
        self.assertTrue(OrderGiftLiabilityEvent.objects.filter(
            liability_id=short_id, kind=OrderGiftLiabilityEvent.Kind.SHORTFALL).exists())
        self.assertFalse(OrderGiftLiabilityEvent.objects.filter(
            liability_id=short_id, kind=OrderGiftLiabilityEvent.Kind.RELEASED).exists())
        self.provider_wallet.balance = 5000
        self.provider_wallet.save(update_fields=['balance'])
        retried = self.charge(short_id, client_request_id='perf-cancel-short-charge')
        self.assertEqual(retried.status_code, 200, retried.data)
        self.assertEqual(retried.data['data']['status'], OrderGiftLiability.Status.CHARGED)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 2400)

    def test_cancelled_after_performance_review_approves_normally(self):
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        liability_id = self.register(order, client_request_id='perf-cancel-approve-register').data['data']['id']
        self.mark_performed(order)
        Order.objects.filter(pk=order.pk).update(status=Order.Status.CANCELLED)
        approved = self.review(liability_id, client_request_id='perf-cancel-approve-review')
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(approved.data['data']['status'], OrderGiftLiability.Status.APPROVED)
        self.assertFalse(OrderGiftLiabilityEvent.objects.filter(
            liability_id=liability_id, kind=OrderGiftLiabilityEvent.Kind.RELEASED).exists())
        charge = self.charge(liability_id, client_request_id='perf-cancel-approve-charge')
        self.assertEqual(charge.status_code, 200, charge.data)
        self.assertEqual(charge.data['data']['status'], OrderGiftLiability.Status.CHARGED)

    def test_cancelled_without_performance_releases_on_review_and_charge(self):
        review_order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        review_id = self.register(review_order, client_request_id='no-perf-review-register').data['data']['id']
        Order.objects.filter(pk=review_order.pk).update(status=Order.Status.CANCELLED)
        reviewed = self.review(review_id, client_request_id='no-perf-review-decision')
        self.assertEqual(reviewed.status_code, 200, reviewed.data)
        self.assertEqual(reviewed.data['data']['status'], OrderGiftLiability.Status.RELEASED)
        self.assertEqual(reviewed.data['data']['release_reason'], '订单已取消/超时，未接单不扣人')

        charge_order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        charge_id = self.register(charge_order, client_request_id='no-perf-charge-register').data['data']['id']
        self.assertEqual(self.review(charge_id, client_request_id='no-perf-charge-review').status_code, 200)
        Order.objects.filter(pk=charge_order.pk).update(status=Order.Status.CANCELLED)
        charged = self.charge(charge_id, client_request_id='no-perf-charge-execute')
        self.assertEqual(charged.status_code, 200, charged.data)
        self.assertEqual(charged.data['data']['status'], OrderGiftLiability.Status.RELEASED)
        self.assertFalse(charged.data['data']['charged'])
        self.assertEqual(charged.data['data']['release_reason'], '未接单/超时取消不扣人')
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 0)

    def test_performed_charge_is_exact_and_idempotent(self):
        order = self.make_gift_order(
            self.provider, self.provider_account, self.boss, self.boss_account, status=Order.Status.GRABBED)
        liability_id = self.register(order, client_request_id='charge-register').data['data']['id']
        self.assertEqual(self.review(liability_id, client_request_id='charge-review').status_code, 200)
        self.mark_performed(order)
        charged = self.charge(liability_id, client_request_id='charge-once')
        self.assertEqual(charged.status_code, 200, charged.data)
        data = charged.data['data']
        self.assertEqual(data['status'], OrderGiftLiability.Status.CHARGED)
        self.assertTrue(data['charged'])
        self.assertFalse(data['replayed'])
        self.assertIsNotNone(data['charge_transaction_id'])
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 2400)
        tx = Transaction.objects.get(pk=data['charge_transaction_id'])
        self.assertEqual(tx.tx_type, Transaction.TxType.ADJUST)
        self.assertEqual(tx.amount, -2600)
        self.assertEqual(tx.coin_units_per_coin, 100)
        self.assertEqual((tx.balance_before, tx.balance_after), (5000, 2400))
        self.assertEqual(tx.order_id, order.pk)
        self.assertEqual(tx.operator_account_id, self.reviewer.pk)
        self.assertEqual(tx.status, Transaction.Status.SUCCESS)
        self.assertEqual(tx.remark, '赠单承担扣收')
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 1)
        row = OrderGiftLiability.objects.get(pk=liability_id)
        self.assertEqual(row.status, OrderGiftLiability.Status.CHARGED)
        self.assertEqual(row.charge_transaction_id, tx.pk)
        self.assertIsNotNone(row.charged_at)
        replay = self.charge(liability_id, client_request_id='charge-once')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(replay.data['data']['status'], OrderGiftLiability.Status.CHARGED)
        replay_other_key = self.charge(liability_id, client_request_id='charge-other-key')
        self.assertEqual(replay_other_key.status_code, 200, replay_other_key.data)
        self.assertTrue(replay_other_key.data['data']['replayed'])
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 2400)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 1)
        self.assertEqual(OrderGiftLiabilityEvent.objects.filter(
            liability_id=liability_id, kind=OrderGiftLiabilityEvent.Kind.CHARGED).count(), 1)

    def test_unauthorized_actor_has_no_writes(self):
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        before = (OrderGiftLiability.objects.count(), OrderGiftLiabilityEvent.objects.count(),
                  Transaction.objects.count(), self.provider_wallet.balance)
        denied_register = self.register(order, client=self.viewer_client, client_request_id='denied-register')
        self.assertEqual(denied_register.status_code, 403, denied_register.data)
        self.assertEqual(denied_register.data['errorCode'], 'GIFT_LIABILITY_FORBIDDEN')
        self.assertEqual((OrderGiftLiability.objects.count(), OrderGiftLiabilityEvent.objects.count(),
                          Transaction.objects.count(), self.provider_wallet.balance), before)
        liability_id = self.register(order, client_request_id='auth-register').data['data']['id']
        denied_review = self.review(liability_id, client=self.viewer_client, client_request_id='denied-review')
        self.assertEqual(denied_review.status_code, 403, denied_review.data)
        self.assertEqual(OrderGiftLiability.objects.get(pk=liability_id).status,
                         OrderGiftLiability.Status.PENDING)
        self.assertEqual(self.review(liability_id, client_request_id='auth-review').status_code, 200)
        self.mark_performed(order)
        count_events = OrderGiftLiabilityEvent.objects.count()
        denied_charge = self.charge(liability_id, client=self.viewer_client, client_request_id='denied-charge')
        self.assertEqual(denied_charge.status_code, 403, denied_charge.data)
        denied_release = self.release(liability_id, client=self.viewer_client, client_request_id='denied-release')
        self.assertEqual(denied_release.status_code, 403, denied_release.data)
        row = OrderGiftLiability.objects.get(pk=liability_id)
        self.assertEqual(row.status, OrderGiftLiability.Status.APPROVED)
        self.assertEqual(OrderGiftLiabilityEvent.objects.count(), count_events)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 0)

    def test_shortfall_is_recorded_and_retried_after_topup(self):
        self.provider_wallet.balance = 1000
        self.provider_wallet.save(update_fields=['balance'])
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        liability_id = self.register(order, client_request_id='short-register').data['data']['id']
        self.assertEqual(self.review(liability_id, client_request_id='short-review').status_code, 200)
        self.mark_performed(order)
        short = self.charge(liability_id, client_request_id='short-charge')
        self.assertEqual(short.status_code, 409, short.data)
        self.assertEqual(short.data['errorCode'], 'GIFT_LIABILITY_SHORTFALL')
        self.assertEqual(short.data['data']['shortfall']['required'], 2600)
        self.assertEqual(short.data['data']['shortfall']['available'], 1000)
        self.assertEqual(short.data['data']['liability']['status'], OrderGiftLiability.Status.APPROVED)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 1000)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 0)
        shortfall_event = OrderGiftLiabilityEvent.objects.get(
            liability_id=liability_id, kind=OrderGiftLiabilityEvent.Kind.SHORTFALL)
        self.assertEqual(shortfall_event.detail['required'], 2600)
        self.assertEqual(shortfall_event.detail['available'], 1000)
        detail = self.viewer_client.get(f'{COLLECTION_URL}/{liability_id}')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertTrue(detail.data['data']['pending_shortfall'])
        listed = self.viewer_client.get(COLLECTION_URL, {'order_id': order.pk})
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertTrue(listed.data['data']['list'][0]['pending_shortfall'])

        self.provider_wallet.balance = 5000
        self.provider_wallet.save(update_fields=['balance'])
        charged = self.charge(liability_id, client_request_id='short-charge')
        self.assertEqual(charged.status_code, 200, charged.data)
        self.assertEqual(charged.data['data']['status'], OrderGiftLiability.Status.CHARGED)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 2400)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 1)
        self.assertEqual(
            set(OrderGiftLiabilityEvent.objects.filter(liability_id=liability_id).values_list('kind', flat=True)),
            {'REGISTERED', 'APPROVED', 'SHORTFALL', 'CHARGED'})

    def test_non_convertible_amount_rejected_without_charging(self):
        self.provider_wallet.coin_units_per_coin = 10
        self.provider_wallet.balance = 5000
        self.provider_wallet.save(update_fields=['coin_units_per_coin', 'balance'])
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        liability_id = self.register(order, amount=2605, client_request_id='odd-register').data['data']['id']
        self.assertEqual(self.review(liability_id, client_request_id='odd-review').status_code, 200)
        self.mark_performed(order)
        result = self.charge(liability_id, client_request_id='odd-charge')
        self.assertEqual(result.status_code, 409, result.data)
        self.assertEqual(result.data['errorCode'], 'GIFT_LIABILITY_CONFLICT')
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 0)
        self.assertEqual(OrderGiftLiability.objects.get(pk=liability_id).status,
                         OrderGiftLiability.Status.APPROVED)

    def test_reject_cycle_change_and_request_id_conflicts(self):
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        liability_id = self.register(order, client_request_id='reject-register').data['data']['id']
        rejected = self.review(liability_id, decision='REJECT', client_request_id='reject-review', reason='凭证不足')
        self.assertEqual(rejected.status_code, 200, rejected.data)
        self.assertEqual(rejected.data['data']['status'], OrderGiftLiability.Status.REJECTED)
        self.assertEqual(rejected.data['data']['decision_reason'], '凭证不足')
        charge_rejected = self.charge(liability_id, client_request_id='reject-charge')
        self.assertEqual(charge_rejected.status_code, 409, charge_rejected.data)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)

        cycle_order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        cycle_id = self.register(cycle_order, client_request_id='cycle-register').data['data']['id']
        ClubAccount.objects.filter(pk=self.provider_account.pk).update(business_cycle=F('business_cycle') + 1)
        self.provider_account.refresh_from_db()
        cycle_review = self.review(cycle_id, client_request_id='cycle-review')
        self.assertEqual(cycle_review.status_code, 409, cycle_review.data)
        self.assertEqual(cycle_review.data['errorCode'], 'GIFT_LIABILITY_CONFLICT')
        self.assertEqual(OrderGiftLiability.objects.get(pk=cycle_id).status, OrderGiftLiability.Status.PENDING)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)

        ClubAccount.objects.filter(pk=self.provider_account.pk).update(
            business_cycle=F('business_cycle') - 1)
        self.assertEqual(self.review(cycle_id, client_request_id='cycle-review-2').status_code, 200)
        self.mark_performed(cycle_order)
        ClubAccount.objects.filter(pk=self.provider_account.pk).update(business_cycle=F('business_cycle') + 1)
        cycle_charge = self.charge(cycle_id, client_request_id='cycle-charge')
        self.assertEqual(cycle_charge.status_code, 409, cycle_charge.data)
        self.assertEqual(OrderGiftLiability.objects.get(pk=cycle_id).status,
                         OrderGiftLiability.Status.APPROVED)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 5000)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 0)
        ClubAccount.objects.filter(pk=self.provider_account.pk).update(
            business_cycle=F('business_cycle') - 1)
        self.assertEqual(self.charge(cycle_id, client_request_id='cycle-charge-ok').status_code, 200)

        self.provider_wallet.balance = 5000
        self.provider_wallet.save(update_fields=['balance'])
        same_order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        first = self.register(same_order, client_request_id='same-key', amount=2600)
        replay = self.register(same_order, client_request_id='same-key', amount=2600)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data['data']['id'], first.data['data']['id'])
        self.assertEqual(OrderGiftLiability.objects.filter(order=same_order).count(), 1)
        conflict = self.register(same_order, client_request_id='same-key', amount=1000)
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(conflict.data['errorCode'], 'GIFT_LIABILITY_CONFLICT')
        other_staff = self.make_staff(['order:refund'])
        conflict_actor = self.register(same_order, client_request_id='same-key', amount=2600,
                                       client=self.client_for(other_staff))
        self.assertEqual(conflict_actor.status_code, 409, conflict_actor.data)

        same_liability = first.data['data']['id']
        self.assertEqual(self.review(same_liability, client_request_id='rev-key', reason='同意').status_code, 200)
        replay_review = self.review(same_liability, client_request_id='rev-key', reason='同意')
        self.assertEqual(replay_review.status_code, 200, replay_review.data)
        self.assertEqual(OrderGiftLiabilityEvent.objects.filter(
            liability_id=same_liability, kind=OrderGiftLiabilityEvent.Kind.APPROVED).count(), 1)
        second_order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        second_id = self.register(second_order, client_request_id='second-register').data['data']['id']
        reused = self.review(second_id, client_request_id='rev-key', reason='同意')
        self.assertEqual(reused.status_code, 409, reused.data)
        self.assertEqual(reused.data['errorCode'], 'GIFT_LIABILITY_CONFLICT')

    def test_release_permissions_and_states(self):
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        liability_id = self.register(order, client_request_id='release-register').data['data']['id']
        released = self.release(liability_id, client_request_id='release-now', reason='无需赠单')
        self.assertEqual(released.status_code, 200, released.data)
        self.assertEqual(released.data['data']['status'], OrderGiftLiability.Status.RELEASED)
        self.assertEqual(released.data['data']['release_reason'], '无需赠单')
        replay = self.release(liability_id, client_request_id='release-now', reason='无需赠单')
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertEqual(OrderGiftLiabilityEvent.objects.filter(
            liability_id=liability_id, kind=OrderGiftLiabilityEvent.Kind.RELEASED).count(), 1)
        self.assertEqual(self.charge(liability_id, client_request_id='released-charge').status_code, 409)

        charge_order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        charged_id = self.register(charge_order, client_request_id='charged-register').data['data']['id']
        self.assertEqual(self.review(charged_id, client_request_id='charged-review').status_code, 200)
        self.mark_performed(charge_order)
        self.assertEqual(self.charge(charged_id, client_request_id='charged-charge').status_code, 200)
        release_charged = self.release(charged_id, client_request_id='charged-release')
        self.assertEqual(release_charged.status_code, 409, release_charged.data)
        self.assertEqual(release_charged.data['errorCode'], 'GIFT_LIABILITY_CONFLICT')

    def test_list_filters_detail_viewer_permission_and_input_validation(self):
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        liability_id = self.register(order, client_request_id='list-register').data['data']['id']
        listed = self.viewer_client.get(COLLECTION_URL, {
            'order_id': order.pk, 'provider_account_id': self.provider_account.pk, 'status': 'PENDING',
            'page': 1, 'page_size': 10,
        })
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data['data']['total'], 1)
        self.assertEqual(listed.data['data']['list'][0]['id'], liability_id)
        detail = self.viewer_client.get(f'{COLLECTION_URL}/{liability_id}')
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual([event['kind'] for event in detail.data['data']['events']], ['REGISTERED'])
        missing = self.viewer_client.get(f'{COLLECTION_URL}/999999')
        self.assertEqual(missing.status_code, 404, missing.data)
        forbidden_list = self.requester_client.get(COLLECTION_URL)
        self.assertEqual(forbidden_list.status_code, 200)
        no_perm = self.make_staff([])
        self.assertEqual(self.client_for(no_perm).get(COLLECTION_URL).status_code, 403)
        self.assertEqual(self.client_for(no_perm).get(f'{COLLECTION_URL}/{liability_id}').status_code, 403)
        bad_int = self.register(order, amount=True, client_request_id='bad-bool')
        self.assertEqual(bad_int.status_code, 400, bad_int.data)
        self.assertEqual(bad_int.data['errorCode'], 'GIFT_LIABILITY_INVALID')
        bad_float = self.register(order, amount=26.5, client_request_id='bad-float')
        self.assertEqual(bad_float.status_code, 400, bad_float.data)
        bad_blank = self.register(order, reference='  ', client_request_id='bad-ref')
        self.assertEqual(bad_blank.status_code, 400, bad_blank.data)
        bad_fields = self.requester_client.post(COLLECTION_URL, {'order_id': order.pk}, format='json')
        self.assertEqual(bad_fields.status_code, 400, bad_fields.data)
        bad_status_filter = self.viewer_client.get(COLLECTION_URL, {'status': 'UNKNOWN'})
        self.assertEqual(bad_status_filter.status_code, 400, bad_status_filter.data)

    def test_gift_snapshot_and_in_service_registration_refused(self):
        gift_order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        Order.objects.filter(pk=gift_order.pk).update(is_gift_snapshot=True)
        gift_order.refresh_from_db()
        refused = self.register(gift_order, client_request_id='gift-snapshot')
        self.assertEqual(refused.status_code, 409, refused.data)
        self.assertEqual(OrderGiftLiability.objects.count(), 0)

        service_order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        Order.objects.filter(pk=service_order.pk).update(
            status=Order.Status.IN_SERVICE, in_service_at=timezone.now())
        service_order.refresh_from_db()
        refused_service = self.register(service_order, client_request_id='in-service')
        self.assertEqual(refused_service.status_code, 409, refused_service.data)
        self.assertEqual(OrderGiftLiability.objects.count(), 0)

    def test_disallowed_provider_account_refused(self):
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        refused = self.register(order, client_request_id='boss-provider',
                                provider_account=self.boss_account)
        self.assertEqual(refused.status_code, 409, refused.data)
        self.assertEqual(OrderGiftLiability.objects.count(), 0)



@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
@skipUnless('store_b' in settings.DATABASES, 'requires two isolated store databases')
class GiftLiabilityStoreIsolationTests(GiftLiabilityFixture, TestCase):
    databases = {'default', 'store_b'} if 'store_b' in settings.DATABASES else {'default'}

    @classmethod
    def setUpClass(cls):
        cls._media_root = _media_root()
        cls._media_override = override_settings(MEDIA_ROOT=cls._media_root)
        cls._media_override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._media_override.disable()
        shutil.rmtree(cls._media_root, ignore_errors=True)

    def test_other_store_accounts_cannot_register_approve_or_view(self):
        original = resolve_store()
        branch = xinan_store()
        with store_context(original):
            boss = make_user()
            boss_account = get_or_create_account_for_legacy_user(boss)
            provider, provider_account = self.make_provider_with_wallet()
            staff = self.make_staff(['order:refund', 'order:view'])
            order = self.make_gift_order(provider, provider_account, boss, boss_account)
            own_client = self.client_for(staff)
            own_client.defaults['HTTP_HOST'] = 'sl.esports.club'
            branch_register_id = None
        with store_context(branch):
            branch_boss = make_user()
            branch_boss_account = get_or_create_account_for_legacy_user(branch_boss)
            branch_provider, branch_provider_account = self.make_provider_with_wallet()
            branch_staff = self.make_staff(['order:refund', 'order:view'])
            branch_order = self.make_gift_order(
                branch_provider, branch_provider_account, branch_boss, branch_boss_account)
            branch_client = self.client_for(branch_staff)
            branch_client.defaults['HTTP_HOST'] = 'xa.esports.club'
            branch_token = issue_account_tokens(branch_staff)[0]
            branch_register_id = branch_client.post(COLLECTION_URL, {
                'order_id': branch_order.pk, 'provider_account_id': branch_provider_account.pk,
                'amount_hundredths': 2600, 'offline_reference': 'BRANCH-001',
                'reason': '兴安赠单登记', 'client_request_id': 'branch-register',
            }, format='json').data['data']['id']
        with store_context(original):
            own_list = own_client.get(COLLECTION_URL)
            self.assertEqual(own_list.status_code, 200, own_list.data)
            self.assertEqual(own_list.data['data']['total'], 0)
            cross_detail = own_client.get(f'{COLLECTION_URL}/{branch_register_id}')
            self.assertEqual(cross_detail.status_code, 404, cross_detail.data)
            self.assertEqual(cross_detail.data['errorCode'], 'GIFT_LIABILITY_NOT_FOUND')
            foreign_token_client = APIClient()
            foreign_token_client.credentials(HTTP_AUTHORIZATION='Bearer ' + branch_token)
            foreign_token_client.defaults['HTTP_HOST'] = 'sl.esports.club'
            denied = foreign_token_client.post(COLLECTION_URL, {
                'order_id': order.pk, 'provider_account_id': provider_account.pk,
                'amount_hundredths': 2600, 'offline_reference': 'FOREIGN-001',
                'reason': '异店登记', 'client_request_id': 'foreign-register',
            }, format='json')
            self.assertEqual(denied.status_code, 401, denied.data)
            self.assertEqual(OrderGiftLiability.objects.filter(order=order).count(), 0)
            with self.assertRaises(GiftLiabilityForbidden):
                register_gift_liability(
                    actor=branch_staff, order_id=order.pk, provider_account_id=provider_account.pk,
                    amount_hundredths=2600, offline_reference='FOREIGN-002',
                    reason='异店直接调用', client_request_id='foreign-direct')
        with store_context(branch):
            self.assertEqual(OrderGiftLiability.objects.get(pk=branch_register_id).order_id, branch_order.pk)


@skipUnless(connection.vendor == 'mysql', 'requires real MySQL row locks')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'])
class GiftLiabilityMySQLConcurrencyTests(GiftLiabilityFixture, APITransactionTestCase):
    def setUp(self):
        self.boss = make_user()
        self.boss_account = get_or_create_account_for_legacy_user(self.boss)
        self.provider, self.provider_account = self.make_provider_with_wallet()
        self.provider_wallet = Wallet.objects.get(account=self.provider_account)
        self.requester = self.make_staff(['order:refund', 'order:view'])
        self.reviewer = self.make_staff(['order:refund', 'order:view'])
        self.requester_client = self.client_for(self.requester)
        self.reviewer_client = self.client_for(self.reviewer)

    def _parallel(self, worker, count):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        barrier = Barrier(count)

        def run(index):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return worker(index)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=count) as pool:
            return list(pool.map(run, range(count)))

    def test_concurrent_registration_for_one_order_has_one_winner(self):
        order = self.make_gift_order(self.provider, self.provider_account, self.boss, self.boss_account)
        token = issue_account_tokens(self.requester)[0]

        def register(index):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
            response = client.post(COLLECTION_URL, {
                'order_id': order.pk, 'provider_account_id': self.provider_account.pk,
                'amount_hundredths': 2600, 'offline_reference': f'RACE-{index}',
                'reason': '并发赠单登记', 'client_request_id': f'race-register-{index}',
            }, format='json')
            return response.status_code, response.data.get('errorCode')

        results = self._parallel(register, 2)
        self.assertEqual(sorted(status for status, _ in results), [200, 409], results)
        self.assertEqual([code for status, code in results if status == 409], ['GIFT_LIABILITY_CONFLICT'])
        self.assertEqual(OrderGiftLiability.objects.filter(order=order).count(), 1)
        self.assertEqual(OrderGiftLiabilityEvent.objects.filter(liability__order=order).count(), 1)

    def test_concurrent_charge_debits_once_and_replays_original_result(self):
        order = self.make_gift_order(
            self.provider, self.provider_account, self.boss, self.boss_account, status=Order.Status.GRABBED)
        liability_id = self.register(order, client_request_id='race-register').data['data']['id']
        self.assertEqual(self.review(liability_id, client_request_id='race-review').status_code, 200)
        now = timezone.now()
        Order.objects.filter(pk=order.pk).update(status=Order.Status.IN_SERVICE, in_service_at=now)
        OrderWorkStint.objects.create(order=order, account=self.provider_account, started_at=now)
        token = issue_account_tokens(self.reviewer)[0]

        def charge(index):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
            response = client.post(f'{COLLECTION_URL}/{liability_id}/charge/',
                                   {'client_request_id': f'race-charge-{index}'}, format='json')
            data = response.data.get('data') or {}
            return response.status_code, data.get('replayed'), data.get('charged')

        results = self._parallel(charge, 2)
        self.assertEqual([status for status, _, _ in results], [200, 200], results)
        self.assertEqual(sorted((replayed, charged) for _, replayed, charged in results),
                         [(False, True), (True, True)], results)
        self.provider_wallet.refresh_from_db()
        self.assertEqual(self.provider_wallet.balance, 2400)
        self.assertEqual(Transaction.objects.filter(wallet=self.provider_wallet).count(), 1)
        self.assertEqual(OrderGiftLiabilityEvent.objects.filter(
            liability_id=liability_id, kind=OrderGiftLiabilityEvent.Kind.CHARGED).count(), 1)
