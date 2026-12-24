from django.test import override_settings
from rest_framework.test import APITestCase, APITransactionTestCase

from orders.tests import test_release_flow as flow
from orders.tests import test_ordinary_refund_without_addon_funding as prior


PRODUCTION_ADDON_SETTINGS = dict(
    ORDINARY_SERVICE_FUNDING_ENABLED=True,
    SERVICE_POINTS_CHECKOUT_TESTING=False,
    SERVICE_ORDINARY_FUNDING_TESTING=False,
    SERVICE_POINTS_FUNDING_TESTING=False,
    ADDON_PAYMENT_INTERNAL_TESTING=False,
    ADDON_ORDER_FUNDING_INTERNAL_TESTING=False,
    ADDON_SETTLEMENT_INTERNAL_TESTING=False,
    ADDON_REFUND_EXECUTION_INTERNAL_TESTING=False,
)

PRODUCTION_ADDON_REFUND_SETTINGS = dict(
    **PRODUCTION_ADDON_SETTINGS,
    ADDON_HANDOVER_INTERNAL_TESTING=False,
    ADDON_COMPLETION_INTERNAL_TESTING=False,
    ORDINARY_REFUNDED_ADDON_FUNDING_INTERNAL_TESTING=False,
    ORDINARY_REFUNDED_NO_ADDON_FUNDING_INTERNAL_TESTING=False,
    ORDINARY_REFUNDED_ADDON_SETTLEMENT_INTERNAL_TESTING=False,
    ORDINARY_REFUNDED_ADDON_PERSON_POSTING_INTERNAL_TESTING=False,
    ORDINARY_REFUNDED_ADDON_FINALIZE_INTERNAL_TESTING=False,
    ORDINARY_REFUNDED_ADDON_RELEASE_INTERNAL_TESTING=False,
    ORDINARY_REFUNDED_ADDON_COMPLETION_INTERNAL_TESTING=False,
)


