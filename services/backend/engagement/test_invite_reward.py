from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier, Event
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from club_accounts.services import get_or_create_account_for_legacy_user
from console.test_invite_attribution_lookup import LookupFixture
from console.invite_referral_binding import AUDIT_RESOURCE
from console.models import AdminAuditLog
from console.test_invite_referral_binding import (
    ADMIN_HOST, FIRST_HOST, SECOND_HOST, SHARE_URL, _boss, _client, _legacy, _payload, _profile, _staff, _store,
)
from orders.models import Order
from orders.tests.factories import make_provider, make_service
from orders.tests.test_direct_payment_fee_contract import FeeFixture
from orders.tests import test_store_card_order_payment as card_fixture
from orders.tests.test_release_flow import screenshot, settlement_time
from stores.context import store_context
from support.models import SupportContactCard
from wallet.models import IdempotencyKey, ProviderReport, SystemConfig, Transaction
from wallet.services import claim_idempotency_key, get_wallet
from wallet.test_store_card_issuance import StoreCardIssuanceFixtures, store_card_test_settings

from .confirmation import aftersale_deadline, process_order
from .invite_reward import (
    CARD_PAYMENT_CUTOFF, PAYMENT_CUTOFF, POINT_KIND, InviteRewardConflict, _payment_candidates, award_invite_reward,
)
from .models import InviteRewardReceipt, InviteRewardRuleVersion, MemberProfile, PointFundingLot, PointLedger, RetirementAudit
from .tasks import award_invite_rewards


RULE_URL = '/api/admin/club-config/invite-reward/'


@skipUnless(settings.ISOLATED_CONTROL_PLANE and {'store_a', 'store_b'} <= settings.DATABASES.keys(),
            'Requires two isolated store databases')
