import shutil
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.points_redemption_config import save_points_terms
from coupons.models import Coupon, UserCoupon
from engagement.models import MemberProfile, PointFundingLot
from engagement.services import config
from orders.models import (GameCategory, Order, OrderAddonConsumption, OrderAddonPayment,
                           OrderAddonRefund, OrderAddonRefundDecision,
                           OrderAddonRefundEarningDeduction,
                           OrderAddonRefundMainSegmentDeduction,
                           OrderAddonRefundParticipant, OrderAddonRefundProposal,
                           OrderPointsRedemption, OrderPointsRefund, OrderRefund,
                           ServiceAddonConfiguration, ServiceAddonPriceOption)
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_console_user, make_service
from orders.tests.test_reservation_api import ReservationApiTestBase, prepare_reservation_payment, slot
from wallet.models import Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, PROVIDER_WECHAT_GATE_ENABLED=False,
                   DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=False, EARLY_COMPLETION_HOURS_ENABLED=True,
                   ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                   ADDON_PAYMENT_INTERNAL_TESTING=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False)
class EarlyCompletionCouponComboTest(ReservationApiTestBase):
    def setUp(self):
        super().setUp()
        media = tempfile.mkdtemp(prefix='early-combo-media-')
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        prepare_reservation_payment(self.boss_account)
        game = GameCategory.objects.create(name='小时组合测试游戏')
        self.service.price = 1000
        self.service.price_unit = '小时'
        self.service.commission_rate = 20
        self.service.game_category = game
        self.service.save(update_fields=['price', 'price_unit', 'commission_rate', 'game_category'])
        profile = self.provider.escort_profile
        profile.deposit_mode, profile.deposit_paid = 'CASH', profile.effective_deposit_required
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        profile.service_items.add(self.service)
        self.boss_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.boss_account)[0])
        self.provider_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider_account)[0])

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def paid_hourly_order(self, *, coupon=None, hours=2, start_hour=10):
        start = slot(hour=start_hour)
        booking = self.ok(self.boss_client.post('/api/orders/reservations/', {
            'service_id': self.service.pk, 'provider_account_id': self.provider_account.pk,
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=hours)).isoformat(),
        }, format='json'))
        path = f"/api/orders/reservations/{booking['id']}/"
        self.ok(self.provider_client.post(path + 'confirm/', {}, format='json'))
        owned = UserCoupon.objects.create(account=self.boss_account, coupon=coupon) if coupon else None
        quote = self.ok(self.boss_client.get(path + 'quote/'))
        payload = {'expected_service': quote['service'], 'client_request_id': f'hourly-combo-{hours}-{booking['id']}',
                   'discount_selection_token': quote['discount_selection_token']}
        if coupon:
            option = next(item for item in quote['discount_options'] if item['coupon_id'] == owned.pk)
            payload.update(expected_amount=option['amount'],
                           discount_selection_token=option['selection_token'])
        else:
            payload.update(expected_amount=quote['amount'])
        started_at = timezone.now() - timedelta(seconds=6000)
        with patch('django.utils.timezone.now', return_value=started_at):
            result = self.ok(self.boss_client.post(path + 'convert/', payload, format='json'))
        order = Order.objects.get(pk=result['order']['id'])
        with patch('django.utils.timezone.now', return_value=started_at):
            self.ok(self.provider_client.post(f'/api/orders/orders/{order.pk}/start/',
                                              {'entry_image': flow.screenshot()}, format='multipart'))
        order.refresh_from_db()
        return order, owned

    def confirm(self, order, client, actual_seconds, request_id, **extra):
        at = order.in_service_at + timedelta(seconds=actual_seconds + 1)
        with patch('orders.early_completion_hours.now', return_value=at):
            response = client.post(f'/api/orders/orders/{order.pk}/early-completion/hours/',
                {'actual_seconds': actual_seconds, 'client_request_id': request_id, **extra}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['data']

    def complete(self, order):
        return self.ok(self.provider_client.post(
            f'/api/orders/orders/{order.pk}/complete/',
            {'completion_image': flow.screenshot(), 'client_request_id': f'complete-{order.pk}'},
            format='multipart'))

    def coupon_order(self, *, threshold, face, hours=2):
        coupon = Coupon.objects.create(name=f'满{threshold // 10}减{face // 10}', discount_type='THRESHOLD',
                                       threshold=threshold, amount=face, service_ids=[self.service.pk])
        return self.paid_hourly_order(coupon=coupon, hours=hours)

    def add_addon(self, order, *, price=1000, name='加购项目', request_id='addon-intent'):
        game = self.service.game_category
        addon_service = make_service(name=name, is_addon=True, game_category=game)
        config = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon_service,
            enabled=True, conditions='', condition_mode='NONE', version=2)
        ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=price)
        intent = self.ok(self.boss_client.post(f'/api/orders/orders/{order.pk}/addons/intents/', {
            'addon_id': addon_service.pk, 'unit': 'HOUR', 'quantity': 1, 'configuration_version': 2,
            'provider_account_id': self.provider_account.pk, 'request_id': request_id,
            'expected_amount': price, 'gift_balance_amount': 0, 'compensation_balance_amount': 0,
        }, format='json'))
        self.ok(self.boss_client.post(
            f'/api/orders/orders/{order.pk}/addons/intents/{intent["id"]}/pay/', {}, format='json'))
        return OrderAddonPayment.objects.get(intent_id=intent['id'])

    def test_threshold_coupon_retained_service_below_threshold_refunds_difference(self):
        order, owned = self.coupon_order(threshold=2000, face=400)
        self.assertEqual((order.original_amount, order.coupon_discount, order.amount), (2000, 400, 1600))
        Coupon.objects.filter(pk=owned.coupon_id).update(threshold=1000, amount=1000)
        before = Wallet.objects.get(account=self.boss_account).balance
        actual = 5400
        self.assertEqual(self.confirm(order, self.provider_client, actual, 'coupon-provider')['state'],
                         'AWAITING_OTHER_PARTY')
        agreed = self.confirm(order, self.boss_client, actual, 'coupon-boss')
        self.assertEqual((agreed['state'], agreed['billable_seconds'], agreed['refund_amount'],
                          agreed['refund_coins'], agreed['coin_units_per_coin']),
                         ('AGREED', 5400, 100, 10, 10))
        self.assertEqual(agreed['retained_amount'], 1500)
        self.complete(order)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), (Order.Status.COMPLETED, 'PARTIALLY_REFUNDED'))
        refund = order.refund_records.get()
        self.assertEqual((refund.amount, refund.customer_transaction.amount,
                          refund.customer_transaction.coin_units_per_coin), (100, 100, 10))
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, before + 100)
        self.assertEqual(refund.benefit_effects['hourly_retained_split']['retained_amount'], 1500)
        self.assertEqual(refund.benefit_effects['hourly_retained_split']['provider_income'], 1200)
        self.assertEqual(refund.benefit_effects['hourly_retained_split']['shop_income'], 300)
        self.assertEqual(refund.benefit_effects['order_coupon_results'][0]['outcome'], 'NOT_RETURNED')
        owned.refresh_from_db()
        self.assertEqual(owned.status, 'USED')
        self.assertEqual(self.ok(self.boss_client.get(
            f'/api/orders/orders/{order.pk}/early-completion/hours/'))['state'], 'APPLIED')

    def test_threshold_coupon_retained_service_higher_than_deal_keeps_original_discount_pro_rata(self):
        order, owned = self.coupon_order(threshold=2000, face=800)
        self.assertEqual((order.original_amount, order.coupon_discount, order.amount), (2000, 800, 1200))
        before = Wallet.objects.get(account=self.boss_account).balance
        actual = 5400
        self.confirm(order, self.provider_client, actual, 'coupon-provider')
        agreed = self.confirm(order, self.boss_client, actual, 'coupon-boss')
        self.assertEqual((agreed['billable_seconds'], agreed['refund_amount'], agreed['retained_amount']),
                         (5400, 300, 900))
        self.complete(order)
        order.refresh_from_db()
        refund = order.refund_records.get()
        self.assertEqual((refund.amount, refund.customer_transaction.amount), (300, 300))
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, before + 300)
        self.assertEqual(refund.benefit_effects['hourly_retained_split']['retained_amount'], 900)
        self.assertEqual(refund.benefit_effects['hourly_retained_split']['provider_income'], 720)
        self.assertEqual(refund.benefit_effects['hourly_retained_split']['shop_income'], 180)
        owned.refresh_from_db()
        self.assertEqual(owned.status, 'USED')


    def test_selected_unperformed_addon_refunds_separately_and_unselected_stays(self):
        order, owned = self.coupon_order(threshold=2000, face=400)
        first = self.add_addon(order, name='加购一', price=1000, request_id='addon-first')
        second = self.add_addon(order, name='加购二', price=800, request_id='addon-second')
        wallet_before = Wallet.objects.get(account=self.boss_account).balance
        actual = 5400
        first_state = self.confirm(order, self.provider_client, actual, 'addon-provider',
                                   selected_addon_payment_ids=[first.pk])
        self.assertEqual(first_state['selected_addon_payment_ids'], [first.pk])
        self.assertEqual(first_state['selected_addons'][0]['payment_id'], first.pk)
        denied = self.confirm_response(order, self.boss_client, actual, 'addon-boss-missing')
        self.assertEqual(denied.status_code, 409, denied.data)
        changed = self.confirm_response(order, self.boss_client, actual, 'addon-boss-other',
                                        selected_addon_payment_ids=[second.pk])
        self.assertEqual(changed.status_code, 409, changed.data)
        agreed = self.confirm(order, self.boss_client, actual, 'addon-boss',
                              selected_addon_payment_ids=[first.pk])
        self.assertEqual(agreed['state'], 'AGREED')
        replay = self.confirm(order, self.provider_client, actual, 'addon-provider',
                              selected_addon_payment_ids=[first.pk])
        self.assertEqual(replay, first_state)
        self.complete(order)
        order.refresh_from_db()
        refunds = list(order.refund_records.all())
        self.assertEqual(len(refunds), 1)
        main = refunds[0]
        self.assertEqual((main.amount, main.customer_transaction.amount), (100, 100))
        addons = main.benefit_effects['hourly_completion_addons']
        self.assertEqual([row['payment_id'] for row in addons], [first.pk])
        selected_tx = Transaction.objects.get(pk=addons[0]['buyer_transaction_id'])
        self.assertEqual((selected_tx.order_id, selected_tx.tx_type, selected_tx.amount,
                          selected_tx.coin_units_per_coin), (None, 'REFUND', 1000, 10))
        self.assertIn('加购退款', selected_tx.remark)
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, wallet_before + 100 + 1000)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(dict(first.allocations.values_list('kind', 'refunded_amount')), {'PREPAID': 1000})
        self.assertFalse(second.allocations.exclude(refunded_amount=0).exists())
        refund = OrderAddonRefund.objects.get(order=order)
        self.assertEqual((refund.payment_id, refund.amount, refund.buyer_transaction_id,
                          refund.buyer_coin_units_per_coin, refund.rounding_surplus,
                          refund.addon_pending_deduction, refund.main_pending_deduction,
                          refund.wallet_deduction, refund.deposit_deduction),
                         (first.pk, 1000, selected_tx.pk, 10, 0, 800, 200, 0, 0))
        self.assertEqual(list(first.refund_records.values_list('pk', flat=True)), [refund.pk])
        self.assertFalse(second.refund_records.exists())
        proposal = OrderAddonRefundProposal.objects.get(pk=refund.proposal_id)
        self.assertEqual((proposal.status, proposal.amount, proposal.payment_id), ('ACCEPTED', 1000, first.pk))
        self.assertEqual(set(proposal.decisions.values_list('account_id', 'role', 'accepted')),
                         {(self.boss_account.pk, 'BOSS', True), (self.provider_account.pk, 'PROVIDER', True)})
        participant = OrderAddonRefundParticipant.objects.get(proposal=proposal)
        self.assertEqual((participant.account_id, participant.basis, participant.burden,
                          participant.excess_burden, participant.addon_pending_deduction,
                          participant.main_pending_deduction, participant.wallet_deduction,
                          participant.deposit_deduction),
                         (self.provider_account.pk, 1000, 1000, 0, 800, 200, 0, 0))
        self.assertEqual(OrderAddonRefundEarningDeduction.objects.get(refund=refund).amount, 800)
        self.assertEqual(OrderAddonRefundMainSegmentDeduction.objects.get(
            participant=participant).amount, 200)
        self.assertEqual(OrderAddonRefundDecision.objects.filter(proposal=proposal).count(), 2)
        from orders.addon_main_deduction import deductions_at
        from orders.addon_main_segment_deduction import verified_deductions
        from orders.addon_payment import verify_receipt
        self.assertEqual(deductions_at(order), {self.provider_account.pk: 200})
        self.assertEqual(sum(verified_deductions(order).values()), 200)
        verify_receipt(first)
        verify_receipt(second)
        replay_after = self.confirm(order, self.provider_client, actual, 'addon-provider',
                                    selected_addon_payment_ids=[first.pk])
        self.assertEqual(replay_after, first_state)
        conflict = self.confirm_response(order, self.provider_client, actual, 'addon-provider',
                                         selected_addon_payment_ids=[second.pk])
        self.assertEqual(conflict.status_code, 409, conflict.data)
        duplicate = self.confirm_response(order, self.boss_client, actual, 'addon-boss-again',
                                          selected_addon_payment_ids=[first.pk])
        self.assertEqual(duplicate.status_code, 409, duplicate.data)
        self.assertEqual(OrderRefund.objects.filter(order=order).count(), 1)
        self.assertEqual(OrderAddonRefund.objects.filter(order=order).count(), 1)
        self.assertEqual(Transaction.objects.filter(remark__contains='加购退款').count(), 1)

    def confirm_response(self, order, client, actual_seconds, request_id, **extra):
        at = order.in_service_at + timedelta(seconds=actual_seconds + 1)
        with patch('orders.early_completion_hours.now', return_value=at):
            return client.post(f'/api/orders/orders/{order.pk}/early-completion/hours/',
                {'actual_seconds': actual_seconds, 'client_request_id': request_id, **extra}, format='json')

    def test_cash_hourly_with_unperformed_addon_refunds_both_in_one_transaction(self):
        order, _ = self.paid_hourly_order(coupon=None)
        addon = self.add_addon(order, name='纯现金加购', price=1000, request_id='addon-cash')
        wallet_before = Wallet.objects.get(account=self.boss_account).balance
        self.confirm(order, self.provider_client, 5400, 'cash-provider',
                     selected_addon_payment_ids=[addon.pk])
        agreed = self.confirm(order, self.boss_client, 5400, 'cash-boss',
                              selected_addon_payment_ids=[addon.pk])
        self.assertEqual((agreed['refund_amount'], agreed['retained_amount']), (500, 1500))
        self.complete(order)
        order.refresh_from_db()
        refund = order.refund_records.get()
        self.assertEqual((refund.amount, refund.customer_transaction.amount), (500, 500))
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, wallet_before + 500 + 1000)
        self.assertEqual([row['payment_id'] for row in refund.benefit_effects['hourly_completion_addons']],
                         [addon.pk])
        addon_refund = OrderAddonRefund.objects.get(order=order, payment=addon)
        self.assertEqual((addon_refund.amount, addon_refund.addon_pending_deduction,
                          addon_refund.main_pending_deduction), (1000, 800, 200))
        self.assertEqual(refund.benefit_effects['hourly_retained_split']['provider_income'], 1200)
        self.assertEqual(refund.benefit_effects['hourly_retained_split']['shop_income'], 300)

    def test_legacy_hourly_with_refunded_addon_settles_main_pending_once(self):
        from engagement.confirmation import process_order
        from wallet.models import ProviderReport, get_platform_wallet

        order, _ = self.coupon_order(threshold=2000, face=400)
        addon = self.add_addon(order, name='结算加购', price=1000, request_id='addon-settle')
        wallet_before = Wallet.objects.get(account=self.boss_account).balance
        self.confirm(order, self.provider_client, 5400, 'addon-settle-provider',
                     selected_addon_payment_ids=[addon.pk])
        self.confirm(order, self.boss_client, 5400, 'addon-settle-boss',
                     selected_addon_payment_ids=[addon.pk])
        self.complete(order)
        order.refresh_from_db()
        addon_refund = OrderAddonRefund.objects.get(order=order, payment=addon)
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, wallet_before + 100 + 1000)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.provider_client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.provider_client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        admin = make_console_user(['report:view', 'report:audit', 'order:settle'])
        admin_account = get_or_create_account_for_legacy_user(admin)
        admin.admin_membership.account = admin_account
        admin.admin_membership.save(update_fields=['account'])
        admin_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(admin_account)[0])
        self.ok(admin_client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        with flow.settlement_time(timezone.now() + timedelta(hours=100)):
            process_order(order.pk)
            process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(list(order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME')).order_by(
            'pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
            [('INCOME', 1000, 10), ('SHOP_INCOME', 500, 10)])
        self.assertEqual(Wallet.objects.get(account=self.provider_account.pk).balance, 1000)
        self.assertEqual(get_platform_wallet().balance, 500)
        from orders.addon_main_deduction import deductions_at
        self.assertEqual(deductions_at(order), {self.provider_account.pk: 200})
        self.assertEqual(OrderAddonRefund.objects.get(pk=addon_refund.pk).main_pending_deduction, 200)
        from orders.addon_payment import verify_receipt
        verify_receipt(addon)

    def test_threshold_coupon_legacy_settles_retained_split(self):
        from engagement.confirmation import process_order
        from wallet.models import ProviderReport, get_platform_wallet

        order, _ = self.coupon_order(threshold=2000, face=400)
        self.confirm(order, self.provider_client, 5400, 'settle-provider')
        self.confirm(order, self.boss_client, 5400, 'settle-boss')
        self.complete(order)
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.provider_client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.provider_client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        admin = make_console_user(['report:view', 'report:audit', 'order:settle'])
        admin_account = get_or_create_account_for_legacy_user(admin)
        admin.admin_membership.account = admin_account
        admin.admin_membership.save(update_fields=['account'])
        admin_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(admin_account)[0])
        self.ok(admin_client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        with flow.settlement_time(timezone.now() + timedelta(hours=100)):
            process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(list(order.transactions.order_by('pk').values_list(
            'tx_type', 'amount', 'coin_units_per_coin')),
            [('PAY', -1600, 10), ('REFUND', 100, 10), ('INCOME', 1200, 10), ('SHOP_INCOME', 300, 10)])
        self.assertEqual(Wallet.objects.get(account=self.provider_account.pk).balance, 1200)
        self.assertEqual(get_platform_wallet().balance, 300)

    def test_single_party_confirmation_never_refunds(self):
        order, _ = self.coupon_order(threshold=2000, face=400)
        before = Wallet.objects.get(account=self.boss_account).balance
        self.confirm(order, self.provider_client, 5400, 'single-provider')
        self.complete(order)
        order.refresh_from_db()
        self.assertFalse(order.refund_records.exists())
        self.assertEqual(order.payment_status, Order.PaymentStatus.PAID)
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, before)
        state = self.ok(self.boss_client.get(
            f'/api/orders/orders/{order.pk}/early-completion/hours/'))
        self.assertEqual(state['state'], 'CLOSED_WITHOUT_AGREEMENT')

    def test_addon_selection_rejects_malformed_performed_foreign_and_refunded(self):
        order, _ = self.coupon_order(threshold=2000, face=400)
        good = self.add_addon(order, name='合格加购', price=1000, request_id='addon-good')
        performed = self.add_addon(order, name='已履约加购', price=1000, request_id='addon-performed')
        refunded = self.add_addon(order, name='已退加购', price=1000, request_id='addon-refunded')
        other_order, _ = self.paid_hourly_order(coupon=Coupon.objects.create(
            name='满200减40他单', discount_type='THRESHOLD', threshold=2000, amount=400,
            service_ids=[self.service.pk]), start_hour=12)
        foreign = self.add_addon(other_order, name='他单加购', price=1000, request_id='addon-foreign')
        OrderAddonConsumption.objects.create(payment=performed, account=self.boss_account,
            business_cycle=self.boss_account.business_cycle, paid_units=performed.intent.amount,
            principal_units=performed.principal)
        refunded.allocations.update(refunded_amount=1000)
        for selection in ({'selected_addon_payment_ids': [good.pk, good.pk]},
                          {'selected_addon_payment_ids': ['x']},
                          {'selected_addon_payment_ids': [0]}):
            response = self.confirm_response(order, self.provider_client, 5400, 'bad-shape', **selection)
            self.assertEqual(response.status_code, 400, response.data)
        for selection, request_id in (([performed.pk], 'performed'), ([foreign.pk], 'foreign'),
                                      ([refunded.pk], 'refunded'), ([good.pk, foreign.pk], 'mixed')):
            response = self.confirm_response(order, self.provider_client, 5400, request_id,
                                             selected_addon_payment_ids=selection)
            self.assertEqual(response.status_code, 409, response.data)
            self.assertFalse(OrderRefund.objects.filter(order=order).exists())
            self.assertFalse(OrderRefund.objects.filter(order=other_order).exists())
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, 100000 - 1600 - 1000 - 1000 - 1000 - 1600 - 1000)
        self.assertFalse(OrderAddonPayment.objects.filter(refund_records__isnull=False).exists())