@override_settings(**prior.OrdinaryRefundWithoutAddonFundingTest._overridden_settings)
class OrdinaryAddonProductionRefundTest(prior.RefundFixture):
    exercise_refund_funding = prior.OrdinaryRefundWithoutAddonFundingTest.exercise_refund_funding

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_unaffected_addon_full_refund_after_main_refund(self):
        self.exercise_refund_funding(double=True, addon=True, preallocated=True,
                                     refund_preallocated=True, addon_after_main=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_unaffected_addon_partial_refund_after_main_refund(self, *, gift=False):
        self.exercise_refund_funding(double=True, addon=True, preallocated=True,
            refund_preallocated=True, addon_after_main=True, addon_after_partial=True, addon_after_partial_gift=gift)
        from datetime import date
        from django.utils import timezone
        from engagement.achievement_metrics import confirmed_service_metrics
        from console.payroll_refund_performance import monthly_performance_bases
        self.assertEqual(confirmed_service_metrics(self.accounts[self.boss.pk]), {'amount': 19400, 'count': 1})
        now = timezone.localdate()
        self.assertEqual(monthly_performance_bases(date(now.year, now.month, 1))['store_fen'], 19400)

    def test_unaffected_addon_partial_refund_after_main_in_xinan(self):
        with prior.xinan_refund(self):
            self.test_unaffected_addon_partial_refund_after_main_refund(gift=True)

    def test_unaffected_addon_full_refund_after_main_in_xinan(self):
        with prior.xinan_refund(self):
            self.test_unaffected_addon_full_refund_after_main_refund()

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_unaffected_addon_partial_main_refund_and_settlement(self):
        self.exercise_refund_funding(double=True, addon=True)
        from datetime import date
        from django.utils import timezone
        from console.payroll_refund_performance import monthly_performance_bases
        from engagement.achievement_metrics import confirmed_service_metrics
        account = self.accounts[self.boss.pk]
        self.assertEqual(confirmed_service_metrics(account), {'amount': 20000, 'count': 1})
        now = timezone.localdate()
        monthly = monthly_performance_bases(date(now.year, now.month, 1))
        self.assertEqual(monthly['store_fen'], 20000)
        self.assertEqual(sorted((event['origin'], event['kind'], event['amount_fen'])
                                for event in monthly['events']),
                         [('ADDON', 'PAYMENT', 1000), ('ORDER', 'PAYMENT', 20000), ('ORDER', 'REFUND', -1000)])

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_preallocated_funding_releases_after_refund(self):
        self.exercise_refund_funding(double=True, addon=True, refund_preallocated=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_unaffected_addon_refund_stays_in_xinan(self):
        with prior.xinan_refund(self):
            self.exercise_refund_funding(double=True, addon=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_addon_of_terminated_provider_waits_for_completion(self):
        self.exercise_refund_funding(double=True, addon=True, addon_on_affected=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_paid_addon_without_refund_settles_and_confirms_consumption(self):
        self.exercise_paid_addon_without_refund()

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def settle_single_provider_paid_addon(self, *, addon_refund=0):
        return self.exercise_paid_addon_without_refund(single=True, addon_refund=addon_refund)

    def test_single_provider_paid_addon_without_refund(self):
        self.settle_single_provider_paid_addon()

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_single_addon_partial_refund_preserves_main_income(self):
        self.exercise_paid_addon_without_refund(single=True, addon_refund=500)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_single_addon_refund_with_funding_rolls_back_on_release_failure(self):
        self.exercise_paid_addon_without_refund(single=True, addon_refund=500, prefunded=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_single_addon_full_refund(self):
        self.exercise_paid_addon_without_refund(single=True, addon_refund=1000)

    @override_settings(**PRODUCTION_ADDON_SETTINGS)
    def test_single_addon_full_refund_with_funding_in_xinan(self):
        with prior.xinan_refund(self):
            self.exercise_paid_addon_without_refund(single=True, addon_refund=1000, prefunded=True, gift_funded=True)

    @override_settings(**PRODUCTION_ADDON_SETTINGS, REFUND_DEPOSIT_DEFICIT_ENABLED=True,
         REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_single_addon_full_refund_deposit_shortfall_and_retry(self):
        self.exercise_paid_addon_without_refund(single=True, addon_refund=1000, deposit_case=True)

    @override_settings(**PRODUCTION_ADDON_SETTINGS)
    def test_single_addon_full_refund_mixed_sources(self):
        self.exercise_paid_addon_without_refund(single=True, addon_refund=1000, prefunded=True, gift_funded='mixed')

    @override_settings(**PRODUCTION_ADDON_SETTINGS)
    def test_double_addon_partial_refund(self):
        self.exercise_paid_addon_without_refund(addon_refund=500)

    @override_settings(**PRODUCTION_ADDON_SETTINGS, REFUND_DEPOSIT_DEFICIT_ENABLED=True,
         REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_double_addon_full_refund_with_deposit(self):
        self.exercise_paid_addon_without_refund(addon_refund=1000, deposit_case=True)

    @override_settings(**PRODUCTION_ADDON_SETTINGS)
    def test_double_addon_full_refund_with_funding_in_xinan(self):
        with prior.xinan_refund(self):
            self.exercise_paid_addon_without_refund(addon_refund=1000, prefunded=True, gift_funded=True)

    def exercise_paid_addon_without_refund(self, *, single=False, addon_refund=0, prefunded=False,
                                         concurrent_refund=False, deposit_case=False, gift_funded=False,
                                         precise_buyer_refund=False, another_paid_addon=False):
        from contextlib import nullcontext
        from datetime import timedelta
        from unittest.mock import patch
        from django.utils import timezone
        from club_accounts.services import get_or_create_account_for_legacy_user
        from common.mysql_test_support import mysql_settlement_time
        from engagement.confirmation import process_order
        from orders.models import GameCategory, Order, OrderAddonConsumption, ServiceAddonConfiguration, ServiceAddonPriceOption
        from orders.tests.factories import make_provider, make_service
        from stores.context import current_store, resolve_store, store_context
        from stores.db import transaction
        from wallet.models import ProviderReport
        from wallet.services import get_wallet
        second = None
        if not single:
            second = make_provider(deposit_paid=40000, wechat_avatar_legacy_exempt=True)
            second_account = get_or_create_account_for_legacy_user(second)
            self.accounts[second.pk] = second_account
            second.escort_profile.account = second_account
            second.escort_profile.deposit_business_cycle = second_account.business_cycle
            second.escort_profile.save(update_fields=['account', 'deposit_business_cycle'])
        else:
            second_account = self.accounts[self.provider.pk]
        players = (self.provider, second) if second else (self.provider,)
        self.service.billing_provider_count = len(players)
        self.service.fulfillment_provider_count = len(players)
        if deposit_case:
            self.service.commission_rate = 95
        game = GameCategory.objects.create(name='普通加购资金')
        self.service.game_category = game
        self.service.save(update_fields=['billing_provider_count', 'fulfillment_provider_count',
                                         'game_category', 'commission_rate'])
        for player in players:
            player.escort_profile.service_items.add(self.service)
        extra = make_service(name='普通加购', game_category=game, is_addon=True,
                             commission_rate=95 if deposit_case else None)
        config = ServiceAddonConfiguration.objects.create(service=self.service, addon=extra, enabled=True,
            condition_mode='NONE', conditions='', version=1)
        ServiceAddonPriceOption.objects.create(configuration=config, unit='HOUR', price=1000)
        if deposit_case:
            profile = (second or self.provider).escort_profile
            profile.deposit_mode, profile.deposit_paid = 'CASH', 0
            profile.save(update_fields=['deposit_mode', 'deposit_paid'])
            role = self.admin.admin_membership.roles.first()
            role.permissions = [*role.permissions, 'escort:deposit_topup', 'deposit_rule:edit']
            role.save(update_fields=['permissions'])
            self.login(self.admin)
            self.ok(self.client.put('/api/admin/config/deposit-targets', {
                'cash_target': 200, 'earnings_target': 700, 'expected_version': 0}, format='json'))
            self.ok(self.client.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                'amount': 200, 'reason': '隔离押金', 'reference': 'addon-deposit-first',
                'client_request_id': 'addon-deposit-first'}, format='multipart'))
        if prefunded:
            from orders.tests.factories import make_user
            inviter_user = make_user()
            inviter = get_or_create_account_for_legacy_user(inviter_user)
            boss_account = self.accounts[self.boss.pk]
            boss_account.inviter, boss_account.inviter_commission_rate = inviter, 20
            boss_account.save(update_fields=['inviter', 'inviter_commission_rate'])
        self.ok(self.recharge())
        self.login(self.boss)
        selection = ({'provider_ids': [self.accounts[self.provider.pk].pk, second_account.pk]}
                     if second else {'provider_id': second_account.pk})
        order_id = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            **selection, 'gift_balance_amount': 1000 if prefunded and not gift_funded else 0,
            'support_contact_id': self.card.pk, 'client_request_id': 'plain-addon-order'}, format='json'))['id']
        if prefunded:
            from orders.tests.factories import legacy_referral_order
            legacy_referral_order(order_id)
        for player in players:
            self.login(player)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                                     {'entry_image': flow.screenshot()}, format='multipart'))
        self.login(self.boss)
        path = f'/api/orders/orders/{order_id}/addons/intents/'
        intent = self.ok(self.client.post(path, {'addon_id': extra.pk, 'unit': 'HOUR', 'quantity': 1,
            'configuration_version': 1, 'provider_account_id': second_account.pk, 'request_id': 'plain-addon',
            'expected_amount': 1000, 'gift_balance_amount': 500 if gift_funded == 'mixed' else (
                0 if precise_buyer_refund or prefunded and not gift_funded else 1000),
            'compensation_balance_amount': 0}, format='json'))
        self.assertTrue(intent['payment_available'])
        payment_id = self.ok(self.client.post(path + str(intent['id']) + '/pay/', {}, format='json'))['payment_id']
        extra_amount = 0
        if another_paid_addon:
            extra_amount = 2000
            extra_intent = self.ok(self.client.post(path, {'addon_id': extra.pk, 'unit': 'HOUR', 'quantity': 2,
                'configuration_version': 1, 'provider_account_id': second_account.pk, 'request_id': 'another-paid-addon',
                'expected_amount': extra_amount, 'gift_balance_amount': 0,
                'compensation_balance_amount': 0}, format='json'))
            second_path = path + str(extra_intent['id']) + '/pay/'
            extra_payment = self.ok(self.client.post(second_path, {}, format='json'))['payment_id']
            self.assertNotEqual(payment_id, extra_payment)
            self.assertEqual(self.ok(self.client.post(second_path, {}, format='json'))['payment_id'], extra_payment)
        if prefunded:
            from uuid import uuid4
            from stores.test_platform_pass_repayment import PlatformPassRepaymentTests
            finance = PlatformPassRepaymentTests(methodName='test_scoped_registration_and_cross_store_duplicate')
            from stores.context import current_store, resolve_store
            tenant = current_store() or resolve_store()
            if tenant.slug == 'xinan':
                from unittest.mock import patch
                with patch('wallet.test_wallet_precision_audit.xinan_store', return_value=tenant):
                    finance.setUp()
            else:
                finance.setUp()
            receipt = finance.post(tenant.slug, {**finance.data, 'amount': 1000})
            self.assertEqual(receipt.status_code, 200, receipt.data)
            claim = receipt.data['data']['claim_id']
            self.assertEqual(finance.action(claim, 'verify', {'request_id': str(uuid4())}, slug=tenant.slug).status_code, 200)
            funded = finance.client.post(f'/api/admin/platform/pass-refund-repayments/{tenant.slug}/{claim}/points-allocation',
                {'request_id': str(uuid4()), 'order_id': order_id, 'amount': 300 if gift_funded == 'mixed' else 800}, format='json',
                HTTP_AUTHORIZATION='Bearer ' + finance.token)
            self.assertEqual(funded.status_code, 200, funded.data)
        total_addon_refund = addon_refund
        if addon_refund:
            from orders.models import OrderAddonRefund, OrderAddonFundingAllocation
            role = self.admin.admin_membership.roles.first()
            role.permissions = [*role.permissions, 'support:edit']
            role.save(update_fields=['permissions'])
            self.login(self.admin)
            case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {'order_id': order_id,
                'affected_provider_account_ids': [second_account.pk], 'reason': '加购未完成',
                'client_request_id': 'addon-only-case'}, format='json'))
            admin_url = f'/api/admin/orders/{order_id}/addons/payments/{payment_id}/refund-proposals/'
            before_balance = get_wallet(user=self.boss, account=self.accounts[self.boss.pk]).balance
            if deposit_case:
                denied = self.client.post(admin_url, {'request_id': 'addon-only-refund', 'amount_raw': addon_refund,
                    'case_id': case['id'], 'explanation': '加购未完成部分退款'}, format='json')
                self.assertNotEqual(denied.status_code, 200, denied.data)
                self.assertEqual(denied.data['msg'], '陪玩待结算收益、钱包及押金不足，请先补足后退款')
                self.assertFalse(OrderAddonRefund.objects.filter(payment_id=payment_id).exists())
                self.assertEqual(get_wallet(user=self.boss, account=self.accounts[self.boss.pk]).balance, before_balance)
                self.ok(self.client.put('/api/admin/config/deposit-targets', {
                    'cash_target': 450, 'earnings_target': 950, 'expected_version': 1}, format='json'))
                self.ok(self.client.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
                    'amount': 250, 'reason': '隔离押金补足', 'reference': 'addon-deposit-second',
                    'client_request_id': 'addon-deposit-second'}, format='multipart'))
                own_wallet = get_wallet(user=second or self.provider, account=second_account, create=False)
                self.assertIsNotNone(own_wallet, '用户创建时应已生成自动钱包')
                self.assertTrue(own_wallet.is_active)
                self.assertEqual(own_wallet.balance, 0)
                own_wallet.is_active = False
                own_wallet.save(update_fields=['is_active'])
                missing = self.client.post(admin_url, {'request_id': 'addon-only-refund', 'amount_raw': addon_refund,
                    'case_id': case['id'], 'explanation': '加购未完成部分退款'}, format='json')
                self.assertEqual(missing.status_code, 400, missing.data)
                self.assertEqual(missing.data['msg'], '退款前须有可核验的本人有效钱包')
                self.assertFalse(OrderAddonRefund.objects.filter(payment_id=payment_id).exists())
                self.assertEqual(get_wallet(user=self.boss, account=self.accounts[self.boss.pk]).balance, before_balance)
                own_wallet.refresh_from_db()
                self.assertFalse(own_wallet.is_active)
                own_wallet.is_active = True
                own_wallet.save(update_fields=['is_active'])
                own_wallet.refresh_from_db()
                self.assertTrue(own_wallet.is_active)
                self.assertEqual(own_wallet.balance, 0)
                provider_wallet = get_wallet(user=second or self.provider, account=second_account, create=True)
                self.assertEqual(provider_wallet.balance, 0)
            proposal = self.ok(self.client.post(admin_url, {'request_id': 'addon-only-refund', 'amount_raw': addon_refund,
                'case_id': case['id'], 'explanation': '加购未完成部分退款'}, format='json'))
            execute = admin_url + str(proposal['id']) + '/execute/'
            self.assertNotEqual(self.client.post(execute, {}, format='json').status_code, 200)
            decision = f'/api/orders/orders/{order_id}/addons/payments/{payment_id}/refund-proposals/{proposal["id"]}/'
            if second:
                self.login(self.provider)
                self.assertNotEqual(self.client.post(decision, {'accepted': True}, format='json').status_code, 200)
                self.login(self.boss)
                self.ok(self.client.post(decision, {'accepted': True}, format='json'))
                self.login(self.admin)
                self.assertNotEqual(self.client.post(execute, {}, format='json').status_code, 200)
            for user in (self.boss, second or self.provider):
                self.login(user)
                self.ok(self.client.post(decision, {'accepted': True}, format='json'))
            self.login(self.admin)
            if precise_buyer_refund:
                from console.payroll_refund_performance import verify_addon_refund_wallet_event
                from console.roi_period import period_revenue
                from orders.models import OrderAddonPayment
                from wallet.models import Transaction

                buyer = get_wallet(user=self.boss, account=self.accounts[self.boss.pk])
                wallet_fields = ('balance', 'frozen_amount', 'total_gift', 'total_recharge')
                for field in wallet_fields:
                    setattr(buyer, field, getattr(buyer, field) * 10)
                buyer.coin_units_per_coin = 100
                buyer.save(update_fields=['coin_units_per_coin', *wallet_fields])
                before_balance = buyer.balance
                payment = OrderAddonPayment.objects.get(pk=payment_id)
                allocation = payment.allocations.select_related('lot').get()
                old_remaining, old_gift = allocation.lot.remaining, allocation.lot.gift_remaining
                self.assertEqual((allocation.kind, allocation.amount, payment.buyer_transaction.coin_units_per_coin),
                                 ('PREPAID', 1000, 10))
                result = self.ok(self.client.post(execute, {}, format='json'))
                refund = OrderAddonRefund.objects.get(payment=payment)
                self.assertEqual((refund.amount, refund.addon_pending_deduction, refund.main_pending_deduction,
                                  refund.wallet_deduction, refund.deposit_deduction), (1000, 800, 200, 0, 0))
                credit = refund.buyer_transaction
                self.assertEqual((credit.amount, credit.coin_units_per_coin, credit.balance_before, credit.balance_after),
                                 (10000, 100, before_balance, before_balance + 10000))
                allocation.refresh_from_db()
                self.assertEqual((allocation.refunded_amount, allocation.lot.coin_units_per_coin, allocation.lot.remaining,
                                  allocation.lot.gift_remaining), (1000, 100, old_remaining * 10 + 10000, old_gift * 10))
                self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'],
                                 result['execution_receipt'])
                self.assertEqual(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))
                                 ['execution_receipt'], result['execution_receipt'])
                self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/',
                    {'resolution': '加购退款完成'}, format='json'))
                self.assertEqual(self.ok(self.client.post(execute, {}, format='json'))['execution_receipt'],
                                 result['execution_receipt'])
                refund_time = credit.created_at
                revenue = period_revenue(refund_time, refund_time + timedelta(seconds=1))
                self.assertEqual(revenue['refunded_units'], 1000)
                self.assertEqual(verify_addon_refund_wallet_event(refund).pk, credit.pk)
                Transaction.objects.filter(pk=payment.buyer_transaction_id).update(coin_units_per_coin=100)
                revenue = period_revenue(refund_time, refund_time + timedelta(seconds=1))
                self.assertIsNone(revenue['refunded_units'])
                self.assertIn(order_id, revenue['invalid_order_ids'])
                self.assertNotEqual(self.client.post(execute, {}, format='json').status_code, 200)
                Transaction.objects.filter(pk=payment.buyer_transaction_id).update(coin_units_per_coin=10)
                Transaction.objects.filter(pk=credit.pk).update(coin_units_per_coin=10)
                self.assertIsNone(self.ok(self.client.get(execute.removesuffix('execute/') + 'execution-receipt/'))
                                  ['execution_receipt'])
                self.assertNotEqual(self.client.post(execute, {}, format='json').status_code, 200)
                buyer.refresh_from_db()
                self.assertEqual(buyer.balance, before_balance + 10000)
                return
            if deposit_case:
                from wallet.models import RefundDepositDeficit
                with patch('wallet.refund_deposit.RefundDepositDeficit.objects.create', side_effect=RuntimeError('deposit write failed')):
                    with self.assertRaisesMessage(RuntimeError, 'deposit write failed'):
                        self.client.post(execute, {}, format='json')
                profile.refresh_from_db()
                self.assertEqual(profile.deposit_paid, 450)
                self.assertFalse(OrderAddonRefund.objects.filter(payment_id=payment_id).exists())
                self.assertEqual(get_wallet(user=self.boss, account=self.accounts[self.boss.pk]).balance, before_balance)
                self.ok(self.client.post(execute, {}, format='json'))
                self.ok(self.client.post(execute, {}, format='json'))
                refund = OrderAddonRefund.objects.get(payment_id=payment_id)
                self.assertEqual((refund.addon_pending_deduction, refund.main_pending_deduction,
                                  refund.wallet_deduction, refund.deposit_deduction), (50, 500, 0, 450))
                self.assertEqual(RefundDepositDeficit.objects.get(addon_refund=refund).remaining, 450)
                profile.refresh_from_db()
                self.assertEqual(profile.deposit_paid, 0)
                self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/',
                                         {'resolution': '加购退款完成'}, format='json'))
                if second:
                    reports = []
                    for player in players:
                        self.login(player)
                        self.ok(self.client.post(f'/api/orders/orders/{order_id}/complete/',
                            {'completion_image': flow.screenshot()}, format='multipart'))
                    for player in players:
                        self.login(player)
                        item = ProviderReport.objects.get(order_id=order_id, provider_account=self.accounts[player.pk])
                        self.ok(self.client.post(f'/api/wallet/reports/{item.pk}/images/',
                            {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
                        self.ok(self.client.post(f'/api/wallet/reports/{item.pk}/submit/', {}, format='json'))
                        self.login(self.admin)
                        self.ok(self.client.post(f'/api/admin/reports/{item.pk}/approve/', {}, format='json'))
                        item.refresh_from_db()
                        reports.append(item)
                    with store_context(current_store() or resolve_store()), patch('django.utils.timezone.now',
                            return_value=max(item.submitted_at for item in reports) + timedelta(hours=73)):
                        process_order(order_id)
                    self.assertIsNotNone(Order.objects.get(pk=order_id).settled_at)
                    self.assertEqual(get_wallet(user=self.provider, account=self.accounts[self.provider.pk]).balance, 500)
                    self.assertEqual(get_wallet(user=second, account=second_account).balance, 0)
                    self.assertEqual(RefundDepositDeficit.objects.get(addon_refund=refund).remaining, 450)
                    return
                self.login(self.provider)
                self.ok(self.client.post(f'/api/orders/orders/{order_id}/complete/',
                    {'completion_image': flow.screenshot()}, format='multipart'))
                original_report = ProviderReport.objects.get(order_id=order_id, provider_account=second_account)
                self.ok(self.client.post(f'/api/wallet/reports/{original_report.pk}/images/',
                    {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
                self.ok(self.client.post(f'/api/wallet/reports/{original_report.pk}/submit/', {}, format='json'))
                self.login(self.admin)
                self.ok(self.client.post(f'/api/admin/reports/{original_report.pk}/approve/', {}, format='json'))
                original_report.refresh_from_db()
                with store_context(current_store() or resolve_store()), patch('django.utils.timezone.now',
                        return_value=original_report.submitted_at + timedelta(hours=73)):
                    process_order(order_id)
                self.assertIsNotNone(Order.objects.get(pk=order_id).settled_at)
                self.assertEqual(get_wallet(user=self.provider, account=second_account).balance, 0)
                self.service.commission_rate = 20
                self.service.save(update_fields=['commission_rate'])
                self.login(self.boss)
                def recovery_order(key):
                    return self.client.post('/api/orders/create/', {'service_id': self.service.pk,
                        'provider_id': second_account.pk, 'support_contact_id': self.card.pk,
                        'client_request_id': key}, format='json')
                recovery_id = self.ok(recovery_order('addon-deposit-recovery'))['id']
                self.assertNotEqual(recovery_order('addon-deposit-blocked').data.get('code'), 0)
                report = flow.ReleaseFlowTest.finish(self, Order.objects.get(pk=recovery_id))
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                    {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
                self.login(self.admin)
                self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
                report.refresh_from_db()
                with store_context(current_store() or resolve_store()), patch('django.utils.timezone.now',
                        return_value=report.submitted_at + timedelta(hours=73)):
                    process_order(recovery_id)
                    process_order(recovery_id)
                gap = RefundDepositDeficit.objects.get(addon_refund=refund)
                gap.refresh_from_db(); profile.refresh_from_db()
                self.assertEqual((gap.remaining, profile.deposit_paid), (0, 450))
                return
            if prefunded:
                from unittest.mock import patch
                with patch('orders.addon_funding_release.OrderAddonFundingRelease.objects.bulk_create',
                           side_effect=RuntimeError('addon funding failure')):
                    with self.assertRaisesMessage(RuntimeError, 'addon funding failure'):
                        self.client.post(execute, {}, format='json')
                self.assertFalse(OrderAddonRefund.objects.filter(payment_id=payment_id).exists())
            if concurrent_refund:
                from concurrent.futures import ThreadPoolExecutor
                from threading import Barrier
                from django.db import close_old_connections
                from rest_framework.test import APIClient
                from club_accounts.tokens import issue_account_tokens
                from stores.context import current_store, resolve_store, store_context
                tenant = current_store() or resolve_store()
                with store_context(tenant):
                    token = issue_account_tokens(self.accounts[self.admin.pk])[0]
                barrier = Barrier(2)
                def post_refund(_):
                    close_old_connections()
                    try:
                        with store_context(tenant):
                            client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
                            barrier.wait(timeout=20)
                            response = client.post(execute, {}, format='json')
                            return response.status_code, response.data
                    finally:
                        close_old_connections()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(post_refund, range(2)))
                self.assertEqual([result[0] for result in results], [200, 200], results)
            self.ok(self.client.post(execute, {}, format='json'))
            self.ok(self.client.post(execute, {}, format='json'))
            self.assertEqual(OrderAddonRefund.objects.filter(payment_id=payment_id).count(), 1)
            refund = OrderAddonRefund.objects.get(payment_id=payment_id)
            total_addon_refund = addon_refund
            if second and addon_refund < 1000:
                total_addon_refund += 100
                buyer_before_second = get_wallet(user=self.boss, account=self.accounts[self.boss.pk]).balance
                extra_proposal = self.ok(self.client.post(admin_url, {'request_id': 'second-addon-refund', 'amount_raw': 100,
                    'case_id': case['id'], 'explanation': '追加退款已开放'}, format='json'))
                extra_id = extra_proposal['id']
                extra_execute = admin_url + str(extra_id) + '/execute/'
                self.assertNotEqual(self.client.post(extra_execute, {}, format='json').status_code, 200)
                self.assertEqual(OrderAddonRefund.objects.filter(payment_id=payment_id).count(), 1)
                self.assertEqual(get_wallet(user=self.boss, account=self.accounts[self.boss.pk]).balance, buyer_before_second)
                for user in (self.boss, second):
                    self.login(user)
                    self.ok(self.client.post(f'/api/orders/orders/{order_id}/addons/payments/{payment_id}/refund-proposals/{extra_id}/',
                                             {'accepted': True}, format='json'))
                self.login(self.admin)
                extra_result = self.ok(self.client.post(extra_execute, {}, format='json'))
                self.assertEqual(self.ok(self.client.post(extra_execute, {}, format='json')), extra_result)
                refunds = list(OrderAddonRefund.objects.filter(payment_id=payment_id))
                self.assertEqual(len(refunds), 2)
                self.assertEqual(sum(row.amount for row in refunds), total_addon_refund)
                self.assertEqual(get_wallet(user=self.boss, account=self.accounts[self.boss.pk]).balance,
                                 buyer_before_second + 100)
            addon_deduction = min(addon_refund, 800 + extra_amount * 8 // 10)
            self.assertEqual((refund.amount, refund.addon_pending_deduction, refund.main_pending_deduction),
                             (addon_refund, addon_deduction, addon_refund - addon_deduction))
            expected_sources = ({'PREPAID': 500, 'GIFT': 500 + (total_addon_refund - addon_refund)} if gift_funded == 'mixed' else
                                {'PREPAID' if prefunded and not gift_funded else 'GIFT': total_addon_refund})
            self.assertEqual(dict(OrderAddonFundingAllocation.objects.filter(payment_id=payment_id)
                                  .values_list('kind', 'refunded_amount')), expected_sources)
            if gift_funded:
                from orders.models import OrderAddonFundingReleaseRun
                release = OrderAddonFundingReleaseRun.objects.get(refund=refund)
                allocated = 300 if gift_funded == 'mixed' else 800
                self.assertEqual((release.allocated_before, release.required_amount, release.released_amount), (allocated, 0, allocated))
            self.ok(self.client.post(f'/api/admin/aftersales/{case["id"]}/resolve/',
                                     {'resolution': '加购退款完成'}, format='json'))
            # A separate main-order case may follow the add-on refund.
            from stores.db import transaction
            with transaction.atomic():
                reopened = self.client.post('/api/admin/aftersales/open-negotiation/', {'order_id': order_id,
                    'affected_provider_account_ids': [second_account.pk], 'reason': '主单后续退款',
                    'client_request_id': 'after-addon-main-case'}, format='json')
                main_case = self.ok(reopened)
                preview = self.ok(self.client.get(f'/api/admin/aftersales/{main_case["id"]}/negotiation-preview/',
                                                  {'refund_units': 1000}))
                buyer_before_main = get_wallet(user=self.boss, account=self.accounts[self.boss.pk]).balance
                self.assertFalse(Order.objects.get(pk=order_id).refund_records.exists())
                main_proposal = self.ok(self.client.post(f'/api/admin/aftersales/{main_case["id"]}/negotiation-proposal/', {
                    'request_id': 'after-addon-main-plan', 'expected_version': 0, 'refund_units': 1000,
                    'provider_terms': [{'account_id': row['account_id'], 'retained_units': row['retained_units']}
                                       for row in preview['provider_terms']],
                    'explanation': '主单追加退款'}, format='json'))
                main_id = main_proposal['id']
                for user in (self.boss, second or self.provider):
                    self.login(user)
                    self.ok(self.client.post(f'/api/orders/orders/{order_id}/negotiation-proposal/',
                        {'proposal_id': main_id, 'accepted': True}, format='json'))
                self.login(self.admin)
                execution_url = f'/api/admin/aftersales/{main_case["id"]}/negotiation-execution/'
                payload = {'proposal_id': main_id, 'client_request_id': 'after-addon-main-execute'}
                main_result = self.ok(self.client.post(execution_url, payload, format='json'))
                self.assertEqual(self.ok(self.client.post(execution_url, payload, format='json')), main_result)
                order = Order.objects.get(pk=order_id)
                self.assertEqual(order.refund_records.count(), 1)
                self.assertEqual(order.refund_records.get().amount, 1000)
                self.assertEqual(get_wallet(user=self.boss, account=self.accounts[self.boss.pk]).balance,
                                 buyer_before_main + 1000)
                transaction.set_rollback(True)
        for player in players:
            self.login(player)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/complete/',
                                     {'completion_image': flow.screenshot()}, format='multipart'))
        reports = []
        for player in players:
            report = ProviderReport.objects.get(order_id=order_id, provider_account=self.accounts[player.pk])
            self.login(player)
            self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                     {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
            self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
            self.login(self.admin)
            self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
            report.refresh_from_db()
            reports.append(report)
        mature = max(report.submitted_at for report in reports) + timedelta(hours=73)
        with store_context(current_store() or resolve_store()):
            clock = mysql_settlement_time(mature) if transaction.get_connection().vendor == 'mysql' else nullcontext()
            with clock, patch('django.utils.timezone.now', return_value=mature):
                process_order(order_id)
                process_order(order_id)
        order = Order.objects.get(pk=order_id)
        self.assertIsNotNone(order.settled_at)
        self.assertEqual(get_wallet(user=self.provider, account=self.accounts[self.provider.pk]).balance,
                         8000 if second else 8800 - total_addon_refund + extra_amount * 8 // 10)
        if second:
            self.assertEqual(get_wallet(user=second, account=second_account).balance, 8800 - total_addon_refund)
        consumption = OrderAddonConsumption.objects.get(payment_id=payment_id)
        self.assertEqual((consumption.paid_units, consumption.refunded_units), (1000, total_addon_refund))
        if prefunded:
            self.assertEqual(get_wallet(user=inviter_user, account=inviter).balance, 4000 if second else 2000)
        if addon_refund:
            from datetime import date
            from console.payroll_refund_performance import monthly_performance_bases
            from engagement.achievement_metrics import confirmed_service_metrics
            net_spend = (21000 if second else 11000) - total_addon_refund + extra_amount
            self.assertEqual(confirmed_service_metrics(self.accounts[self.boss.pk]), {'amount': net_spend, 'count': 1})
            now = timezone.localdate()
            monthly = monthly_performance_bases(date(now.year, now.month, 1))
            self.assertEqual(monthly['store_fen'], net_spend)
        return order, consumption.payment

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_single_provider_partial_refund_requires_confirmed_addon_completion(self):
        self.exercise_refund_funding(addon=True, addon_on_affected=True, completion=True)
        from datetime import date
        from django.utils import timezone
        from console.payroll_refund_performance import monthly_performance_bases
        from engagement.achievement_metrics import confirmed_service_metrics
        self.assertEqual(confirmed_service_metrics(self.accounts[self.boss.pk]), {'amount': 10000, 'count': 1})
        now = timezone.localdate()
        monthly = monthly_performance_bases(date(now.year, now.month, 1))
        self.assertEqual(monthly['store_fen'], 10000)
        self.assertEqual(sorted((event['origin'], event['kind'], event['amount_fen']) for event in monthly['events']),
                         [('ADDON', 'PAYMENT', 1000), ('ORDER', 'PAYMENT', 10000), ('ORDER', 'REFUND', -1000)])

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_single_refund_and_completion_in_xinan(self):
        with prior.xinan_refund(self):
            self.exercise_refund_funding(addon=True, addon_on_affected=True, completion=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_single_refund_releases_preallocated_funding(self):
        self.exercise_refund_funding(addon=True, addon_on_affected=True, completion=True, refund_preallocated=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_single_addon_partial_refund_with_funding_in_xinan(self):
        with prior.xinan_refund(self):
            self.exercise_paid_addon_without_refund(single=True, addon_refund=500, prefunded=True)


@override_settings(**prior.OrdinaryRefundWithoutAddonFundingTest._overridden_settings)
class FundedLegacyAddonFeeTest(APITestCase):
    databases = {'default', 'store_b'}
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    exercise_paid_addon_without_refund = OrdinaryAddonProductionRefundTest.exercise_paid_addon_without_refund
    settle_single_provider_paid_addon = OrdinaryAddonProductionRefundTest.settle_single_provider_paid_addon

    def setUp(self):
        from tempfile import TemporaryDirectory

        from stores.context import store_context
        from stores.models import StoreDomain
        from stores.tests_hosts import xinan_store

        self.store = xinan_store()
        self.enterContext(override_settings(STORE_DOMAIN_INDEX_DIR=self.enterContext(TemporaryDirectory())))
        StoreDomain.objects.update_or_create(hostname='xa.esports.club', defaults={'store': self.store, 'active': True})
        self.enterContext(store_context(self.store))
        flow.ReleaseFlowTest.setUp(self)
        self.client.defaults['HTTP_HOST'] = 'xa.esports.club'

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True)
    def test_funded_legacy_addon_accrues_on_its_own_paid_price(self):
        from stores.db import transaction

        order, addon, detail = self.assert_settled_fee(0, 100, 'ACCRUED')
        settled = addon.settlements.get()
        self.assertEqual(settled.order_settlement_id, order.points_settlement.pk)
        self.assertEqual((detail['fee_coins'], detail['fee_coin_hundredths']), (11, 1100))
        with transaction.atomic():
            type(settled.income_transaction).objects.filter(pk=settled.income_transaction_id).update(coin_units_per_coin=100)
            detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True)
    def test_funded_legacy_addon_fee_uses_actual_partial_refund(self):
        _, addon, detail = self.assert_settled_fee(500, 50, 'ACCRUED')
        self.assertEqual(addon.refund_records.get().buyer_transaction.amount, 500)
        self.assertEqual((detail['fee_coins'], detail['fee_coin_hundredths']), (10, 1050))

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, PLATFORM_IDENTITY_ENABLED=True)
    def test_funded_legacy_addon_fully_refunded_without_income_has_no_fee(self):
        from orders.tests.factories import make_order
        from stores.db import transaction

        order, addon, detail = self.assert_settled_fee(1000, 0, 'NOT_DUE')
        self.assertFalse(addon.settlements.exists())
        self.assertEqual((detail['fee_coins'], detail['fee_coin_hundredths']), (10, 1000))
        with transaction.atomic():
            other = make_order(self.boss, self.service, self.provider)
            type(addon.intent).objects.filter(pk=addon.intent_id).update(order=other)
            detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    def test_two_paid_addons_accrue_separately_when_both_finish(self):
        self.exercise_two_paid_addon_fees(returned=0)

    def test_two_paid_addons_have_separate_fees_when_one_is_fully_refunded(self):
        self.exercise_two_paid_addon_fees(returned=1000)

    def test_addon_payments_keep_original_grant_after_continuous_renewal(self):
        self.exercise_two_paid_addon_fees(returned=0, renewal=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True,
         RECEIPT_USAGE_LEDGER_ENABLED=True)
    def exercise_two_paid_addon_fees(self, *, returned, renewal=False):
        from datetime import timedelta
        from django.utils import timezone
        from orders.models import OrderAddonPayment
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from stores.db import transaction
        from wallet.models import Transaction

        grants = PlatformServiceFeeTests.authorize_store(self, renewal_offset=timedelta() if renewal else None)
        order, first = self.exercise_paid_addon_without_refund(single=True, addon_refund=returned,
                                                               another_paid_addon=True)
        other = OrderAddonPayment.objects.filter(intent__order=order).exclude(pk=first.pk).get()
        receipt = other.settlements.get()
        if returned:
            self.assertEqual((first.refund_records.get().buyer_transaction.amount, receipt.amount), (1000, 1400))
            self.assertFalse(first.settlements.exists())
            first_fee, first_receipt, first_status = 0, None, 'NOT_DUE'
        else:
            settled_first = first.settlements.get()
            self.assertEqual((settled_first.amount, receipt.amount), (800, 1600))
            self.assertFalse(first.refund_records.exists())
            first_fee, first_receipt, first_status = 100, settled_first.pk, 'ACCRUED'
        fees = {row.payment_id: row for row in order.platform_service_fees.all()}
        self.assertEqual({key: (fee.fee_coin_hundredths, fee.addon_settlement_id, fee.status)
                          for key, fee in fees.items()}, {
            order.transactions.get(tx_type='PAY').pk: (1000, None, 'ACCRUED'),
            first.buyer_transaction_id: (first_fee, first_receipt, first_status),
            other.buyer_transaction_id: (200, receipt.pk, 'ACCRUED'),
        })
        if renewal:
            initial, renewed = grants
            for fee in fees.values():
                self.assertLess(fee.payment.created_at, initial.ends_at)
                self.assertGreaterEqual(fee.settled_at, renewed.starts_at)
                self.assertEqual(fee.license_reference, str(initial.pk))
                self.assertEqual(fee.license_terms['settlement_license']['id'], str(renewed.pk))
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        path = f'/api/admin/orders/{order.pk}/platform-service-fee/'
        detail = self.ok(self.client.get(path))
        total = 1200 + first_fee
        self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('ACCRUED', total))
        month = timezone.localtime(order.settled_at).strftime('%Y-%m')
        period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', {'month': month}))
        self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', total))
        with transaction.atomic():
            Transaction.objects.filter(pk=receipt.income_transaction_id).update(coin_units_per_coin=100)
            self.assertIsNone(self.ok(self.client.get(path))['fee_coin_hundredths'])
            self.assertIsNone(self.ok(self.client.get('/api/admin/orders/platform-service-fees/',
                                                      {'month': month}))['net_coin_hundredths'])
            transaction.set_rollback(True)
        if returned:
            with transaction.atomic():
                Transaction.objects.create(order=order, wallet=receipt.income_transaction.wallet,
                    tx_type=Transaction.TxType.INCOME, amount=1, balance_before=0, balance_after=1,
                    remark=f'订单收入：{order.order_no} 加购 {first.pk}')
                self.assertIsNone(self.ok(self.client.get(path))['fee_coin_hundredths'])
                transaction.set_rollback(True)
            with transaction.atomic():
                debit = other.buyer_transaction
                Transaction.objects.create(wallet=debit.wallet, tx_type=Transaction.TxType.PAY,
                    amount=debit.amount, balance_before=debit.balance_after,
                    balance_after=debit.balance_after + debit.amount, remark=debit.remark)
                self.assertIsNone(self.ok(self.client.get(path))['fee_coin_hundredths'])
                self.assertIsNone(self.ok(self.client.get('/api/admin/orders/platform-service-fees/',
                                                          {'month': month}))['net_coin_hundredths'])
                transaction.set_rollback(True)

    def assert_settled_fee(self, returned, addon_fee, addon_status):
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests

        license_ = PlatformServiceFeeTests.authorize_store(self)
        order, addon = self.settle_single_provider_paid_addon(addon_refund=returned)
        self.assertEqual(addon.buyer_transaction.coin_units_per_coin, 10)
        self.assertEqual(list(order.platform_service_fees.order_by('payment_id').values_list(
            'payment_id', 'original_coin_hundredths', 'net_original_coin_hundredths',
            'fee_coin_hundredths', 'license_reference', 'status')), [
                (order.transactions.get(tx_type='PAY').pk, 100000, 100000, 1000, str(license_.pk), 'ACCRUED'),
                (addon.buyer_transaction_id, 10000, 10000 - returned * 10, addon_fee,
                 str(license_.pk) if addon_fee else '', addon_status),
        ])
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/platform-service-fee/'))
        self.assertEqual(detail['status'], 'ACCRUED', detail)
        return order, addon, detail


@override_settings(**prior.OrdinaryRefundWithoutAddonFundingTest._overridden_settings)
class PreciseAddonRefundTest(APITestCase):
    setUp = flow.ReleaseFlowTest.setUp
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    exercise_paid_addon_without_refund = OrdinaryAddonProductionRefundTest.exercise_paid_addon_without_refund

    @override_settings(**PRODUCTION_ADDON_SETTINGS)
    def test_legacy_principal_addon_refunds_to_upgraded_buyer_wallet(self):
        self.exercise_paid_addon_without_refund(single=True, addon_refund=1000, precise_buyer_refund=True)


@override_settings(**prior.OrdinaryRefundWithoutAddonFundingTest._overridden_settings)
class OrdinaryAddonProductionRefundMySQLRaceTest(APITransactionTestCase):
    databases = {'default', 'store_b'}
    setUp = flow.ReleaseFlowTest.setUp
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok
    recharge = flow.ReleaseFlowTest.recharge
    exercise_refund_funding = prior.OrdinaryRefundWithoutAddonFundingTest.exercise_refund_funding
    exercise_paid_addon_without_refund = OrdinaryAddonProductionRefundTest.exercise_paid_addon_without_refund

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_concurrent_addon_refund_after_main_refund(self):
        from django.db import connection
        if connection.vendor != 'mysql':
            self.skipTest('Requires isolated MySQL')
        self.exercise_refund_funding(double=True, addon=True, preallocated=True,
            refund_preallocated=True, addon_after_main=True, concurrent_addon_refund=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_concurrent_addon_partial_refund_after_main_refund(self):
        from django.db import connection
        if connection.vendor != 'mysql':
            self.skipTest('Requires isolated MySQL')
        self.exercise_refund_funding(double=True, addon=True, preallocated=True, refund_preallocated=True,
            addon_after_main=True, addon_after_partial=True, addon_after_partial_gift=True, concurrent_addon_refund=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_concurrent_single_addon_partial_refund(self):
        from django.db import connection
        from unittest.mock import patch
        if connection.vendor != 'mysql':
            self.skipTest('Requires isolated MySQL')
        with patch('engagement.confirmation.notify_order_update'):
            self.exercise_paid_addon_without_refund(single=True, addon_refund=500, prefunded=True, concurrent_refund=True)

    @override_settings(**PRODUCTION_ADDON_SETTINGS)
    def test_concurrent_single_addon_full_refund(self):
        from django.db import connection
        from unittest.mock import patch
        if connection.vendor != 'mysql':
            self.skipTest('Requires isolated MySQL')
        with patch('engagement.confirmation.notify_order_update'):
            self.exercise_paid_addon_without_refund(single=True, addon_refund=1000, prefunded=True, concurrent_refund=True)

    @override_settings(**PRODUCTION_ADDON_SETTINGS)
    def test_concurrent_double_addon_full_refund(self):
        from django.db import connection
        from unittest.mock import patch
        if connection.vendor != 'mysql':
            self.skipTest('Requires isolated MySQL')
        with patch('engagement.confirmation.notify_order_update'):
            self.exercise_paid_addon_without_refund(addon_refund=1000, prefunded=True, concurrent_refund=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_concurrent_refund_releases_prefunding_once(self):
        from django.db import connection
        from unittest.mock import patch
        if connection.vendor != 'mysql':
            self.skipTest('Requires isolated MySQL')
        with patch('engagement.confirmation.notify_order_update'):
            self.exercise_refund_funding(double=True, addon=True, refund_preallocated=True, concurrent_refund=True)

    @override_settings(**PRODUCTION_ADDON_REFUND_SETTINGS)
    def test_concurrent_single_addon_completion_confirmation(self):
        from django.db import connection
        from unittest.mock import patch
        if connection.vendor != 'mysql':
            self.skipTest('Requires isolated MySQL')
        with patch('engagement.confirmation.notify_order_update'):
            self.exercise_refund_funding(addon=True, addon_on_affected=True, completion=True, concurrent_completion=True)