@override_settings(
    ALLOWED_HOSTS=[ADMIN_HOST, FIRST_HOST, SECOND_HOST],
    LEGACY_FORCE_AUTH_COMPAT=False, LOGIN_OTP_REQUIRED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
    REQUIRE_ORDER_EVIDENCE_IMAGES=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    ORDINARY_SERVICE_FUNDING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
    ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
    NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
)
class InviteRewardTests(LookupFixture, TransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} if settings.ISOLATED_CONTROL_PLANE else {'default'}
    reset_sequences = True

    def result(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def invite(self, slug='shenglang', alias='store_a', host=FIRST_HOST, *, with_balance=True):
        store = _store(slug, alias)
        operator, _, _, buyer, inviter, _, reference = self.bind(store, host)
        with store_context(store):
            if with_balance:
                self.seed_principal(buyer)
            buyer_client = _client(buyer, host)
            editor, _, editor_role = _staff('engagement:view', 'engagement:edit')
            finance, staff, _ = _staff('order:view', 'order:refund', 'support:edit')
            contact = SupportContactCard.objects.create(name='隔离经办', staff_account=staff,
                wecom_corp_id='wwtest', wecom_service_url='https://work.weixin.qq.com/kfid/kf-test')
            service = make_service(price=1000, commission_rate=20)
        return SimpleNamespace(store=store, host=host, buyer=buyer_client, buyer_account=buyer,
                               inviter=inviter, editor=editor, editor_role=editor_role, operator=operator,
                               finance=finance, service=service, contact=contact, reference_id=reference['reference_id'])

    def seed_principal(self, buyer):
        legacy = get_user_model().objects.get(username=buyer.username)
        wallet = get_wallet(user=legacy, account=buyer)
        wallet.balance = 4000
        wallet.save(update_fields=['balance'])
        PointFundingLot.objects.create(account=buyer, source_key='qa-opening-principal', kind='PREPAID', remaining=4000)

    def configure(self, sample, expected=0, minimum=9000, points=250, key='config-one'):
        return self.result(sample.editor.put(RULE_URL, {
            'expected_version': expected, 'minimum_net_coin_hundredths': minimum,
            'reward_point_hundredths': points, 'client_request_id': key,
        }, format='json'))['version']

    def pay(self, sample, key, *, service=None):
        with store_context(sample.store):
            legacy_provider = make_provider(deposit_mode='CASH', deposit_paid=40000)
            provider = get_or_create_account_for_legacy_user(legacy_provider)
            profile = legacy_provider.escort_profile
            profile.account = provider
            profile.save(update_fields=['account'])
            player = _client(provider, sample.host)
        created = self.result(sample.buyer.post('/api/orders/create/', {
            'service_id': (service or sample.service).pk, 'provider_id': provider.pk, 'support_contact_id': sample.contact.pk,
            'client_request_id': key,
        }, format='json'))
        with store_context(sample.store):
            order = Order.objects.get(pk=created['id'])
            self.assertEqual(order.inviter_account_id, sample.inviter.pk)
            self.assertEqual(order.inviter_commission_rate_snapshot, 0)
            payment = order.transactions.get(tx_type='PAY', status='SUCCESS')
        return SimpleNamespace(id=order.pk, payment=payment, provider=provider, player=player)

    def complete(self, sample, paid):
        self.start(paid)
        self.result(paid.player.post(f'/api/orders/orders/{paid.id}/complete/',
                                    {'completion_image': screenshot()}, format='multipart'))
        return self.ready_at(sample, paid)

    def start(self, paid):
        self.result(paid.player.post(f'/api/orders/orders/{paid.id}/start/',
                                    {'entry_image': screenshot()}, format='multipart'))

    def ready_at(self, sample, paid):
        with store_context(sample.store):
            order = Order.objects.get(pk=paid.id)
            self.assertEqual(order.status, Order.Status.COMPLETED)
            return aftersale_deadline(order) + timedelta(seconds=1)

    def full_refund(self, sample, paid, key):
        url = f'/api/admin/orders/{paid.id}/'
        preview = self.result(sample.finance.get(url + 'refund-preview/'))
        return self.result(sample.finance.post(url + 'refund/', {
            'reason': '隔离退款凭证核对', 'client_request_id': key, 'plan_token': preview['plan_token'],
        }, format='json'))

    def partial_refund(self, sample, paid, *, refund_units=300, retained_units=500):
        self.start(paid)
        case = self.result(sample.finance.post('/api/admin/aftersales/open-negotiation/', {
            'order_id': paid.id, 'affected_provider_account_ids': [paid.provider.pk],
            'reason': '隔离协商部分退款', 'client_request_id': 'part-case',
        }, format='json'))
        case_url = f"/api/admin/aftersales/{case['id']}/"
        proposal = self.result(sample.finance.post(case_url + 'negotiation-proposal/', {
            'request_id': 'part-proposal', 'expected_version': 0, 'refund_units': refund_units,
            'provider_terms': [{'account_id': paid.provider.pk, 'retained_units': retained_units}],
            'explanation': '按双方确认的金额退款',
        }, format='json'))
        for client in (sample.buyer, paid.player):
            self.result(client.post(f'/api/orders/orders/{paid.id}/negotiation-proposal/', {
                'proposal_id': proposal['id'], 'accepted': True,
            }, format='json'))
        self.result(sample.finance.post(case_url + 'negotiation-execution/', {
            'proposal_id': proposal['id'], 'client_request_id': 'partial-refund',
        }, format='json'))
        return self.ready_at(sample, paid)

    def test_waits_for_first_then_uses_second_payments_version_after_full_refund(self):
        sample = self.invite()
        self.assertEqual(self.result(sample.editor.get(RULE_URL))['version'], 0)
        first_version = self.configure(sample)
        first = self.pay(sample, 'first-order')
        second_version = self.configure(sample, first_version, points=500, key='config-two')
        second = self.pay(sample, 'second-order')
        self.configure(sample, second_version, minimum=11000, points=750, key='config-three')
        due = self.complete(sample, second)
        request_id = f'auto:invite-reward:{sample.reference_id}'

        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            waiting = award_invite_reward(sample.reference_id, request_id)
            self.assertEqual((waiting.state, waiting.order_id), ('WAITING', first.id))
            with transaction.atomic(using=sample.store.database_alias):
                Transaction.objects.filter(pk=first.payment.pk).update(status='PENDING')
                missing = award_invite_reward(sample.reference_id, request_id)
                self.assertEqual((missing.state, missing.order_id), ('REVIEW', first.id))
                transaction.set_rollback(True, using=sample.store.database_alias)
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())

        self.full_refund(sample, first, 'cancel-first')
        with store_context(sample.store), transaction.atomic(using=sample.store.database_alias):
            self.assertTrue(claim_idempotency_key(
                account=sample.inviter, request_id=f'invite-reward:{sample.reference_id}', scope='order.create',
            ))
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            self.assertEqual(award_invite_rewards(), 1)
            self.assertEqual(award_invite_rewards(), 0)
            replay = award_invite_reward(sample.reference_id, request_id)
            self.assertEqual((replay.state, replay.order_id, replay.receipt.rule_id), ('REPLAYED', second.id, second_version))
            self.assertEqual((replay.receipt.ledger.amount, replay.receipt.request.request_id), (500, request_id))
            self.assertEqual(replay.receipt.paid_coin_hundredths, 10000)
            refund = Order.objects.get(pk=first.id).refund_records.get()
            self.assertEqual(replay.receipt.earlier_payments, [{
                'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': first_version,
                'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 10000,
                'refund_ids': [refund.pk], 'reason': 'FULLY_REFUNDED_CANCELLATION',
            }])
            self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, 500)
            with self.assertRaises(InviteRewardConflict):
                award_invite_reward(sample.reference_id, 'different-request')
            self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)

    def test_paid_first_offer_waits_and_wins_under_its_original_rule(self):
        sample = self.invite()
        original = self.configure(sample, minimum=10000)
        with store_context(sample.store):
            offer = make_service(experience_kind='NEW_FIRST', service_type='EXPERIENCE', platform='PC', price=1000)
        first = self.pay(sample, 'first-offer', service=offer)
        # A later publication can have exactly the debit's wall-clock timestamp.
        with patch('django.utils.timezone.now', return_value=first.payment.created_at):
            self.configure(sample, original, minimum=1000, points=500, key='later-rule')
        later = self.pay(sample, 'ordinary-after-offer')
        due = self.complete(sample, later)
        key = f'auto:invite-reward:{sample.reference_id}'
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            self.assertEqual(award_invite_rewards(), 0)
            waiting = award_invite_reward(sample.reference_id, key)
            self.assertEqual((waiting.state, waiting.order_id), ('WAITING', first.id))
        due = self.complete(sample, first)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            change = AdminAuditLog.objects.get(resource='invite-reward-rule', object_id=str(original))
            with transaction.atomic(using=sample.store.database_alias):
                prior = dict(change.request_body)
                prior.pop(PAYMENT_CUTOFF)
                AdminAuditLog.objects.filter(pk=change.pk).update(request_body=prior)
                self.assertEqual(award_invite_reward(sample.reference_id, key).state, 'REVIEW')
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                transaction.set_rollback(True, using=sample.store.database_alias)
            self.assertEqual(award_invite_rewards(), 1)
            receipt = award_invite_reward(sample.reference_id, key).receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount, receipt.earlier_payments),
                             (first.payment.pk, original, 250, []))
            self.assertEqual(award_invite_rewards(), 0)

    def pay_across_wallet_clock_rollback(self, first_minimum):
        sample = self.invite()
        original = self.configure(sample, minimum=first_minimum)
        anchor = timezone.now() + timedelta(seconds=5)
        with patch('django.utils.timezone.now', return_value=anchor + timedelta(seconds=2)):
            first = self.pay(sample, 'first-wallet-order')
        with patch('django.utils.timezone.now', return_value=anchor + timedelta(seconds=3)):
            revised = self.configure(sample, original, minimum=10000, points=500, key='later-wallet-rule')
        with patch('django.utils.timezone.now', return_value=anchor + timedelta(seconds=1)):
            second = self.pay(sample, 'second-wallet-order')
        self.assertEqual(first.payment.wallet_id, second.payment.wallet_id)
        self.assertLess(first.payment.pk, second.payment.pk)
        self.assertEqual(first.payment.balance_after, second.payment.balance_before)
        self.assertGreater(first.payment.created_at, second.payment.created_at)
        return sample, first, second, original, revised, anchor + timedelta(seconds=4)

    def test_wallet_clock_rollback_waits_for_first_payment_and_uses_its_original_rule(self):
        sample, first, second, original, _, completion_time = self.pay_across_wallet_clock_rollback(10000)
        key = f'auto:invite-reward:{sample.reference_id}'
        with patch('django.utils.timezone.now', return_value=completion_time):
            due = self.complete(sample, second)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.order_id), ('WAITING', first.id))
            with transaction.atomic(using=sample.store.database_alias):
                Transaction.objects.filter(pk=first.payment.pk).update(
                    balance_before=first.payment.balance_before + 1, balance_after=first.payment.balance_after + 1,
                )
                self.assertEqual(award_invite_reward(sample.reference_id, key).state, 'REVIEW')
                self.assertFalse(InviteRewardReceipt.objects.exists())
                transaction.set_rollback(True, using=sample.store.database_alias)
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
        with patch('django.utils.timezone.now', return_value=completion_time + timedelta(seconds=1)):
            due = self.complete(sample, first)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.order_id), ('AWARDED', first.id))
            receipt = decision.receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount, receipt.earlier_payments),
                             (first.payment.pk, original, 250, []))
            replay = award_invite_reward(sample.reference_id, key)
            self.assertEqual((replay.state, replay.receipt.pk), ('REPLAYED', receipt.pk))
            self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)

    def test_wallet_clock_rollback_advances_after_first_payment_is_below_its_original_minimum(self):
        sample, first, second, original, revised, completion_time = self.pay_across_wallet_clock_rollback(11000)
        key = f'auto:invite-reward:{sample.reference_id}'
        with patch('django.utils.timezone.now', return_value=completion_time):
            due = self.complete(sample, second)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.order_id), ('WAITING', first.id))
            self.assertFalse(InviteRewardReceipt.objects.exists())
        with patch('django.utils.timezone.now', return_value=completion_time + timedelta(seconds=1)):
            due = self.complete(sample, first)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.order_id), ('AWARDED', second.id))
            receipt = decision.receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount),
                             (second.payment.pk, revised, 500))
            self.assertEqual(receipt.earlier_payments, [{
                'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': original,
                'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 0,
                'refund_ids': [], 'reason': 'BELOW_MINIMUM',
            }])

    def test_registration_uses_original_payment_time_instead_of_order_creation(self):
        sample = self.invite()
        original = self.configure(sample)
        early = self.pay(sample, 'early-order')
        later = self.pay(sample, 'later-order')
        due = self.complete(sample, later)
        key = f'auto:invite-reward:{sample.reference_id}'
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            binding = AdminAuditLog.objects.get(resource=AUDIT_RESOURCE)
            before = binding.created_at - timedelta(seconds=2)
            # Model the retained order drafted before registration. Keep its actual
            # successful buyer PAY, so its original position remains observable.
            Order.objects.filter(pk=early.id).update(created_at=before, inviter_id=None, inviter_account_id=None)
            pending = award_invite_reward(sample.reference_id, key)
            self.assertEqual((pending.state, pending.order_id), ('WAITING', early.id))
            with transaction.atomic(using=sample.store.database_alias):
                Transaction.objects.filter(pk=early.payment.pk).update(created_at=before+timedelta(seconds=1))
                receipt = award_invite_reward(sample.reference_id, key).receipt
                self.assertEqual((receipt.payment_id, receipt.earlier_payments), (later.payment.pk, []))
                transaction.set_rollback(True, using=sample.store.database_alias)
        due = self.complete(sample, early)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.receipt.payment_id, decision.receipt.rule_id),
                             ('AWARDED', early.payment.pk, original))

    @skipUnless(connection.vendor == 'mysql', 'Requires independent InnoDB transactions')
    @override_settings(BOSS_FUNDING_SELECTION_ENABLED=False, ORDINARY_SERVICE_FUNDING_ENABLED=False)
    def test_rule_publication_and_couponless_payment_in_both_commit_orders(self):
        def run(sample, action, callback=None):
            close_old_connections()
            try:
                if callback is None:
                    return action()
                with connections[sample.store.database_alias].execute_wrapper(callback):
                    return action()
            finally:
                close_old_connections()

        for config_first, slug, alias, host in ((False, 'shenglang', 'store_a', FIRST_HOST),
                                                (True, 'xinan', 'store_b', SECOND_HOST)):
            with self.subTest(store=slug):
                sample = self.invite(slug, alias, host)
                old = self.configure(sample, minimum=10000)
                with store_context(sample.store):
                    offer = make_service(experience_kind='NEW_FIRST', service_type='EXPERIENCE',
                                         platform='PC', price=1000)
                held, resume, attempted = Event(), Event(), Event()
                before_debit = []
                model = InviteRewardRuleVersion if config_first else Transaction
                original_create = model.objects.create

                def hold(**kwargs):
                    result = original_create(**kwargs)
                    if config_first or kwargs.get('tx_type') == Transaction.TxType.PAY:
                        held.set()
                        self.assertTrue(resume.wait(12))
                    return result

                def observe(execute, sql, params, many, context):
                    if 'engagement_cluboperationconfig' in sql and 'FOR UPDATE' in sql.upper():
                        before_debit.append('rules')
                        attempted.set()
                    elif 'INSERT INTO' in sql.upper() and 'wallet_transaction' in sql:
                        before_debit.append('debit')
                        attempted.set()
                    return execute(sql, params, many, context)

                def pay():
                    return self.pay(sample, 'no-coupon', service=offer)

                def publish():
                    return self.configure(sample, old, minimum=10000, points=500, key='second-rule')

                first, second = (publish, pay) if config_first else (pay, publish)
                with ThreadPoolExecutor(2) as pool, patch.object(model.objects, 'create', side_effect=hold):
                    leading = pool.submit(run, sample, first)
                    try:
                        self.assertTrue(held.wait(12))
                        following = pool.submit(run, sample, second, observe)
                        self.assertTrue(attempted.wait(12))
                        self.assertEqual(before_debit[0], 'rules')
                    finally:
                        resume.set()
                    first_result, second_result = leading.result(20), following.result(20)
                new, paid = (first_result, second_result) if config_first else (second_result, first_result)
                due = self.complete(sample, paid)
                with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
                    cutoff = InviteRewardRuleVersion.objects.get(pk=new).request.response[PAYMENT_CUTOFF]
                    self.assertEqual(paid.payment.pk > cutoff, config_first)
                    decision = award_invite_reward(sample.reference_id, f'auto:invite-reward:{sample.reference_id}')
                    self.assertEqual((decision.receipt.rule_id, decision.receipt.ledger.amount),
                                     (new, 500) if config_first else (old, 250))

    def test_paid_daily_offer_needs_verified_payment_before_advancing(self):
        sample = self.invite()
        original = self.configure(sample, minimum=5001)
        with store_context(sample.store):
            daily = make_service(experience_kind='DAILY', service_type='EXPERIENCE', platform='PC', price=500)
        first = self.pay(sample, 'daily-before-ordinary', service=daily)
        later_version = self.configure(sample, original, minimum=10000, points=500, key='second-rule')
        later = self.pay(sample, 'later-ordinary')
        self.configure(sample, later_version, minimum=11000, points=800, key='third-rule')
        due = max(self.complete(sample, later), self.complete(sample, first))
        key = f'auto:invite-reward:{sample.reference_id}'
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            with transaction.atomic(using=sample.store.database_alias):
                Transaction.objects.filter(pk=first.payment.pk).update(status='PENDING')
                self.assertEqual(award_invite_rewards(), 0)
                pending = award_invite_reward(sample.reference_id, key)
                self.assertEqual((pending.state, pending.order_id), ('REVIEW', first.id))
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                transaction.set_rollback(True, using=sample.store.database_alias)
            self.assertEqual(award_invite_rewards(), 1)
            receipt = award_invite_reward(sample.reference_id, key).receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount),
                             (later.payment.pk, later_version, 500))
            self.assertEqual(receipt.earlier_payments, [{
                'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': original,
                'paid_coin_hundredths': 5000, 'refunded_coin_hundredths': 0, 'refund_ids': [],
                'reason': 'BELOW_MINIMUM',
            }])

    def test_negotiated_provider_debit_is_verified_separately_from_customer_refund(self):
        sample = self.invite()
        original = self.configure(sample, minimum=1001)
        first = self.pay(sample, 'provider-bears-part')
        later_version = self.configure(sample, original, minimum=10000, points=500, key='later-rule')
        later = self.pay(sample, 'ordinary-after-refund')
        with store_context(sample.store):
            legacy_provider = get_user_model().objects.get(username=first.provider.username)
            wallet = get_wallet(user=legacy_provider, account=first.provider)
            wallet.balance = 100
            wallet.save(update_fields=['balance'])
        due = max(self.complete(sample, later), self.partial_refund(sample, first, refund_units=900, retained_units=0))
        key = f'auto:invite-reward:{sample.reference_id}'
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            refund = Order.objects.get(pk=first.id).refund_records.get()
            execution = refund.negotiation_execution
            credit = execution.customer_transaction
            share = execution.shares.get()
            debit = share.wallet_transaction
            self.assertEqual((credit.wallet_id, credit.amount), (first.payment.wallet_id, 900))
            self.assertEqual((debit.wallet_id, debit.amount, share.pending_deduction), (wallet.pk, -100, 800))
            for row, wrong in ((debit, {'operator_account_id': None}), (debit, {'status': 'PENDING'}),
                               (debit, {'coin_units_per_coin': 100}), (credit, {'status': 'PENDING'}),
                               (credit, {'wallet_id': wallet.pk})):
                with self.subTest(wrong=wrong, transaction_id=row.pk), transaction.atomic(using=sample.store.database_alias):
                    Transaction.objects.filter(pk=row.pk).update(**wrong)
                    result = award_invite_reward(sample.reference_id, key)
                    self.assertEqual((result.state, result.order_id), ('REVIEW', first.id))
                    self.assertFalse(InviteRewardReceipt.objects.exists())
                    self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                    transaction.set_rollback(True, using=sample.store.database_alias)
            self.assertEqual(award_invite_rewards(), 1)
            receipt = award_invite_reward(sample.reference_id, key).receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount),
                             (later.payment.pk, later_version, 500))
            self.assertEqual(receipt.earlier_payments, [{
                'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': original,
                'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 9000, 'refund_ids': [refund.pk],
                'reason': 'BELOW_MINIMUM',
            }])
            self.assertEqual(award_invite_rewards(), 0)

    def test_real_partial_refund_meets_original_threshold_at_equality(self):
        sample = self.invite()
        version = self.configure(sample, minimum=7000)
        order = self.pay(sample, 'part-order')
        self.configure(sample, version, minimum=9000, points=500, key='config-two')
        due = self.partial_refund(sample, order)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            result = award_invite_reward(sample.reference_id, 'award-part')
            self.assertEqual(result.state, 'AWARDED')
            receipt = result.receipt
            self.assertEqual((receipt.rule_id, receipt.ledger.amount), (version, 250))
            self.assertEqual((receipt.paid_coin_hundredths, receipt.refunded_coin_hundredths), (10000, 3000))
            self.assertEqual(receipt.refund_ids, list(Order.objects.get(pk=order.id).refund_records.values_list('pk', flat=True)))

    def test_partial_refund_keeps_first_order_qualifying_ahead_of_later_completion(self):
        sample = self.invite()
        version = self.configure(sample, minimum=6000)
        first = self.pay(sample, 'part-keep-first')
        second = self.pay(sample, 'part-keep-second')
        due = max(self.partial_refund(sample, first), self.complete(sample, second))
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, 'partial-first-keep')
            self.assertEqual((decision.state, decision.order_id), ('AWARDED', first.id))
            receipt = decision.receipt
            self.assertEqual((receipt.rule_id, receipt.ledger.amount), (version, 250))
            self.assertEqual((receipt.paid_coin_hundredths, receipt.refunded_coin_hundredths), (10000, 3000))
            refund = Order.objects.get(pk=first.id).refund_records.get()
            self.assertEqual(receipt.refund_ids, [refund.pk])
            self.assertEqual(receipt.earlier_payments, [])
            self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, 250)
            # The scheduled retry and a foreign operation number must not create a second award.
            self.assertEqual(award_invite_rewards(), 0)
            replay = award_invite_reward(sample.reference_id, 'partial-first-keep')
            self.assertEqual((replay.state, replay.receipt.pk), ('REPLAYED', receipt.pk))
            with self.assertRaises(InviteRewardConflict):
                award_invite_reward(sample.reference_id, 'another-request')
            self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)

    def test_payment_before_first_publication_never_qualifies_but_stays_recorded(self):
        sample = self.invite()
        with store_context(sample.store):
            from engagement.services import config as membership_config
            membership_config()
        early = self.pay(sample, 'pre-rule-order')
        early_due = self.complete(sample, early)
        key = f'auto:invite-reward:{sample.reference_id}'
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=early_due):
            # Without any published rule the scheduled scan stays idle and writes nothing.
            self.assertEqual(award_invite_rewards(), 0)
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
        version = self.configure(sample)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=early_due):
            skipped = award_invite_reward(sample.reference_id, key)
            self.assertEqual(skipped.state, 'NOT_QUALIFIED')
            self.assertFalse(InviteRewardReceipt.objects.exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
        late = self.pay(sample, 'post-rule-order')
        due = max(early_due, self.complete(sample, late))
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            self.assertEqual(award_invite_rewards(), 1)
            replayed = award_invite_reward(sample.reference_id, key)
            self.assertEqual(replayed.state, 'REPLAYED')
            receipt = replayed.receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount),
                             (late.payment.pk, version, 250))
            # The pre-publication payment keeps its own record instead of qualifying later.
            self.assertEqual(receipt.earlier_payments, [{
                'order_id': early.id, 'payment_id': early.payment.pk, 'rule_id': None,
                'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 0,
                'refund_ids': [], 'reason': 'NO_RULE_AT_PAYMENT',
            }])
            self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, 250)
            self.assertEqual(award_invite_rewards(), 0)
            with self.assertRaises(InviteRewardConflict):
                award_invite_reward(sample.reference_id, 'different-request')
            self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)

    def test_cancelled_first_order_and_partially_refunded_winner_keep_both_evidences(self):
        sample = self.invite()
        first_version = self.configure(sample, minimum=9000, points=250, key='chain-one')
        first = self.pay(sample, 'chain-cancelled-order')
        self.full_refund(sample, first, 'chain-cancel-refund')
        winner_version = self.configure(sample, first_version, minimum=6000, points=500, key='chain-two')
        winner = self.pay(sample, 'chain-winner-order')
        due = self.partial_refund(sample, winner)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, 'chain-award')
            self.assertEqual((decision.state, decision.order_id), ('AWARDED', winner.id))
            receipt = decision.receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount),
                             (winner.payment.pk, winner_version, 500))
            self.assertEqual((receipt.paid_coin_hundredths, receipt.refunded_coin_hundredths), (10000, 3000))
            refund = Order.objects.get(pk=winner.id).refund_records.get()
            self.assertEqual(receipt.refund_ids, [refund.pk])
            cancelled_refund = Order.objects.get(pk=first.id).refund_records.get()
            self.assertEqual(receipt.earlier_payments, [{
                'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': first_version,
                'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 10000,
                'refund_ids': [cancelled_refund.pk], 'reason': 'FULLY_REFUNDED_CANCELLATION',
            }])
            self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, 500)
            self.assertEqual(award_invite_rewards(), 0)
            replay = award_invite_reward(sample.reference_id, 'chain-award')
            self.assertEqual((replay.state, replay.receipt.pk), ('REPLAYED', receipt.pk))
            with self.assertRaises(InviteRewardConflict):
                award_invite_reward(sample.reference_id, 'different-request')
            self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)

    def test_failed_receipt_rolls_back_points_and_original_key_and_later_refund_keeps_award(self):
        sample = self.invite()
        self.configure(sample)
        order = self.pay(sample, 'later-refund-order')
        due = self.complete(sample, order)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            with patch.object(InviteRewardReceipt.objects, 'create', side_effect=RuntimeError('receipt write failed')):
                with self.assertRaisesMessage(RuntimeError, 'receipt write failed'):
                    award_invite_reward(sample.reference_id, 'retry-award')
            self.assertFalse(IdempotencyKey.objects.filter(account=sample.inviter, request_id='retry-award').exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
            awarded = award_invite_reward(sample.reference_id, 'retry-award').receipt

        # Replay a timely case becoming available to the verifier after the earlier evaluation.
        self.result(sample.buyer.post(f'/api/orders/orders/{order.id}/aftersale/', {
            'reason': '隔离退款账证补到', 'client_request_id': 'timely-case',
        }, format='json'))
        later = due + timedelta(seconds=10)
        with patch('django.utils.timezone.now', return_value=later):
            self.full_refund(sample, order, 'later-refund')
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=later):
            self.assertEqual(Order.objects.get(pk=order.id).payment_status, 'REFUNDED')
            credit = Transaction.objects.get(order_id=order.id, tx_type='REFUND', status='SUCCESS')
            self.assertGreater(credit.created_at, awarded.created_at)
            replay = award_invite_reward(sample.reference_id, 'retry-award')
            self.assertEqual((replay.state, replay.receipt.pk, replay.receipt.ledger_id),
                             ('REPLAYED', awarded.pk, awarded.ledger_id))
            self.assertEqual(replay.receipt.refunded_coin_hundredths, 0)
            self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, 250)

    def test_reconciled_refund_keeps_original_award_after_inviter_reenters(self):
        original = self.invite()
        neighbor = self.invite('xinan', 'store_b', SECOND_HOST)
        request_id = 'original-invitation-award'
        records = []
        for sample, minimum, state in ((original, 9000, 'AWARDED'), (neighbor, 11000, 'NOT_QUALIFIED')):
            rule = self.configure(sample, minimum=minimum)
            paid = self.pay(sample, 'same-local-payment')
            due = self.complete(sample, paid)
            with store_context(sample.store):
                auditor, _, _ = _staff('report:view', 'report:audit')
                report = ProviderReport.objects.get(order_id=paid.id)
            self.result(paid.player.post(f'/api/wallet/reports/{report.pk}/images/',
                                         {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
            self.result(paid.player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
            self.result(auditor.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            with store_context(sample.store):
                order = Order.objects.get(pk=paid.id)
                due = max(due, order.consumption_ready_at) + timedelta(seconds=1)
                with settlement_time(due):
                    process_order(order.pk)
                    order.refresh_from_db()
                    self.assertIsNotNone(order.settled_at)
                    self.assertEqual(order.business_cycle, 1)
                    self.assertFalse(order.refund_records.exists())
                    decision = award_invite_reward(sample.reference_id, request_id)
                self.assertEqual(decision.state, state)
            records.append((paid, order, due, rule, decision.receipt))

        paid, order, due, rule, receipt = records[0]
        other_paid = records[1][0]
        self.assertEqual((original.reference_id, paid.id, paid.payment.pk, original.inviter.pk),
                         (neighbor.reference_id, other_paid.id, other_paid.payment.pk, neighbor.inviter.pk))
        self.assertEqual((receipt.rule_id, receipt.payment_id, receipt.buyer_business_cycle,
                          receipt.ledger.amount, receipt.refunded_coin_hundredths),
                         (rule, paid.payment.pk, 1, 250, 0))

        refund_at = due + timedelta(seconds=10)
        preview_path = f'/api/admin/orders/{order.pk}/refund-preview/'
        with patch('django.utils.timezone.now', return_value=refund_at):
            self.assertFalse(self.result(original.finance.get(preview_path))['eligible'])

        # Reconcile a timely original case that was absent at the earlier evaluation.
        # The existing after-sale and refund endpoints create both business receipts.
        case_time = aftersale_deadline(order) - timedelta(seconds=1)
        with patch('django.utils.timezone.now', return_value=case_time):
            case = self.result(original.buyer.post(f'/api/orders/orders/{order.pk}/aftersale/', {
                'reason': '隔离对账补入期内售后', 'client_request_id': 'original-timely-case',
            }, format='json'))
        refund_key = 'original-awarded-order-refund'
        with patch('django.utils.timezone.now', return_value=refund_at):
            preview = self.result(original.finance.get(preview_path))
            self.assertTrue(preview['eligible'])
            self.assertTrue(preview['is_settled'])
            refund_path = f"/api/admin/aftersales/{case['id']}/refund/"
            payload = {'resolution': '隔离核对原售后退款', 'client_request_id': refund_key,
                       'plan_token': preview['plan_token']}
            for _ in range(2):
                closed = self.result(original.finance.post(refund_path, payload, format='json'))
                self.assertEqual(closed['status'], 'REFUNDED')
        with store_context(original.store):
            order.refresh_from_db()
            self.assertEqual(order.payment_status, Order.PaymentStatus.REFUNDED)
            refund = order.refund_records.get(client_request_id=refund_key)
            credit = order.transactions.get(tx_type='REFUND', status='SUCCESS')
            self.assertEqual((refund.amount, refund.customer_transaction_id, credit.wallet_id, credit.amount),
                             (-paid.payment.amount, credit.pk, paid.payment.wallet_id, -paid.payment.amount))
            self.assertGreater(credit.created_at, receipt.created_at)
            self.assertEqual(order.aftersales.get(pk=case['id']).status, 'REFUNDED')
            self.assertEqual(MemberProfile.objects.get(account=original.inviter).points_balance, 250)

        with patch('django.utils.timezone.now', return_value=refund_at + timedelta(seconds=1)):
            self.retire(original, original.inviter)
            with store_context(original.store):
                original.inviter.refresh_from_db()
                self.assertEqual((original.inviter.business_cycle, original.inviter.license_membership_active), (2, False))
                reentered = _client(original.inviter, original.host)
                self.result(reentered.get(SHARE_URL))
                original.inviter.refresh_from_db()
                self.assertEqual((original.inviter.business_cycle, original.inviter.license_membership_active), (2, True))

        with store_context(neighbor.store), patch('django.utils.timezone.now', return_value=refund_at + timedelta(seconds=2)):
            self.assertEqual(award_invite_reward(neighbor.reference_id, request_id).state, 'NOT_QUALIFIED')
            self.assertFalse(InviteRewardReceipt.objects.exists())
            self.assertFalse(PointLedger.objects.filter(account=neighbor.inviter).exists())
            self.assertFalse(Order.objects.get(pk=other_paid.id).refund_records.exists())

        with store_context(original.store):
            replay = award_invite_reward(original.reference_id, request_id)
            self.assertEqual((replay.state, replay.order_id, replay.receipt.pk, replay.receipt.ledger_id),
                             ('REPLAYED', paid.id, receipt.pk, receipt.ledger_id))
            self.assertEqual((replay.receipt.refunded_coin_hundredths, replay.receipt.refund_ids), (0, []))
            self.assertEqual(InviteRewardReceipt.objects.count(), 1)
            self.assertEqual(order.refund_records.count(), 1)
            # Retirement clears spendable membership points through its own event.
            # The historical award remains tied to the original order and is never clawed back by this refund.
            entries = PointLedger.objects.filter(account=original.inviter).order_by('pk')
            self.assertEqual(list(entries.values_list('kind', 'amount', 'order_id')),
                             [(POINT_KIND, 250, paid.id), ('RETIREMENT', -250, None)])
            self.assertEqual(MemberProfile.objects.get(account=original.inviter).points_balance, 0)

    def test_rules_and_grants_are_tenant_scoped_with_equal_numeric_ids(self):
        first = self.invite()
        second = self.invite('xinan', 'store_b', SECOND_HOST)
        self.assertEqual(first.reference_id, second.reference_id)
        keys = {'expected_version': 0, 'minimum_net_coin_hundredths': 9000,
                'reward_point_hundredths': 250, 'client_request_id': 'config-one'}
        with store_context(first.store):
            reader, _, _ = _staff('engagement:view')
            manager, _, _ = _staff('role:edit')
        self.assertEqual(reader.put(RULE_URL, keys, format='json').status_code, 403)
        self.assertEqual(first.editor.put(RULE_URL, keys, format='json', HTTP_X_STORE_SLUG=second.store.slug).status_code, 400)
        self.configure(first)
        self.configure(second, points=800)
        replay = self.result(first.editor.put(RULE_URL, keys, format='json'))
        self.assertTrue(replay['replayed'])
        self.assertEqual(first.editor.put(RULE_URL, {**keys, 'reward_point_hundredths': 400}, format='json').status_code, 409)
        self.assertEqual(first.editor.put(RULE_URL, {**keys, 'client_request_id': 'stale-config'}, format='json').status_code, 409)
        self.result(manager.patch(f'/api/admin/roles/{first.editor_role.pk}/', {'permissions': ['engagement:view']},
                                  format='json'))
        self.assertEqual(self.result(first.editor.get(RULE_URL))['version'], replay['version'])
        self.assertEqual(first.editor.put(RULE_URL, keys, format='json').status_code, 403)
        before, other = (self.pay(sample, 'same-local-order') for sample in (first, second))
        self.assertEqual((before.id, before.payment.pk), (other.id, other.payment.pk))
        for sample, order, points in ((first, before, 250), (second, other, 800)):
            due = self.complete(sample, order)
            with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
                awarded = award_invite_reward(sample.reference_id, 'same-local-award')
                self.assertEqual((awarded.state, awarded.receipt.ledger.amount), ('AWARDED', points))
                self.assertEqual(InviteRewardReceipt.objects.count(), 1)
                self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, points)

    def retire(self, sample, account):
        url = f'/api/admin/users/{account.pk}/'
        preview = self.result(sample.operator.get(url + 'retire-preview/'))
        self.assertTrue(preview['can_retire'], preview)
        self.result(sample.operator.post(url + 'retire/', {
            'reason': '隔离核对已达标退店补发', 'confirm': True,
            'confirmation_token': preview['confirmation_token'],
        }, format='json'))

    def test_periodic_award_after_buyer_retires_in_both_stores(self):
        local_ids = []
        for alias, slug, host in (('store_a', 'shenglang', FIRST_HOST), ('store_b', 'xinan', SECOND_HOST)):
            sample = self.invite(slug, alias, host, with_balance=False)
            buyer = sample.buyer_account
            with store_context(sample.store):
                wallet = get_wallet(account_id=buyer.pk)
                wallet.balance = 1700
                wallet.save(update_fields=['balance'])
                PointFundingLot.objects.create(account=buyer, source_key='qa-opening-principal',
                                               kind='PREPAID', remaining=1700)
                SystemConfig.objects.update_or_create(key='settlement_clock_rules', defaults={
                    'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
                })
                auditor, _, _ = _staff('report:view', 'report:audit')
            original_rule = self.configure(sample)
            first = self.pay(sample, 'first-order')
            if alias == 'store_a':
                rule = self.configure(sample, original_rule, points=500, key='config-two')
            else:
                rule = original_rule
            self.partial_refund(sample, first)
            second = self.pay(sample, 'second-order')
            if alias == 'store_b':
                self.configure(sample, original_rule, minimum=11000, points=750, key='config-two')
            local_ids.append((buyer.pk, sample.reference_id, first.id, second.id,
                              first.payment.pk, second.payment.pk))
            self.complete(sample, second)
            with store_context(sample.store):
                orders = list(Order.objects.filter(pk__in=[first.id, second.id]).order_by('pk'))
            for paid in (first, second):
                with store_context(sample.store):
                    report = ProviderReport.objects.get(order_id=paid.id)
                for kind in ('COMPLETION', 'RESULT'):
                    self.result(paid.player.post(f'/api/wallet/reports/{report.pk}/images/',
                                                 {'kind': kind, 'image': screenshot()}, format='multipart'))
                self.result(paid.player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
                self.result(auditor.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            with store_context(sample.store):
                for order in orders:
                    process_order(order.pk)
                    order.refresh_from_db()
                    self.assertIsNotNone(order.settled_at)
                wallet.refresh_from_db()
                self.assertEqual(wallet.balance, 0)
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
            self.retire(sample, buyer)
            with store_context(sample.store):
                buyer.refresh_from_db()
                self.assertEqual((buyer.business_cycle, buyer.license_membership_active), (2, False))
                audit = RetirementAudit.objects.get(account=buyer, business_cycle=1)
                self.assertTrue(all(order.settled_at <= audit.created_at for order in orders))
                refund = orders[0].refund_records.get()
                refund_credit = orders[0].transactions.get(wallet=wallet, status='SUCCESS', tx_type='REFUND')
                self.assertEqual((first.payment.amount, second.payment.amount, refund_credit.amount), (-1000, -1000, 300))
                self.assertEqual((first.payment.balance_before, second.payment.balance_after), (1700, 0))
                request_id = f'auto:invite-reward:{sample.reference_id}'
                after_cutoff = audit.created_at + timedelta(seconds=1)
                with transaction.atomic(using=alias):
                    orders[0].aftersales.update(resolved_at=after_cutoff)
                    pending = award_invite_reward(sample.reference_id, request_id)
                    self.assertEqual((pending.state, pending.order_id), ('REVIEW', first.id))
                    transaction.set_rollback(True, using=alias)
                with transaction.atomic(using=alias):
                    Order.objects.filter(pk=second.id).update(settled_at=after_cutoff)
                    pending = award_invite_reward(sample.reference_id, request_id)
                    self.assertEqual((pending.state, pending.order_id), ('REVIEW', second.id))
                    transaction.set_rollback(True, using=alias)
                with transaction.atomic(using=alias):
                    self.retire(sample, sample.inviter)
                    self.assertEqual(award_invite_reward(sample.reference_id, request_id).state, 'REVIEW')
                    transaction.set_rollback(True, using=alias)
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                self.assertEqual(award_invite_rewards(), 1)
                self.assertEqual(award_invite_rewards(), 0)
                state = award_invite_reward(sample.reference_id, request_id)
                self.assertEqual((state.state, state.order_id), ('REPLAYED', second.id))
                receipt = state.receipt
                self.assertEqual((receipt.rule_id, receipt.payment_id, receipt.buyer_business_cycle),
                                 (rule, second.payment.pk, 1))
                self.assertEqual((receipt.paid_coin_hundredths, receipt.refunded_coin_hundredths), (10000, 0))
                self.assertEqual(receipt.earlier_payments, [{
                    'order_id': first.id, 'payment_id': first.payment.pk, 'rule_id': original_rule,
                    'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 3000,
                    'refund_ids': [refund.pk], 'reason': 'BELOW_MINIMUM',
                }])
                points = 500 if alias == 'store_a' else 250
                self.assertEqual(receipt.ledger.amount, points)
                self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, points)
                self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)
                with self.assertRaises(InviteRewardConflict):
                    award_invite_reward(sample.reference_id, 'different-request')
        self.assertEqual(local_ids[0], local_ids[1])

    def test_original_invitation_does_not_cover_reentered_buyers_new_paid_order(self):
        sample = self.invite(with_balance=False)
        self.configure(sample)
        buyer = sample.buyer_account
        self.retire(sample, buyer)
        with store_context(sample.store):
            buyer.refresh_from_db()
            self.assertFalse(buyer.license_membership_active)
            sample.buyer = _client(buyer, sample.host)
            buyer.refresh_from_db()
            self.assertEqual((buyer.business_cycle, buyer.inviter_id), (2, sample.inviter.pk))
            self.seed_principal(buyer)
        order = self.pay(sample, 'new-cycle-paid-order')
        due = self.complete(sample, order)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            self.assertEqual(Order.objects.get(pk=order.id).business_cycle, buyer.business_cycle)
            result = award_invite_reward(sample.reference_id, 'old-cycle-award')
            self.assertEqual(result.state, 'NOT_QUALIFIED')
            self.assertFalse(InviteRewardReceipt.objects.exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())

    def test_rule_replay_requires_matching_original_watermarks_and_audit(self):
        sample = self.invite()
        version = self.configure(sample)
        payload = {'expected_version': 0, 'minimum_net_coin_hundredths': 9000,
                   'reward_point_hundredths': 250, 'client_request_id': 'config-one'}
        original = self.result(sample.editor.put(RULE_URL, payload, format='json'))
        self.assertTrue(original['replayed'])
        self.assertEqual(original['version'], version)
        with store_context(sample.store):
            request = InviteRewardRuleVersion.objects.get(pk=version).request
            audit = AdminAuditLog.objects.get(resource='invite-reward-rule', object_id=str(version), method='PUT')
            saved_response, saved_audit = request.response, audit.request_body
            legacy_response, legacy_audit = saved_response.copy(), saved_audit.copy()
            del legacy_response[CARD_PAYMENT_CUTOFF]
            del legacy_audit[CARD_PAYMENT_CUTOFF]

        for label, receipt_data, audit_data, expected_status in (
            ('legacy wallet publication', legacy_response, legacy_audit, 200),
            ('missing card watermark in receipt', legacy_response, saved_audit, 409),
            ('missing card watermark in audit', saved_response, legacy_audit, 409),
            ('different card watermark in audit', saved_response,
             {**saved_audit, CARD_PAYMENT_CUTOFF: saved_response[CARD_PAYMENT_CUTOFF] + 1}, 409),
        ):
            with self.subTest(label=label):
                with store_context(sample.store):
                    IdempotencyKey.objects.filter(pk=request.pk).update(response=receipt_data)
                    AdminAuditLog.objects.filter(pk=audit.pk).update(request_body=audit_data)
                    models = (InviteRewardRuleVersion, IdempotencyKey, AdminAuditLog, InviteRewardReceipt, PointLedger)
                    counts = [model.objects.count() for model in models]

                replay = sample.editor.put(RULE_URL, payload, format='json')
                self.assertEqual(replay.status_code, expected_status, replay.data)
                if expected_status == 200:
                    self.assertEqual(self.result(replay), original)

                with store_context(sample.store):
                    self.assertEqual([model.objects.count() for model in models], counts)
                    request.refresh_from_db()
                    audit.refresh_from_db()
                    self.assertEqual(request.response, receipt_data)
                    self.assertEqual(audit.request_body, audit_data)

    def test_store_license_blocks_new_award_and_config_but_allows_original_config_replay(self):
        sample = self.invite()
        version = self.configure(sample)
        order = self.pay(sample, 'license-order')
        due = self.complete(sample, order)
        with override_settings(LICENSE_BENEFIT_ENFORCEMENT_ENABLED=True):
            previous = {'expected_version': 0, 'minimum_net_coin_hundredths': 9000,
                        'reward_point_hundredths': 250, 'client_request_id': 'config-one'}
            self.assertTrue(self.result(sample.editor.put(RULE_URL, previous, format='json'))['replayed'])
            update = {**previous, 'expected_version': version, 'client_request_id': 'new-config'}
            denied = sample.editor.put(RULE_URL, update, format='json')
            self.assertEqual(denied.status_code, 403, denied.data)
            with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
                result = award_invite_reward(sample.reference_id, 'license-award')
                self.assertEqual((result.state, result.order_id), ('REVIEW', order.id))
                self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
                self.assertFalse(InviteRewardReceipt.objects.exists())

    @skipUnless(connection.vendor == 'mysql', 'Requires MySQL row locks')
    def test_concurrent_same_request_returns_one_original_points_ledger(self):
        sample = self.invite()
        self.configure(sample)
        order = self.pay(sample, 'race-order')
        due = self.complete(sample, order)
        ready = Barrier(2)

        def run():
            close_old_connections()
            try:
                with store_context(sample.store):
                    ready.wait(timeout=10)
                    result = award_invite_reward(sample.reference_id, 'same-concurrent-award')
                    return result.state, result.receipt.ledger_id
            finally:
                close_old_connections()

        with patch('django.utils.timezone.now', return_value=due), ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda _: run(), range(2)))
        self.assertCountEqual([state for state, _ in outcomes], ['AWARDED', 'REPLAYED'])
        self.assertEqual(outcomes[0][1], outcomes[1][1])
        with store_context(sample.store):
            self.assertEqual(InviteRewardReceipt.objects.count(), 1)
            self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)


@override_settings(WECHAT_DIRECT_DOMAIN_TESTING=True)
class InviteRewardChannelOrderingTests(FeeFixture, TestCase):
    def setUp(self):
        from orders.direct_payment import test_domain_available

        if not test_domain_available():
            self.skipTest('Requires the isolated order-payment simulator')
        super().setUp()

    def test_channel_receipt_is_only_an_ordering_barrier(self):
        from orders.direct_payment import confirm_verified_payment

        intent = self.prepare()

        def candidates(registered_at=None):
            order = Order.objects.get(pk=intent.order_id)
            return [(at, payment) for at, _, _, payment in _payment_candidates([order], registered_at=registered_at)]

        self.assertEqual(candidates(), [])
        with transaction.atomic():
            evidence = replace(self.evidence(intent), paid_at=timezone.now() + timedelta(days=1))
            review = confirm_verified_payment(intent.order_id, evidence)
            self.assertEqual((review.status, review.order.payment_status), ('REVIEW', 'UNPAID'))
            self.assertEqual(candidates(), [(review.order.created_at, None)])
            transaction.set_rollback(True)
        paid = confirm_verified_payment(intent.order_id, self.evidence(intent))
        self.assertEqual(paid.status, 'PAID')
        self.assertLess(intent.created_at, paid.paid_at)
        self.assertEqual(candidates(), [(paid.paid_at, None)])
        self.assertEqual(candidates(intent.created_at), [(paid.paid_at, None)])
        self.assertEqual(candidates(paid.paid_at + timedelta(microseconds=1)), [])


@skipUnless(settings.ISOLATED_CONTROL_PLANE, 'Requires two isolated store databases')
@store_card_test_settings
@override_settings(
    ALLOWED_HOSTS=[ADMIN_HOST, FIRST_HOST, SECOND_HOST],
    LOGIN_OTP_REQUIRED=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, BROADCAST_ENABLED=False,
    REQUIRE_ORDER_EVIDENCE_IMAGES=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    ORDER_PLATFORM_SERVICE_FEE_ENABLED=False, WALLET_HUNDREDTHS_API_ENABLED=False,
)
class InviteRewardCardTests(StoreCardIssuanceFixtures, TransactionTestCase):
    reset_sequences = True
    prepare_card_order_owner = card_fixture.StoreCardOrderPaymentTest.prepare_card_order_owner
    payload = card_fixture.StoreCardOrderPaymentTest.payload
    boss_http = card_fixture.StoreCardOrderPaymentTest.boss_http
    staff_http = card_fixture.StoreCardOrderPaymentTest.staff_http
    complete_and_approve = card_fixture.StoreCardOrderPaymentTest.complete_and_approve
    approve_fulfilled_order = card_fixture.StoreCardOrderPaymentTest.approve_fulfilled_order
    configure_reward = InviteRewardTests.configure
    result = InviteRewardTests.result

    def setUp(self):
        super().setUp()
        self.set_feature_mode('FULL')

    def register(self):
        self.prepare_card_order_owner()
        with store_context(self.store):
            inviter = _boss('card-sharing-boss')
            _legacy(inviter)
            operator, _, _ = _staff('user:view', 'user:edit')
            editor, _, _ = _staff('engagement:view', 'engagement:edit')
            sharer = _client(inviter, SECOND_HOST if self.store.slug == 'xinan' else FIRST_HOST)
        code = self.result(sharer.get(SHARE_URL))['invite_code']
        invite = self.result(operator.patch(_profile(self.account), _payload(code), format='json'))
        return SimpleNamespace(editor=editor, inviter=inviter, reference_id=invite['reference_id'])

    def checkout(self, key, *, card=True):
        payload = self.payload(client_request_id=key)
        if not card:
            payload.pop('card_id')
            with store_context(self.store):
                legacy = make_provider(deposit_mode='CASH', deposit_paid=40000)
                provider = get_or_create_account_for_legacy_user(legacy)
                profile = legacy.escort_profile
                profile.account = provider
                profile.save(update_fields=['account'])
            payload['provider_id'] = provider.pk
        path = card_fixture.CARD_PATH if card else card_fixture.ORDER_PATH
        result = self.result(self.boss_http().post(path, payload, format='json'))
        with store_context(self.store):
            order = Order.objects.get(pk=result['id'])
            self.assertIsNotNone(order.inviter_account_id)
            return order

    def finish(self, order, at):
        with store_context(self.store):
            provider = order.provider_account
        with patch.object(self, 'provider', provider), patch('django.utils.timezone.now', return_value=at):
            self.complete_and_approve(order)
        with store_context(self.store):
            order.refresh_from_db()
            ready = max(aftersale_deadline(order), order.consumption_ready_at or order.completed_at)
            with settlement_time(ready):
                process_order(order.pk)
            order.refresh_from_db()
            self.assertIsNotNone(order.settled_at)
        return ready + timedelta(seconds=1)

    def remove_card_cutoff(self, rule):
        audit = AdminAuditLog.objects.get(resource='invite-reward-rule', object_id=str(rule.pk))
        for row, field in ((rule.request, 'response'), (audit, 'request_body')):
            historical = getattr(row, field).copy()
            historical.pop('last_store_card_order_payment_id')
            type(row).objects.filter(pk=row.pk).update(**{field: historical})

    def test_paid_card_waits_then_wins_with_original_same_clock_rule(self):
        sample = self.register()
        old = self.configure_reward(sample, minimum=10000)
        equal_time = timezone.now() + timedelta(seconds=1)
        with patch('django.utils.timezone.now', return_value=equal_time):
            card = self.checkout('card-paid-first')
            newer = self.configure_reward(sample, old, points=500, key='same-time-version')
        with patch('django.utils.timezone.now', return_value=equal_time + timedelta(seconds=1)):
            wallet = self.checkout('ordinary-wallet-second', card=False)
        due = self.finish(wallet, equal_time + timedelta(seconds=2))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            waiting = award_invite_reward(sample.reference_id, 'original-award')
            self.assertEqual((waiting.state, waiting.order_id), ('WAITING', card.pk))
            self.assertFalse(InviteRewardReceipt.objects.exists())
        due = max(due, self.finish(card, equal_time + timedelta(seconds=3)))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            payment = card.store_card_payment
            rule = InviteRewardRuleVersion.objects.get(pk=newer)
            self.assertEqual(payment.created_at, rule.effective_at)
            self.assertEqual(rule.request.response['last_store_card_order_payment_id'], payment.pk)
            replayed_rule = self.result(sample.editor.put(RULE_URL, {
                'expected_version': old, 'minimum_net_coin_hundredths': 9000,
                'reward_point_hundredths': 500, 'client_request_id': 'same-time-version',
            }, format='json'))
            self.assertTrue(replayed_rule['replayed'])
            self.assertNotIn('last_store_card_order_payment_id', replayed_rule)
            audit = AdminAuditLog.objects.get(resource='invite-reward-rule', object_id=str(rule.pk))
            using = self.store.database_alias
            with transaction.atomic(using=using):
                # Old rule receipts cannot establish which side of an equal clock the card was paid on.
                self.remove_card_cutoff(rule)
                blocked = award_invite_reward(sample.reference_id, 'original-award')
                self.assertEqual(blocked.state, 'REVIEW')
                transaction.set_rollback(True, using=using)
            with transaction.atomic(using=using):
                AdminAuditLog.objects.filter(pk=audit.pk).update(
                    request_body={**audit.request_body, 'last_store_card_order_payment_id': payment.pk - 1})
                blocked = award_invite_reward(sample.reference_id, 'original-award')
                self.assertEqual(blocked.state, 'REVIEW')
                transaction.set_rollback(True, using=using)
            with transaction.atomic(using=using):
                IdempotencyKey.objects.filter(pk=payment.request_id).update(response=None)
                blocked = award_invite_reward(sample.reference_id, 'original-award')
                self.assertEqual((blocked.state, blocked.order_id), ('REVIEW', card.pk))
                self.assertFalse(InviteRewardReceipt.objects.exists())
                transaction.set_rollback(True, using=using)
            awarded = award_invite_reward(sample.reference_id, 'original-award')
            self.assertEqual((awarded.state, awarded.order_id), ('AWARDED', card.pk))
            receipt = awarded.receipt
            self.assertEqual((receipt.payment_id, receipt.card_payment_id, receipt.rule_id, receipt.ledger.amount),
                             (None, payment.pk, old, 250))
            self.assertEqual((receipt.paid_coin_hundredths, receipt.refunded_coin_hundredths, receipt.refund_ids),
                             (10000, 0, []))
            self.assertFalse(card.transactions.filter(tx_type='PAY').exists())
            self.assertEqual(InviteRewardReceipt.objects.count(), 1)
            wallet_id = wallet.transactions.get(tx_type='PAY').pk
            for invalid in ({'card_payment_id': None}, {'payment_id': wallet_id}):
                with self.assertRaises(IntegrityError), transaction.atomic(using=using):
                    InviteRewardReceipt.objects.filter(pk=receipt.pk).update(**invalid)
            with transaction.atomic(using=using):
                IdempotencyKey.objects.filter(pk=payment.request_id).update(response=None)
                replay = award_invite_reward(sample.reference_id, 'original-award')
                self.assertEqual((replay.state, replay.receipt.pk, replay.receipt.ledger_id),
                                 ('REPLAYED', receipt.pk, receipt.ledger_id))
                transaction.set_rollback(True, using=using)
            with self.assertRaises(InviteRewardConflict):
                award_invite_reward(sample.reference_id, 'different-award')
            self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, 250)

    def test_closed_card_below_threshold_or_returned_advances_to_wallet_in_its_store(self):
        stores = ((self.store, False), (self.make_store('xinan', 'store_b'), True))
        local_ids = []
        for store, returned in stores:
            with self.subTest(store=store.slug), patch.object(self, 'store', store):
                sample = self.register()
                old = self.configure_reward(sample, minimum=10001)
                card = self.checkout('card-paid-first')
                newer = self.configure_reward(sample, old, minimum=10000, points=800 if returned else 500, key='wallet-rule')
                wallet = self.checkout('ordinary-wallet-second', card=False)
                refund_ids = []
                due = self.finish(wallet, timezone.now())
                if returned:
                    staff = self.staff_http(['order:view', 'order:refund'])
                    base = f'/api/admin/orders/{card.pk}/'
                    preview = self.result(staff.get(base + 'refund-preview/'))
                    self.result(staff.post(base + 'refund/', {
                        'reason': '隔离验收开工前全退', 'client_request_id': 'original-card-return',
                        'plan_token': preview['plan_token'],
                    }, format='json'))
                    with store_context(store):
                        refund_ids.append(card.refund_records.get(client_request_id='original-card-return').pk)
                else:
                    due = max(due, self.finish(card, timezone.now()))
                with store_context(store), patch('django.utils.timezone.now', return_value=due):
                    self.card.refresh_from_db()
                    remaining = self.card.principal_hundredths
                    if not returned:
                        self.remove_card_cutoff(InviteRewardRuleVersion.objects.get(pk=old))
                    result = award_invite_reward(sample.reference_id, 'same-local-award')
                    self.assertEqual((result.state, result.order_id), ('AWARDED', wallet.pk))
                    receipt = result.receipt
                    original = card.store_card_payment
                    self.assertEqual((receipt.payment.order_id, receipt.card_payment_id, receipt.rule_id, receipt.ledger.amount),
                                     (wallet.pk, None, newer, 800 if returned else 500))
                    self.assertEqual(receipt.earlier_payments, [{
                        'order_id': card.pk, 'card_payment_id': original.pk, 'rule_id': old,
                        'paid_coin_hundredths': 10000, 'refunded_coin_hundredths': 10000 if returned else 0,
                        'refund_ids': refund_ids, 'reason': 'FULLY_REFUNDED_CANCELLATION' if returned else 'BELOW_MINIMUM',
                    }])
                    self.card.refresh_from_db()
                    self.assertEqual(self.card.principal_hundredths, remaining)
                    self.assertEqual(InviteRewardReceipt.objects.count(), 1)
                    self.assertEqual(MemberProfile.objects.get(account=sample.inviter).points_balance, 800 if returned else 500)
                    local_ids.append((card.pk, original.pk, sample.reference_id))
        self.assertEqual(len(local_ids), 2)
        self.assertEqual(local_ids[0], local_ids[1])

    def test_equal_card_and_wallet_clocks_do_not_use_unrelated_row_ids(self):
        sample = self.register()
        self.configure_reward(sample)
        paid_at = timezone.now() + timedelta(seconds=1)
        with patch('django.utils.timezone.now', return_value=paid_at):
            wallet = self.checkout('same-clock-wallet', card=False)
            card = self.checkout('same-clock-card')
        after = paid_at + timedelta(seconds=1)
        due = max(self.finish(card, after), self.finish(wallet, after))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            self.assertEqual(card.store_card_payment.created_at, wallet.transactions.get(tx_type='PAY').created_at)
            result = award_invite_reward(sample.reference_id, 'same-clock-ambiguous')
            self.assertEqual(result.state, 'REVIEW')
            self.assertFalse(InviteRewardReceipt.objects.exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())

        with patch('django.utils.timezone.now', return_value=after):
            self.checkout('wallet-before-rollback', card=False)
        with patch('django.utils.timezone.now', return_value=paid_at):
            self.checkout('wallet-after-rollback', card=False)
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            result = award_invite_reward(sample.reference_id, 'same-clock-ambiguous')
            self.assertEqual(result.state, 'REVIEW')
            self.assertFalse(InviteRewardReceipt.objects.exists())

    def test_wallet_clock_rollback_keeps_overlapping_card_payment_under_review(self):
        sample = self.register()
        self.configure_reward(sample)
        earlier_clock = timezone.now() + timedelta(seconds=2)
        with patch('django.utils.timezone.now', return_value=earlier_clock + timedelta(seconds=1)):
            first = self.checkout('wallet-first', card=False)
        with patch('django.utils.timezone.now', return_value=earlier_clock):
            card = self.checkout('overlapping-card')
            second = self.checkout('wallet-second', card=False)
        due = self.finish(card, earlier_clock + timedelta(seconds=2))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            first_debit = first.transactions.get(tx_type='PAY')
            second_debit = second.transactions.get(tx_type='PAY')
            self.assertEqual(first_debit.balance_after, second_debit.balance_before)
            self.assertGreater(first_debit.created_at, second_debit.created_at)
            self.assertEqual(card.store_card_payment.created_at, second_debit.created_at)
            decision = award_invite_reward(sample.reference_id, 'overlapping-card-under-review')
            self.assertEqual((decision.state, decision.order_id), ('REVIEW', card.pk))
            self.assertFalse(InviteRewardReceipt.objects.exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())

    def test_separate_wallet_clock_rollbacks_keep_card_between_them(self):
        sample = self.register()
        original = self.configure_reward(sample, minimum=11000)
        anchor = timezone.now() + timedelta(seconds=2)
        with patch('django.utils.timezone.now', return_value=anchor + timedelta(seconds=2)):
            first = self.checkout('wallet-first', card=False)
        with patch('django.utils.timezone.now', return_value=anchor + timedelta(seconds=1)):
            second = self.checkout('wallet-second', card=False)
        with patch('django.utils.timezone.now', return_value=anchor + timedelta(seconds=3)):
            card = self.checkout('card-between-rollbacks')
            revised = self.configure_reward(sample, original, minimum=10000, points=500, key='later-rule')
        with patch('django.utils.timezone.now', return_value=anchor + timedelta(seconds=5)):
            third = self.checkout('wallet-third', card=False)
        with patch('django.utils.timezone.now', return_value=anchor + timedelta(seconds=4)):
            fourth = self.checkout('wallet-fourth', card=False)
        with store_context(self.store):
            debits = [order.transactions.get(tx_type='PAY') for order in (first, second, third, fourth)]
            self.assertEqual(len({debit.wallet_id for debit in debits}), 1)
            self.assertEqual(
                [debit.created_at for debit in debits],
                [anchor + timedelta(seconds=offset) for offset in (2, 1, 5, 4)],
            )
            self.assertEqual(card.store_card_payment.created_at, anchor + timedelta(seconds=3))

        key = 'separate-rollbacks'
        due = self.finish(card, anchor + timedelta(seconds=6))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.order_id), ('WAITING', first.pk))
            self.assertFalse(InviteRewardReceipt.objects.exists())

        self.finish(first, anchor + timedelta(seconds=7))
        due = self.finish(second, anchor + timedelta(seconds=8))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.order_id), ('WAITING', third.pk))
            self.assertFalse(InviteRewardReceipt.objects.exists())

        due = self.finish(third, anchor + timedelta(seconds=9))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.order_id), ('AWARDED', third.pk))
            receipt = decision.receipt
            self.assertEqual((receipt.payment_id, receipt.rule_id, receipt.ledger.amount),
                             (debits[2].pk, revised, 500))
            self.assertEqual(
                [(entry['order_id'], entry['rule_id'], entry['reason']) for entry in receipt.earlier_payments],
                [(order.pk, original, 'BELOW_MINIMUM') for order in (first, second, card)],
            )
            self.configure_reward(sample, revised, minimum=10000, points=750, key='latest-rule')
            replay = award_invite_reward(sample.reference_id, key)
            self.assertEqual((replay.state, replay.receipt.pk), ('REPLAYED', receipt.pk))
            self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)

    def test_overlap_does_not_block_an_earlier_wallet_payment_with_a_tied_clock(self):
        sample = self.register()
        original = self.configure_reward(sample, minimum=10000)
        first_at = timezone.now() + timedelta(seconds=2)
        second_at = first_at + timedelta(seconds=1)
        with patch('django.utils.timezone.now', return_value=first_at):
            first = self.checkout('wallet-first', card=False)
        with patch('django.utils.timezone.now', return_value=second_at):
            self.checkout('wallet-second', card=False)
            card = self.checkout('card-at-second-time')
        with patch('django.utils.timezone.now', return_value=first_at):
            self.checkout('wallet-third', card=False)
        self.assertEqual(card.created_at, second_at)

        due = self.finish(first, second_at + timedelta(seconds=1))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, 'first-before-card-existed')
            self.assertEqual((decision.state, decision.order_id), ('AWARDED', first.pk))
            receipt = decision.receipt
            self.assertEqual((receipt.rule_id, receipt.ledger.amount, receipt.earlier_payments), (original, 250, []))

    def test_overlap_preserves_the_reordered_prefix_when_block_edges_share_time(self):
        sample = self.register()
        self.configure_reward(sample, minimum=11000)
        first_at = timezone.now() + timedelta(seconds=2)
        second_at = first_at + timedelta(seconds=1)
        third_at = first_at + timedelta(seconds=2)
        with patch('django.utils.timezone.now', return_value=second_at):
            first = self.checkout('wallet-first', card=False)
        with patch('django.utils.timezone.now', return_value=first_at):
            second = self.checkout('wallet-second', card=False)
        with patch('django.utils.timezone.now', return_value=third_at):
            third = self.checkout('wallet-third', card=False)
            card = self.checkout('card-at-third-time')
        with patch('django.utils.timezone.now', return_value=second_at):
            fourth = self.checkout('wallet-fourth', card=False)
        self.assertEqual(card.created_at, third_at)

        key = 'linked-block-edges'
        due = self.finish(first, third_at + timedelta(seconds=1))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            orders = (first, second, third, fourth, card)
            candidates = _payment_candidates(orders)
            self.assertCountEqual([order.pk for _, _, order, _ in candidates], [order.pk for order in orders])
            debits = [order.transactions.get(tx_type='PAY') for order in (first, second)]
            self.assertEqual(candidates[:2], [(debit.created_at, debit.pk, debit.order, debit) for debit in debits])
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.order_id), ('WAITING', second.pk))

        due = self.finish(second, third_at + timedelta(seconds=2))
        with store_context(self.store), patch('django.utils.timezone.now', return_value=due):
            decision = award_invite_reward(sample.reference_id, key)
            self.assertEqual((decision.state, decision.order_id), ('REVIEW', fourth.pk))
            self.assertFalse(InviteRewardReceipt.objects.exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