EARLY_POINTS_SQLITE_SETTINGS = dict(
    LEGACY_FORCE_AUTH_COMPAT=False, PROVIDER_WECHAT_GATE_ENABLED=False,
    DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
    POINTS_REDEMPTION_PREVIEW_ENABLED=True, POINTS_USAGE_SWITCHES_ENABLED=True,
    SERVICE_ORDER_POINTS_RECEIPT_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
    SERVICE_POINTS_CHECKOUT_TESTING=True, SERVICE_POINTS_ASSIGN_TESTING=True,
    SERVICE_POINTS_REPORT_TESTING=True,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
    REQUIRE_RECHARGE_PROOF=False, EARLY_COMPLETION_HOURS_ENABLED=True,
    ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    ADDON_PAYMENT_INTERNAL_TESTING=True,
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
)

EARLY_POINTS_MYSQL_SETTINGS = dict(
    LEGACY_FORCE_AUTH_COMPAT=False, PROVIDER_WECHAT_GATE_ENABLED=False,
    DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True, DISCOUNT_OPTIONS_PREVIEW_ENABLED=True,
    POINTS_REDEMPTION_PREVIEW_ENABLED=True, POINTS_USAGE_SWITCHES_ENABLED=True,
    SERVICE_ORDER_POINTS_RECEIPT_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
    SERVICE_POINTS_MYSQL_ENABLED=True, RECEIPT_USAGE_LEDGER_ENABLED=True,
    PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
    SERVICE_POINTS_CHECKOUT_TESTING=False, SERVICE_POINTS_ASSIGN_TESTING=False,
    SERVICE_POINTS_REPORT_TESTING=False,
    ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
    REQUIRE_RECHARGE_PROOF=False, EARLY_COMPLETION_HOURS_ENABLED=True,
    ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
    ADDON_PAYMENT_INTERNAL_TESTING=True,
    KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
)


