from copy import copy
from dataclasses import replace
from datetime import timedelta
from secrets import token_hex
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from club_accounts.services import get_or_create_account_for_legacy_user
from console.test_invite_attribution_lookup import LookupFixture
from console.test_invite_referral_binding import FIRST_HOST, _boss, _client, _legacy, _staff, _store
from integrations import test_wechatpay_test_callback as wire_fixture
from integrations.wechatpay_test_callback import TestCallbackConfig, isolated_callback
from integrations.wechatpay_v3 import WeChatPayV3
from orders.direct_callback_models import DirectCallbackEnvelopeBody
from orders.direct_clearing import DirectClearingError, post_test_clearing
from orders.direct_payment import prepare_direct_order, test_domain_available
from orders.direct_payment_delivery_models import DirectPaymentInbox, DirectPaymentOutbox
from orders.direct_payment_inbox import process_payment_inbox
from orders.direct_payment_models import DirectPaymentIntent
from orders.models import Order
from orders.tests.factories import make_order, make_provider
from orders.tests import test_direct_isolated_acceptance as callback_fixture
from orders.tests.test_release_flow import screenshot
from stores.context import store_context
from users.test_voice_recordings import audio_file
from wallet.models import ProviderReport, SystemConfig, Transaction

from . import test_invite_reward as invite_fixture
from .confirmation import process_order, settlement_ready
from .invite_reward import POINT_KIND, _payment_candidates, _published_cutoffs, award_invite_reward
from .models import ConsumptionConfirmation, InviteRewardReceipt, InviteRewardRuleVersion, PointLedger


DIRECT_INVITE_TEST_SETTINGS = dict(
    DEBUG=True, WECHAT_DIRECT_DOMAIN_TESTING=True, WECHAT_DIRECT_CALLBACK_TESTING=True,
    WECHAT_DIRECT_TEST_FEE_POLICY=None, LEGACY_FORCE_AUTH_COMPAT=False,
    WECOM_DISPATCH_ENABLED=False, KOOK_ENABLED=False,
    BROADCAST_ENABLED=False, REQUIRE_ORDER_EVIDENCE_IMAGES=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
    ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
)