class EarlyCompletionPointsComboTest(ReservationApiTestBase):
    def setUp(self):
        points_settings = EARLY_POINTS_MYSQL_SETTINGS if connection.vendor == 'mysql' else EARLY_POINTS_SQLITE_SETTINGS
        settings_override = override_settings(**points_settings)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        super().setUp()
        media = tempfile.mkdtemp(prefix='early-combo-media-')
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        config()
        game = GameCategory.objects.create(name='积分组合测试游戏')
        self.service.price = 1000
        self.service.price_unit = '小时'
        self.service.commission_rate = 20
        self.service.game_category = game
        self.service.save(update_fields=['price', 'price_unit', 'commission_rate', 'game_category'])
        wallet = Wallet.objects.get(account=self.boss_account)
        self.prepaid_lot = PointFundingLot.objects.create(account=self.boss_account,
            source_key='early-completion-points-principal', kind=PointFundingLot.Kind.PREPAID,
            remaining=wallet.balance)
        self.profile, _ = MemberProfile.objects.update_or_create(account=self.boss_account,
            defaults={'points_balance': 100000})
        save_points_terms(group_point_hundredths=10000, group_coin_units=200,
                          max_ratio_basis_points=5000, version=0, audit=lambda *_: None)
        profile = self.provider.escort_profile
        profile.deposit_mode, profile.deposit_paid = 'CASH', profile.effective_deposit_required
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        profile.service_items.add(self.service)
        self.boss_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.boss_account)[0])
        self.provider_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(self.provider_account)[0])

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return response.data['data']

    def add_addon(self, order, *, price=1000, name='加购项目', request_id='addon-intent'):
        game = self.service.game_category
        addon_service = make_service(name=name, is_addon=True, game_category=game)
        config = ServiceAddonConfiguration.objects.create(service=self.service, addon=addon_service,
            enabled=True, conditions='', condition_mode='NONE', version=2)
        ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=price)
        intent = self.ok(self.boss_client.post(f'/api/orders/orders/{order.pk}/addons/intents/', {
            'addon_id': addon_service.pk, 'unit': 'HOUR', 'quantity': 1, 'configuration_version': 2,
            'provider_account_id': self.provider_account.pk, 'request_id': request_id,
            'expected_amount': price, 'gift_balance_amount': 0, 'compensation_balance_amount': 0,
        }, format='json'))
        self.ok(self.boss_client.post(
            f'/api/orders/orders/{order.pk}/addons/intents/{intent["id"]}/pay/', {}, format='json'))
        return OrderAddonPayment.objects.get(intent_id=intent['id'])

    def paid_points_order(self, *, coupon=None, selected_points=30000, hours=2):
        start = slot(hour=10)
        booking = self.ok(self.boss_client.post('/api/orders/reservations/', {
            'service_id': self.service.pk, 'provider_account_id': self.provider_account.pk,
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=hours)).isoformat(),
        }, format='json'))
        path = f"/api/orders/reservations/{booking['id']}/"
        self.ok(self.provider_client.post(path + 'confirm/', {}, format='json'))
        params = {'preview_points_hundredths': selected_points}
        owned = None
        if coupon:
            owned = UserCoupon.objects.create(account=self.boss_account, coupon=coupon)
            params['user_coupon_id'] = owned.pk
        quote = self.ok(self.boss_client.get(path + 'quote/', params))
        option = next((item for item in quote['discount_options'] if item['coupon_id'] == (owned.pk if owned else None)), None)
        payload = {
            'discount_selection_token': option['selection_token'] if option else quote['discount_selection_token'],
            'points_checkout_test_token': quote['points_preview']['checkout_test_token'],
            'expected_amount': quote['points_preview']['estimated_payable_units'],
            'expected_service': quote['service'], 'client_request_id': 'hourly-points-combo',
        }
        started_at = timezone.now() - timedelta(seconds=6000)
        with patch('django.utils.timezone.now', return_value=started_at):
            result = self.ok(self.boss_client.post(path + 'convert/', payload, format='json'))
        order = Order.objects.get(pk=result['order']['id'])
        with patch('django.utils.timezone.now', return_value=started_at):
            self.ok(self.provider_client.post(f'/api/orders/orders/{order.pk}/start/',
                                              {'entry_image': flow.screenshot()}, format='multipart'))
        order.refresh_from_db()
        return order, owned

    def confirm(self, order, client, actual_seconds, request_id, **extra):
        at = order.in_service_at + timedelta(seconds=actual_seconds + 1)
        with patch('orders.early_completion_hours.now', return_value=at):
            response = client.post(f'/api/orders/orders/{order.pk}/early-completion/hours/',
                {'actual_seconds': actual_seconds, 'client_request_id': request_id, **extra}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['data']

    def test_coupon_and_points_hourly_early_completion_returns_proportional_assets(self):
        coupon = Coupon.objects.create(name='满200减20', discount_type='THRESHOLD',
                                       threshold=2000, amount=200, service_ids=[self.service.pk])
        order, owned = self.paid_points_order(coupon=coupon)
        receipt = OrderPointsRedemption.objects.get(order=order)
        self.assertEqual((order.original_amount, order.coupon_discount, order.amount), (2000, 200, 1200))
        self.assertEqual((receipt.deal_units, receipt.paid_units, receipt.discount_units,
                          receipt.points_hundredths), (1800, 1200, 600, 30000))
        wallet_before = Wallet.objects.get(account=self.boss_account).balance
        points_before = MemberProfile.objects.get(account=self.boss_account).points_balance
        actual = 5400
        self.confirm(order, self.provider_client, actual, 'points-provider')
        agreed = self.confirm(order, self.boss_client, actual, 'points-boss')
        self.assertEqual((agreed['state'], agreed['billable_seconds'], agreed['refund_amount'],
                          agreed['refund_coins'], agreed['refund_equivalent_units'],
                          agreed['refund_points_hundredths']),
                         ('AGREED', 5400, 200, 20, 300, 5000))
        self.assertGreater(points_before, 0)
        self.ok(self.provider_client.post(f'/api/orders/orders/{order.pk}/complete/',
            {'completion_image': flow.screenshot(), 'client_request_id': 'complete-points'},
            format='multipart'))
        order.refresh_from_db()
        refund = order.refund_records.get()
        proof = OrderPointsRefund.objects.get(refund=refund)
        self.assertEqual((refund.amount, proof.coin_units, proof.equivalent_units,
                          proof.points_hundredths, proof.is_final),
                         (200, 200, 300, 5000, False))
        self.assertEqual(proof.coin_transaction.amount, 200)
        self.assertEqual(proof.coin_transaction.coin_units_per_coin, 10)
        self.assertEqual(proof.points_ledger.kind, 'ORDER_POINTS_RETURN')
        self.assertEqual(proof.points_ledger.amount, 5000)
        self.assertEqual(proof.points_ledger.event_key, f'order:{order.pk}:points-return:{refund.pk}')
        self.assertEqual(proof.points_ledger.order_id, order.pk)
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, wallet_before + 200)
        self.assertEqual(MemberProfile.objects.get(account=self.boss_account).points_balance,
                         points_before + 5000)
        self.assertEqual(refund.benefit_effects['hourly_retained_split']['retained_amount'], 1500)
        self.assertEqual(refund.benefit_effects['order_coupon_results'][0]['outcome'], 'NOT_RETURNED')
        self.assertEqual(refund.benefit_effects['hourly_points_refund']['points_hundredths'], 5000)
        self.assertEqual(self.ok(self.boss_client.get(
            f'/api/orders/orders/{order.pk}/early-completion/hours/'))['state'], 'APPLIED')
        owned.refresh_from_db()
        self.assertEqual(owned.status, 'USED')




    def test_coupon_points_hourly_early_completion_settles_retained_split(self):
        from engagement.confirmation import process_order
        from wallet.models import ProviderReport, get_platform_wallet

        coupon = Coupon.objects.create(name='满200减20', discount_type='THRESHOLD',
                                       threshold=2000, amount=200, service_ids=[self.service.pk])
        order, owned = self.paid_points_order(coupon=coupon)
        self.confirm(order, self.provider_client, 5400, 'points-settle-provider')
        self.confirm(order, self.boss_client, 5400, 'points-settle-boss')
        self.ok(self.provider_client.post(f'/api/orders/orders/{order.pk}/complete/',
            {'completion_image': flow.screenshot(), 'client_request_id': 'complete-points-settle'},
            format='multipart'))
        order.refresh_from_db()
        from orders.early_completion_hours import early_points_return_applied
        from orders.points_business_access import _needs_negotiation_posting
        self.assertTrue(early_points_return_applied(order))
        self.assertFalse(_needs_negotiation_posting(
            order, 'report', maturing_waiver=False, addon=False, transfers=False))
        self.assertFalse(_needs_negotiation_posting(
            order, 'settlement', maturing_waiver=False, addon=False, transfers=False))
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.provider_client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.provider_client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        admin = make_console_user(['report:view', 'report:audit', 'order:settle'])
        admin_account = get_or_create_account_for_legacy_user(admin)
        admin.admin_membership.account = admin_account
        admin.admin_membership.save(update_fields=['account'])
        admin_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(admin_account)[0])
        self.ok(admin_client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        with flow.settlement_time(timezone.now() + timedelta(hours=100)):
            process_order(order.pk)
            process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(list(order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME')).order_by(
            'pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
            [('INCOME', 1200, 10), ('SHOP_INCOME', 300, 10)])
        self.assertEqual(Wallet.objects.get(account=self.provider_account.pk).balance, 1200)
        self.assertEqual(get_platform_wallet().balance, 300)

    def test_points_hourly_with_refunded_addon_settles_retained_split(self):
        from engagement.confirmation import process_order
        from wallet.models import ProviderReport, get_platform_wallet

        order, _ = self.paid_points_order(coupon=None)
        addon = self.add_addon(order, name='积分结算加购', price=1000, request_id='points-settle-addon')
        self.confirm(order, self.provider_client, 5400, 'points-addon-settle-provider',
                     selected_addon_payment_ids=[addon.pk])
        self.confirm(order, self.boss_client, 5400, 'points-addon-settle-boss',
                     selected_addon_payment_ids=[addon.pk])
        self.ok(self.provider_client.post(f'/api/orders/orders/{order.pk}/complete/',
            {'completion_image': flow.screenshot(), 'client_request_id': 'complete-points-addon-settle'},
            format='multipart'))
        order.refresh_from_db()
        from orders.early_completion_hours import early_points_return_applied
        from orders.points_business_access import _needs_negotiation_posting
        self.assertTrue(early_points_return_applied(order))
        self.assertFalse(_needs_negotiation_posting(
            order, 'report', maturing_waiver=False, addon=True, transfers=False))
        self.assertFalse(_needs_negotiation_posting(
            order, 'settlement', maturing_waiver=False, addon=True, transfers=False))
        report = ProviderReport.objects.get(order=order, provider=self.provider)
        self.ok(self.provider_client.post(f'/api/wallet/reports/{report.pk}/images/',
            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.provider_client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        admin = make_console_user(['report:view', 'report:audit', 'order:settle'])
        admin_account = get_or_create_account_for_legacy_user(admin)
        admin.admin_membership.account = admin_account
        admin.admin_membership.save(update_fields=['account'])
        admin_client = APIClient(HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(admin_account)[0])
        self.ok(admin_client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        report.refresh_from_db()
        self.assertEqual(report.payout_amount, 1000)
        with flow.settlement_time(timezone.now() + timedelta(hours=100)):
            process_order(order.pk)
            process_order(order.pk)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(list(order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME')).order_by(
            'pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
            [('INCOME', 1000, 10), ('SHOP_INCOME', 500, 10)])
        self.assertEqual(Wallet.objects.get(account=self.provider_account.pk).balance, 1000)
        self.assertEqual(get_platform_wallet().balance, 500)
        from orders.addon_payment import verify_receipt
        verify_receipt(addon)
        from orders.addon_main_deduction import deductions_at
        self.assertEqual(deductions_at(order), {self.provider_account.pk: 200})

    def test_non_early_points_refund_still_requires_negotiation_posting(self):
        from orders.early_completion_hours import early_points_return_applied
        from orders.points_business_access import _needs_negotiation_posting

        order, _ = self.paid_points_order(coupon=None)
        self.assertFalse(_needs_negotiation_posting(
            order, 'report', maturing_waiver=False, addon=False, transfers=False))
        OrderRefund.objects.create(order=order, amount=100, reason='非早退积分退款')
        self.assertFalse(early_points_return_applied(order))
        for phase in ('report', 'settlement'):
            self.assertTrue(_needs_negotiation_posting(
                order, phase, maturing_waiver=False, addon=False, transfers=False))
            self.assertTrue(_needs_negotiation_posting(
                order, phase, maturing_waiver=False, addon=True, transfers=False))
            self.assertTrue(_needs_negotiation_posting(
                order, phase, maturing_waiver=False, addon=False, transfers=True))
            self.assertFalse(_needs_negotiation_posting(
                order, phase, maturing_waiver=True, addon=False, transfers=False))
        self.assertFalse(_needs_negotiation_posting(
            order, 'refund', maturing_waiver=False, addon=False, transfers=False))

    def test_points_hourly_with_selected_addon_refunds_all_assets(self):
        order, _ = self.paid_points_order(coupon=None)
        addon = self.add_addon(order, name='积分单加购', price=1000, request_id='points-addon')
        receipt = OrderPointsRedemption.objects.get(order=order)
        self.assertEqual((order.original_amount, order.amount, receipt.deal_units, receipt.paid_units,
                          receipt.discount_units), (2000, 1400, 2000, 1400, 600))
        wallet_before = Wallet.objects.get(account=self.boss_account).balance
        points_before = MemberProfile.objects.get(account=self.boss_account).points_balance
        self.confirm(order, self.provider_client, 5400, 'points-addon-provider',
                     selected_addon_payment_ids=[addon.pk])
        agreed = self.confirm(order, self.boss_client, 5400, 'points-addon-boss',
                              selected_addon_payment_ids=[addon.pk])
        self.assertEqual((agreed['refund_equivalent_units'], agreed['refund_amount'],
                          agreed['refund_coins'], agreed['refund_points_hundredths']),
                         (500, 350, 35, 7500))
        self.ok(self.provider_client.post(f'/api/orders/orders/{order.pk}/complete/',
            {'completion_image': flow.screenshot(), 'client_request_id': 'complete-points-addon'},
            format='multipart'))
        order.refresh_from_db()
        refund = order.refund_records.get()
        proof = OrderPointsRefund.objects.get(refund=refund)
        self.assertEqual((proof.equivalent_units, proof.coin_units, proof.points_hundredths),
                         (500, 350, 7500))
        addons = refund.benefit_effects['hourly_completion_addons']
        self.assertEqual([row['payment_id'] for row in addons], [addon.pk])
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance,
                         wallet_before + 350 + 1000)
        self.assertEqual(MemberProfile.objects.get(account=self.boss_account).points_balance,
                         points_before + 7500)
        addon.refresh_from_db()
        self.assertEqual(dict(addon.allocations.values_list('kind', 'refunded_amount')), {'PREPAID': 1000})
        addon_refund = OrderAddonRefund.objects.get(order=order, payment=addon)
        self.assertEqual((addon_refund.amount, addon_refund.addon_pending_deduction,
                          addon_refund.main_pending_deduction, addon_refund.wallet_deduction),
                         (1000, 800, 200, 0))
        from orders.addon_payment import verify_receipt
        verify_receipt(addon)
        self.assertEqual([tx.tx_type for tx in order.transactions.order_by('pk')],
                         ['PAY', 'REFUND'])