class InviteRewardDirectPaymentFixture(LookupFixture):
    result = invite_fixture.InviteRewardTests.result
    invite = invite_fixture.InviteRewardTests.invite
    seed_principal = invite_fixture.InviteRewardTests.seed_principal
    configure = invite_fixture.InviteRewardTests.configure
    pay = invite_fixture.InviteRewardTests.pay
    callback = callback_fixture.DirectPaymentIsolatedAcceptance.callback
    scan = callback_fixture.DirectPaymentIsolatedAcceptance.scan
    envelope = wire_fixture.IsolatedCallbackTest.envelope
    headers = wire_fixture.IsolatedCallbackTest.headers
    request = wire_fixture.IsolatedCallbackTest.request

    def configure_test_callback(self):
        media = self.enterContext(TemporaryDirectory(prefix='qa-invite-direct-media-'))
        self.enterContext(override_settings(MEDIA_ROOT=media))
        merchant = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.platform = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.aes_key = self.api_key = b'\x11' * 32
        protocol = WeChatPayV3(
            app_id='wx-invite-test', merchant_id='mch-invite-test', merchant_serial='synthetic-invite-merchant',
            merchant_private_key=merchant.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
            api_v3_key=self.aes_key, platform_keys={'PUB_KEY_ID_test': self.platform.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)},
        )
        self.callback_config = TestCallbackConfig(protocol, 'invite-test', b'\x22' * 32)
        self.enterContext(override_settings(WECHAT_DIRECT_CALLBACK_TEST_CONFIG=self.callback_config))

    def complete_and_approve(self, order_id, player, staff):
        url = f'/api/orders/orders/{order_id}/'
        for action, field in (('start', 'entry_image'), ('complete', 'completion_image')):
            self.result(player.post(url + action + '/', {field: screenshot()}, format='multipart'))
        report = ProviderReport.objects.get(order_id=order_id)
        self.result(player.post(f'/api/wallet/reports/{report.pk}/images/',
                                {'kind': 'RESULT', 'image': screenshot()}, format='multipart'))
        self.result(player.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.result(staff.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        return Order.objects.get(pk=order_id)

    def prepare_direct(self, sample, key):
        buyer = sample.buyer_account
        buyer.openid, buyer.wechat_appid, buyer.is_openid_bound = 'synthetic-invite-buyer', 'wx-invite-test', True
        buyer.save(update_fields=['openid', 'wechat_appid', 'is_openid_bound'])
        return prepare_direct_order(SimpleNamespace(
            account=buyer, legacy_user=get_user_model().objects.get(username=buyer.username),
            data={'service_id': sample.service.pk, 'expected_amount': sample.service.price,
                  'dispatch_route': 'PUBLIC', 'dispatch_mode': 'BOSS_SELECT',
                  'client_request_id': key},
        ), appid='wx-invite-test', mchid='mch-invite-test')


@override_settings(**DIRECT_INVITE_TEST_SETTINGS)
class InviteRewardDirectPaymentTest(InviteRewardDirectPaymentFixture, TransactionTestCase):
    databases = {'default', 'store_b'}

    def setUp(self):
        if connection.vendor != 'sqlite' or not test_domain_available():
            self.skipTest('Requires the SQLite in-memory direct-payment simulator')
        from engagement.services import config
        config()
        self.configure_test_callback()

    def test_late_confirmation_keeps_first_payment_position_after_fulfillment(self):
        sample = self.invite(alias='default')
        old = self.configure(sample)
        intent = self.prepare_direct(sample, 'invite-original-direct')
        channel_paid_at = timezone.now()
        with patch('django.utils.timezone.now', return_value=channel_paid_at):
            self.callback(intent, event_id='invite-direct')
        newer = self.configure(sample, old, points=500, key='later-rule')
        wallet = self.pay(sample, 'invite-later-wallet')

        intent.refresh_from_db()
        self.assertEqual(intent.status, 'AWAITING')
        pending = DirectPaymentInbox.objects.get(notification_id='invite-direct')
        self.assertEqual((pending.status, pending.intent_id), ('PENDING', None))
        staff, auditor, _ = _staff('order:view', 'order:settle', 'report:view', 'report:audit')
        get_or_create_account_for_legacy_user(auditor.admin_membership.user)
        ordinary = self.complete_and_approve(wallet.id, wallet.player, staff)
        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(days=7)):
            process_order(ordinary.pk)
            ordinary.refresh_from_db()
            self.assertIsNotNone(ordinary.settled_at)
            for _ in range(2):
                with store_context(sample.store):
                    result = award_invite_reward(sample.reference_id, 'invite-direct-award')
                self.assertEqual((result.state, result.order_id), ('REVIEW', intent.order_id))
            pending.refresh_from_db()
            self.assertEqual((pending.status, pending.intent_id), ('PENDING', None))
            self.assertFalse(InviteRewardReceipt.objects.exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())

        self.scan()
        intent.refresh_from_db()
        direct = intent.order
        self.assertEqual((direct.payment_status, intent.transaction_id, intent.payer_total_fen),
                         ('PAID', 'synthetic-tx-invite-direct', intent.amount_fen))
        self.assertEqual(direct.inviter_account_id, sample.inviter.pk)
        inbox = DirectPaymentInbox.objects.get(intent=intent)
        self.assertEqual(inbox.status, 'DONE')
        self.assertEqual(process_payment_inbox(inbox.pk).status, 'DONE')
        intent.refresh_from_db()
        self.assertEqual(intent.order.pool_entered_at, direct.pool_entered_at)
        self.assertEqual(DirectPaymentOutbox.objects.get(intent=intent).status, 'DONE')
        self.assertEqual(intent.paid_at, channel_paid_at)
        updated_rule = InviteRewardRuleVersion.objects.get(pk=newer)
        self.assertLess(channel_paid_at, updated_rule.effective_at)
        self.assertLess(updated_rule.effective_at, wallet.payment.created_at)
        self.assertLess(wallet.payment.created_at, direct.pool_entered_at)
        self.assertEqual(set(_published_cutoffs(updated_rule)),
                         {'last_wallet_transaction_id', 'last_store_card_order_payment_id'})
        self.assertEqual(
            [(at, order.pk) for at, _, order, _ in _payment_candidates([Order.objects.get(pk=wallet.id), direct])],
            [(channel_paid_at, direct.pk), (wallet.payment.created_at, wallet.id)],
        )

        SystemConfig.objects.update_or_create(key='provider_pass_delay_seconds_NONE', defaults={'value': '0'})
        player_user = make_provider(deposit_mode='CASH', deposit_paid=40000)
        player_account = get_or_create_account_for_legacy_user(player_user)
        profile = player_user.escort_profile
        profile.account = player_account
        profile.save(update_fields=['account'])
        player = _client(player_account, FIRST_HOST)
        recording = self.result(player.post('/api/users/recordings/', {
            'audio': audio_file(), 'title': '隔离试音', 'client_request_id': 'invite-voice',
        }, format='multipart'))
        url = f'/api/orders/orders/{direct.pk}/'
        self.result(player.post(url + 'grab/', {'recording_id': recording['id']}, format='json'))
        application = direct.applications.get(applicant=player_account)
        self.result(sample.buyer.post(url + f'applications/{application.pk}/select/', {}, format='json'))
        direct = self.complete_and_approve(direct.pk, player, staff)
        case = self.result(sample.buyer.post(url + 'aftersale/', {
            'reason': '隔离核对履约', 'client_request_id': 'invite-direct-case',
        }, format='json'))
        mature_at = timezone.now() + timedelta(days=7)
        with patch('django.utils.timezone.now', return_value=mature_at):
            self.assertFalse(settlement_ready(direct))
            with self.assertRaisesRegex(DirectClearingError, '售后决议'):
                post_test_clearing(direct.pk)
        closed = self.result(staff.post(f"/api/admin/aftersales/{case['id']}/resolve/",
                                        {'resolution': '已核对原履约凭证'}, format='json'))
        self.assertEqual(closed['status'], 'RESOLVED')
        with patch('django.utils.timezone.now', return_value=mature_at):
            self.assertTrue(settlement_ready(direct))
            batch = post_test_clearing(direct.pk)
            self.assertEqual(batch.version, 'SIM_V1')
            self.assertEqual(batch.transaction_id, intent.transaction_id)
            self.assertEqual(batch.snapshot['resolved_aftersales'][0]['id'], case['id'])
            self.assertEqual(post_test_clearing(direct.pk).pk, batch.pk)
            self.assertFalse(process_order(direct.pk))
            direct.refresh_from_db()
            self.assertIsNone(direct.settled_at)
            self.assertFalse(ConsumptionConfirmation.objects.filter(order=direct).exists())
            self.assertFalse(Transaction.objects.filter(order=direct).exists())
            for _ in range(2):
                with store_context(sample.store):
                    result = award_invite_reward(sample.reference_id, 'invite-direct-award')
                self.assertEqual((result.state, result.order_id), ('REVIEW', direct.pk))
            self.assertFalse(InviteRewardReceipt.objects.exists())
            self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())

    def test_only_earlier_same_store_and_payer_receipts_block_wallet_award(self):
        sample = self.invite(alias='default')
        rule = self.configure(sample)
        intent = self.prepare_direct(sample, 'invite-later-direct')
        self.assertEqual(_payment_candidates([intent.order]), [])

        other_store = _store('xinan', 'store_b')
        with store_context(other_store):
            other_buyer = _boss('other-store-buyer', pk=sample.buyer_account.pk)
            other_order = make_order(_legacy(other_buyer), pk=intent.order_id, customer_account=other_buyer,
                                     amount=intent.order.amount, payment_status=Order.PaymentStatus.UNPAID)
            DirectPaymentIntent.objects.create(
                order=other_order, account=other_buyer, client_request_id=intent.client_request_id,
                merchant_order_no=intent.merchant_order_no, appid=intent.appid, mchid=intent.mchid,
                openid=intent.openid, amount_fen=intent.amount_fen,
            )
        wrong_payer = copy(intent)
        wrong_payer.openid = 'unrelated-signed-payer'
        self.callback(wrong_payer, event_id='wrong-payer')
        self.assertEqual(_payment_candidates([intent.order]), [])

        wallet = self.pay(sample, 'invite-first-wallet')
        self.callback(intent, event_id='later-direct')
        self.assertTrue(_payment_candidates([intent.order]))
        with transaction.atomic():
            DirectCallbackEnvelopeBody.objects.filter(envelope__notification_id='later-direct').update(accepted=False)
            self.assertEqual(_payment_candidates([intent.order]), [])
            transaction.set_rollback(True)
        with store_context(other_store):
            self.assertEqual(_payment_candidates([Order.objects.get(pk=intent.order_id)]), [])

        staff, _, _ = _staff('report:view', 'report:audit')
        fulfilled = self.complete_and_approve(wallet.id, wallet.player, staff)
        with patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(days=7)):
            process_order(fulfilled.pk)
            fulfilled.refresh_from_db()
            self.assertIsNotNone(fulfilled.settled_at)
            with store_context(sample.store):
                awarded = award_invite_reward(sample.reference_id, 'award-wallet-first')
                replayed = award_invite_reward(sample.reference_id, 'award-wallet-first')
        self.assertEqual((awarded.state, awarded.order_id), ('AWARDED', wallet.id))
        self.assertEqual((replayed.state, replayed.receipt.pk), ('REPLAYED', awarded.receipt.pk))
        self.assertEqual((awarded.receipt.rule_id, awarded.receipt.ledger.amount), (rule, 250))
        self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)
        self.assertEqual(DirectPaymentInbox.objects.filter(status='PENDING').count(), 2)

    def receive_signed_payment(self, intent, *, event_id, success_time=None, include_payer_total=True,
                               payment_fields=None, **amount_fields):
        payload = {
            'appid': intent.appid, 'mchid': intent.mchid, 'out_trade_no': intent.merchant_order_no,
            'transaction_id': 'tx-' + event_id, 'trade_type': 'JSAPI', 'trade_state': 'SUCCESS',
            'payer': {'openid': intent.openid},
            'amount': {'total': intent.amount_fen, 'currency': 'CNY', 'payer_currency': 'CNY'},
        }
        if include_payer_total:
            payload['amount']['payer_total'] = intent.amount_fen
        payload['amount'].update(amount_fields)
        if payment_fields:
            payload.update(payment_fields)
        if success_time is not None:
            payload['success_time'] = success_time.isoformat()
        body = self.envelope(payload, event_id=event_id, encryption_nonce=token_hex(6))
        with patch('integrations.wechatpay_v3.time.time', return_value=1700000000):
            self.assertEqual(isolated_callback(self.request(body)).status_code, 204)
        receipt = DirectPaymentInbox.objects.get(notification_id=event_id)
        self.assertEqual((receipt.status, receipt.intent_id), ('PENDING', None))
        return receipt

    def mature_wallet(self, wallet):
        staff, _, _ = _staff('report:view', 'report:audit')
        order = self.complete_and_approve(wallet.id, wallet.player, staff)
        due = timezone.now() + timedelta(days=7)
        with patch('django.utils.timezone.now', return_value=due):
            process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        return due

    def assert_unordered_receipt_blocks(self, *, event_id, time_offset=None, include_payer_total=True, **payer_fields):
        sample = self.invite(alias='default')
        self.configure(sample)
        intent = self.prepare_direct(sample, 'invite-time-unknown')
        timestamp = intent.created_at + time_offset if time_offset is not None else None
        receipt = self.receive_signed_payment(
            intent, event_id=event_id, success_time=timestamp, include_payer_total=include_payer_total, **payer_fields,
        )
        wallet = self.pay(sample, 'invite-later-wallet')
        due = self.mature_wallet(wallet)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            for _ in range(2):
                result = award_invite_reward(sample.reference_id, 'award-unknown-time')
                self.assertEqual((result.state, result.order_id), ('REVIEW', intent.order_id))
        self.assertFalse(InviteRewardReceipt.objects.exists())
        self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
        self.assertIsNone(_payment_candidates([intent.order])[0][0])
        return intent, receipt

    def test_signed_payment_without_time_or_payer_total_blocks_later_settled_wallet(self):
        intent, receipt = self.assert_unordered_receipt_blocks(
            event_id='missing-time-and-cash', include_payer_total=False,
        )
        self.assertNotIn('success_time', receipt.controlled_payload)
        self.assertNotIn('payer_total', receipt.controlled_payload['amount'])
        reviewed = process_payment_inbox(receipt.pk)
        self.assertEqual((reviewed.status, reviewed.intent_id), ('REVIEW', intent.pk))
        self.assertEqual(reviewed.last_error, 'EVIDENCE_REQUIRES_REVIEW')
        intent.refresh_from_db()
        self.assertIsNotNone(intent.evidence_risk_at)
        self.assertEqual(intent.order.payment_status, Order.PaymentStatus.UNPAID)

    def test_signed_payment_without_success_time_blocks_later_settled_wallet(self):
        self.assert_unordered_receipt_blocks(event_id='missing-success-time')

    def test_signed_payment_time_after_receipt_blocks_later_settled_wallet(self):
        self.assert_unordered_receipt_blocks(event_id='future-success-time', time_offset=timedelta(days=1))

    def test_signed_payment_time_before_intent_blocks_later_settled_wallet(self):
        self.assert_unordered_receipt_blocks(event_id='early-success-time', time_offset=-timedelta(days=1))

    def test_time_unknown_receipt_from_another_merchant_does_not_block_reward(self):
        sample = self.invite(alias='default')
        rule = self.configure(sample)
        intent = self.prepare_direct(sample, 'invite-merchant-intent')
        wrong_protocol = copy(self.callback_config.protocol)
        wrong_protocol.merchant_id = 'mch-invite-other'
        wrong_config = replace(self.callback_config, protocol=wrong_protocol)
        with override_settings(WECHAT_DIRECT_CALLBACK_TEST_CONFIG=wrong_config):
            receipt = self.receive_signed_payment(intent, event_id='wrong-merchant')
        self.assertEqual(receipt.merchant_id, wrong_protocol.merchant_id)

        wallet = self.pay(sample, 'invite-qualified-wallet')
        due = self.mature_wallet(wallet)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            awarded = award_invite_reward(sample.reference_id, 'award-original-wallet')
            replayed = award_invite_reward(sample.reference_id, 'award-original-wallet')
        self.assertEqual((awarded.state, awarded.order_id), ('AWARDED', wallet.id))
        self.assertEqual((replayed.state, replayed.receipt.pk), ('REPLAYED', awarded.receipt.pk))
        self.assertEqual((awarded.receipt.rule_id, awarded.receipt.ledger.amount), (rule, 250))
        self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)

    def test_wallet_paid_before_direct_order_uses_original_rule_despite_unknown_channel_time(self):
        sample = self.invite(alias='default')
        original_rule = self.configure(sample)
        wallet = self.pay(sample, 'invite-earliest-wallet')
        self.configure(sample, original_rule, minimum=11000, points=500, key='later-wallet-rule')
        intent = self.prepare_direct(sample, 'invite-later-unknown')
        self.assertLess(wallet.payment.created_at, intent.order.created_at)
        self.receive_signed_payment(intent, event_id='later-missing-amount', include_payer_total=False)
        due = self.mature_wallet(wallet)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            awarded = award_invite_reward(sample.reference_id, 'award-earliest-wallet')
            replayed = award_invite_reward(sample.reference_id, 'award-earliest-wallet')
        self.assertEqual((awarded.state, awarded.order_id), ('AWARDED', wallet.id))
        self.assertEqual((replayed.state, replayed.receipt.pk), ('REPLAYED', awarded.receipt.pk))
        self.assertEqual((awarded.receipt.rule_id, awarded.receipt.ledger.amount), (original_rule, 250))
        self.assertEqual(InviteRewardReceipt.objects.count(), 1)
        self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)
        self.assertEqual(
            [(paid_at, order.pk) for paid_at, _, order, _ in _payment_candidates([
                intent.order, Order.objects.get(pk=wallet.id),
            ])],
            [(wallet.payment.created_at, wallet.id), (None, intent.order_id)],
        )

    def test_signed_payment_over_order_total_blocks_later_settled_wallet(self):
        intent, receipt = self.assert_unordered_receipt_blocks(
            event_id='payer-over-total', time_offset=timedelta(), payer_total=1001,
        )
        self.assertEqual((intent.amount_fen, receipt.controlled_payload['amount']['payer_total']), (1000, 1001))
        reviewed = process_payment_inbox(receipt.pk)
        self.assertEqual((reviewed.status, reviewed.intent_id, reviewed.last_error),
                         ('REVIEW', intent.pk, 'EVIDENCE_REQUIRES_REVIEW'))


    def test_bound_receipts_with_invalid_payment_evidence_stay_in_review(self):
        sample = self.invite(alias='default')
        cases = (
            ('payer-negative', {'payer_total': -1}, {}, 'EVIDENCE_REQUIRES_REVIEW'),
            ('payer-text', {'payer_total': '1000'}, {}, 'EVIDENCE_REQUIRES_REVIEW'),
            ('payer-boolean', {'payer_total': True}, {}, 'EVIDENCE_REQUIRES_REVIEW'),
            ('payer-bad-currency', {'payer_currency': True}, {}, 'EVIDENCE_REQUIRES_REVIEW'),
            ('payer-foreign', {'payer_currency': 'USD'}, {}, 'PAYMENT_REQUIRES_REVIEW'),
            ('wrong-total', {'total': 999, 'payer_total': 999}, {}, 'PAYMENT_EVIDENCE_CONFLICT'),
            ('wrong-currency', {'currency': 'USD'}, {}, 'EVIDENCE_REQUIRES_REVIEW'),
            ('wrong-trade-state', {}, {'trade_state': 'NOTPAY'}, 'EVIDENCE_REQUIRES_REVIEW'),
            ('no-transaction', {}, {'transaction_id': None}, 'EVIDENCE_REQUIRES_REVIEW'),
        )
        for event_id, amount, payment, reason in cases:
            with self.subTest(event_id=event_id):
                intent = self.prepare_direct(sample, event_id)
                receipt = self.receive_signed_payment(
                    intent, event_id=event_id, success_time=intent.created_at, payment_fields=payment, **amount,
                )
                candidates = _payment_candidates([intent.order])
                reviewed = process_payment_inbox(receipt.pk)
                self.assertEqual((reviewed.status, reviewed.intent_id, reviewed.last_error),
                                 ('REVIEW', intent.pk, reason))
                intent.refresh_from_db()
                self.assertEqual(intent.order.payment_status, Order.PaymentStatus.UNPAID)
                self.assertEqual(candidates, [(None, 0, intent.order, None)])

    def test_conflicting_success_receipts_keep_a_bound_order_in_review(self):
        sample = self.invite(alias='default')
        intent = self.prepare_direct(sample, 'invite-conflicting-payment')
        first = self.receive_signed_payment(intent, event_id='first-tx', success_time=intent.created_at)
        self.assertEqual(_payment_candidates([intent.order]), [(intent.created_at, 0, intent.order, None)])
        second = self.receive_signed_payment(intent, event_id='second-tx', success_time=intent.created_at)
        candidates = _payment_candidates([intent.order])
        with patch('orders.direct_payment._notify_paid'):
            self.assertEqual(process_payment_inbox(first.pk).status, 'DONE')
        reviewed = process_payment_inbox(second.pk)
        self.assertEqual((reviewed.status, reviewed.intent_id, reviewed.last_error),
                         ('REVIEW', intent.pk, 'PAYMENT_EVIDENCE_CONFLICT'))
        self.assertEqual(candidates, [(None, 0, intent.order, None)])

    def confirmed_direct_and_wallet(self, *, wallet_before_order=False):
        sample = self.invite(alias='default')
        rule = self.configure(sample)
        if wallet_before_order:
            wallet = self.pay(sample, 'wallet-verified-after')
            intent = self.prepare_direct(sample, 'invite-verified-direct')
        else:
            intent = self.prepare_direct(sample, 'invite-verified-direct')
            wallet = self.pay(sample, 'wallet-verified-after')
        self.configure(sample, rule, minimum=11000, points=500, key='later-wallet-rule')
        first = self.receive_signed_payment(intent, event_id='direct-confirmed', success_time=timezone.now())
        with patch('orders.direct_payment._notify_paid'):
            confirmed = process_payment_inbox(first.pk)
        self.assertEqual((confirmed.status, confirmed.intent_id), ('DONE', intent.pk))
        intent.refresh_from_db()
        self.assertEqual((intent.status, intent.order.payment_status), ('PAID', 'PAID'))
        self.assertLess(wallet.payment.created_at, intent.paid_at)
        return sample, rule, intent, wallet

    def test_confirmed_direct_with_pending_conflict_blocks_wallet_paid_after_order_creation(self):
        sample, _, intent, wallet = self.confirmed_direct_and_wallet()
        self.assertLess(intent.order.created_at, wallet.payment.created_at)
        unprocessed = self.receive_signed_payment(
            intent, event_id='direct-conflict', success_time=intent.created_at,
            payment_fields={'transaction_id': intent.transaction_id},
        )
        due = self.mature_wallet(wallet)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            for _ in range(2):
                result = award_invite_reward(sample.reference_id, 'award-pending-conflict')
                self.assertEqual((result.state, result.order_id), ('REVIEW', intent.order_id))
        self.assertFalse(InviteRewardReceipt.objects.exists())
        self.assertFalse(PointLedger.objects.filter(kind=POINT_KIND).exists())
        unprocessed.refresh_from_db()
        intent.refresh_from_db()
        self.assertEqual((unprocessed.status, unprocessed.intent_id, intent.status), ('PENDING', None, 'PAID'))
        reviewed = process_payment_inbox(unprocessed.pk)
        self.assertEqual((reviewed.status, reviewed.intent_id, reviewed.last_error),
                         ('REVIEW', intent.pk, 'PAYMENT_EVIDENCE_CONFLICT'))

    def test_confirmed_direct_with_pending_conflict_keeps_wallet_paid_before_order_first(self):
        sample, rule, intent, wallet = self.confirmed_direct_and_wallet(wallet_before_order=True)
        self.assertLess(wallet.payment.created_at, intent.order.created_at)
        self.receive_signed_payment(
            intent, event_id='direct-conflict', success_time=intent.created_at,
            payment_fields={'transaction_id': intent.transaction_id},
        )
        due = self.mature_wallet(wallet)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            awarded = award_invite_reward(sample.reference_id, 'award-wallet-before-direct')
            replayed = award_invite_reward(sample.reference_id, 'award-wallet-before-direct')
        self.assertEqual((awarded.state, awarded.order_id), ('AWARDED', wallet.id))
        self.assertEqual((replayed.state, replayed.receipt.pk), ('REPLAYED', awarded.receipt.pk))
        self.assertEqual((awarded.receipt.rule_id, awarded.receipt.ledger.amount), (rule, 250))
        self.assertEqual(InviteRewardReceipt.objects.count(), 1)
        self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)
        self.assertEqual(_payment_candidates([intent.order]), [(None, 0, intent.order, None)])

    def test_confirmed_direct_duplicate_without_payer_total_preserves_earlier_wallet_payment(self):
        sample, rule, intent, wallet = self.confirmed_direct_and_wallet()
        self.assertLess(intent.order.created_at, wallet.payment.created_at)
        duplicate = self.receive_signed_payment(
            intent, event_id='direct-repeat', success_time=intent.paid_at, include_payer_total=False,
            payment_fields={'transaction_id': intent.transaction_id},
        )
        due = self.mature_wallet(wallet)
        with store_context(sample.store), patch('django.utils.timezone.now', return_value=due):
            awarded = award_invite_reward(sample.reference_id, 'award-before-confirmed-direct')
            replayed = award_invite_reward(sample.reference_id, 'award-before-confirmed-direct')
        self.assertEqual((awarded.state, awarded.order_id), ('AWARDED', wallet.id))
        self.assertEqual((replayed.state, replayed.receipt.pk), ('REPLAYED', awarded.receipt.pk))
        self.assertEqual((awarded.receipt.rule_id, awarded.receipt.ledger.amount), (rule, 250))
        self.assertEqual(PointLedger.objects.filter(kind=POINT_KIND).count(), 1)
        processed = process_payment_inbox(duplicate.pk)
        self.assertEqual((processed.status, processed.intent_id), ('DONE', intent.pk))
        intent.refresh_from_db()
        self.assertEqual(intent.status, 'PAID')
