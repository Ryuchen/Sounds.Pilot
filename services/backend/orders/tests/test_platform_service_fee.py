from contextlib import nullcontext
from datetime import datetime, time, timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import InterfaceError
from django.test import override_settings, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient, APITransactionTestCase
from rest_framework_simplejwt.tokens import AccessToken

from engagement.confirmation import process_order
from orders.models import Order, OrderRefund
from orders.tests import test_provider_aftersale_status as fixture
from orders.tests.factories import make_boss_type
from stores.context import resolve_store, store_context
from stores.license_codes import _activate_after_verified_store_auth, issue
from stores.models import PlatformAccount, PlatformRoleGrant, Store
from stores.platform_auth import issue_tokens
from stores.tests_foundation import admin
from wallet.models import Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, PLATFORM_IDENTITY_ENABLED=True,
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
class PlatformServiceFeeTests(APITransactionTestCase):
    login = fixture.ProviderAfterSaleStatusTest.login
    ok = fixture.ProviderAfterSaleStatusTest.ok
    prepare = fixture.ProviderAfterSaleStatusTest.prepare

    def setUp(self):
        self.store = resolve_store()
        with store_context(self.store):
            fixture.ProviderAfterSaleStatusTest.setUp(self)

    def settle(self, order_id, *, host_lag=None, mature_at=None):
        from common.mysql_test_support import mysql_settlement_time
        from stores.db import transaction

        mature_at = mature_at or timezone.now() + timedelta(hours=73)
        with store_context(self.store):
            mysql = transaction.get_connection().vendor == 'mysql'
            clock = (mysql_settlement_time(mature_at) if mysql
                     else patch('django.utils.timezone.now', return_value=mature_at))
            host = (patch('django.utils.timezone.now', return_value=mature_at - host_lag)
                    if mysql and host_lag else nullcontext())
            with clock, host:
                self.assertTrue(process_order(order_id))

    def authorize_store(self, *, renewal_offset=None, renewal_duration=None, initial_duration=None):
        store = self.store
        actor = PlatformAccount.objects.create(username=f'service-fee-owner-{store.slug}',
                                               phone='13800001115', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=actor, role=PlatformRoleGrant.Role.SUPER_ADMIN, scope_slug='*')
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        with store_context(store):
            owner = admin('service-fee-store-owner', super_admin=True)
        now = timezone.now()
        initial_end = now + (initial_duration or timedelta(days=30 if renewal_offset is None else 2))
        license_, code = issue(AccessToken(token), store_slug=store.slug, tier='PRO', kind='INITIAL',
            starts_at=now - timedelta(days=1), ends_at=initial_end, backdate_reason='隔离测试')
        _activate_after_verified_store_auth(store=store, actor_id=owner.pk, code=code)
        if renewal_offset is not None:
            starts_at = initial_end + renewal_offset
            renewal, code = issue(AccessToken(token), store_slug=store.slug, tier='PRO', kind='RENEW',
                starts_at=starts_at, ends_at=starts_at + renewal_duration if renewal_duration else None)
            _activate_after_verified_store_auth(store=store, actor_id=owner.pk, code=code)
        from stores.license_status import status_for_store
        observed = renewal.starts_at + timedelta(seconds=1) if renewal_duration else now + timedelta(days=4)
        status = status_for_store(store, now=observed)
        self.assertEqual(status['status'], 'ACTIVE', (status['status'], status['current'], status['scheduled']))
        return license_ if renewal_offset is None else (license_, renewal)

    def test_real_settlement_records_fee_precision_without_reducing_wallet_credits(self):
        license_ = self.authorize_store()
        self.service.price = 10100  # 1010 whole coins, fee is 10.10.
        self.service.save(update_fields=['price'])
        buyer = self.accounts[self.boss.pk]
        buyer.boss_type = make_boss_type(discount_rate=90)
        buyer.save(update_fields=['boss_type'])
        order_id, _ = self.prepare()
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.original_amount, order.amount), (10100, 9090))
        self.assertIsNone(order.settled_at)
        self.settle(order_id)
        order.refresh_from_db()
        self.assertIsNotNone(order.settled_at)

        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        path = f'/api/admin/orders/{order_id}/platform-service-fee/'
        displayed = self.ok(self.client.get(path))
        self.assertEqual((displayed['status'], displayed['original_coins'], displayed['fee_coins']),
                         ('ACCRUED', 1010, 10), displayed)

        from orders.models import PlatformServiceFeeAccrual
        fee = PlatformServiceFeeAccrual.objects.get(order=order)
        self.assertEqual((fee.original_coin_hundredths, fee.fee_coin_hundredths), (101000, 1010))
        self.assertEqual(fee.license_reference, str(license_.pk))
        self.assertEqual(fee.payment_id, order.transactions.get(tx_type='PAY').pk)
        self.assertEqual(Wallet.objects.get(account=buyer).balance, 40910)
        self.assertEqual(Wallet.objects.get(account=self.accounts[self.provider.pk]).balance, order.provider_income)
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, order.shop_income)

        self.login(self.provider)
        self.assertEqual(self.client.get(path).status_code, 403)
        with store_context(self.store), patch('django.utils.timezone.now', return_value=timezone.now() + timedelta(hours=73)):
            self.assertFalse(process_order(order_id))
        self.assertEqual(order.platform_service_fees.count(), 1)

    def test_missing_authority_keeps_exact_basis_and_unknown_fee(self):
        self.service.price = 10100
        self.service.save(update_fields=['price'])
        order_id, _ = self.prepare()
        self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        self.assertIsNotNone(order.settled_at)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.status, fee.review_reason), ('REVIEW', 'LICENSE_UNCONFIRMED'))
        self.assertEqual(fee.original_coin_hundredths, 101000)
        self.assertIsNone(fee.fee_coin_hundredths)

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_precise_activity_and_coupon_keep_the_provider_original_share(self):
        self.exercise_precise_activity_and_coupon()

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       PLATFORM_PASS_REPAYMENT_ENABLED=True)
    def test_selected_principal_discount_keeps_the_provider_original_share_and_fee(self):
        self.exercise_precise_activity_and_coupon(selected=True)

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_precise_discount_is_refunded_at_actual_paid_price_and_restores_the_coupon(self):
        self.exercise_precise_activity_and_coupon(cancel=True)

    @override_settings(DISCOUNT_OPTIONS_PREVIEW_ENABLED=True, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       PLATFORM_PASS_REPAYMENT_ENABLED=True)
    def test_selected_principal_discount_can_refund_the_original_lot_and_coupon(self):
        self.exercise_precise_activity_and_coupon(selected=True, cancel=True)

    def exercise_precise_activity_and_coupon(self, *, selected=False, cancel=False):
        from coupons.models import Coupon, UserCoupon
        from engagement.services import config
        from orders.tests.factories import make_promotion
        from wallet.models import get_platform_wallet
        from wallet.services import get_wallet

        grant = self.authorize_store()
        config()
        buyer = self.accounts[self.boss.pk]
        provider = self.accounts[self.provider.pk]
        profile = self.provider.escort_profile
        profile.deposit_mode = 'CASH'
        profile.deposit_paid = profile.effective_deposit_required
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        self.service.price = 550
        self.service.commission_override = True
        self.service.commission_rate = 7
        self.service.save(update_fields=['price', 'commission_override', 'commission_rate'])
        provider_wallet = get_wallet(account=provider, user=self.provider)
        shop = get_platform_wallet()
        Wallet.objects.filter(pk__in=[shop.pk, provider_wallet.pk]).update(coin_units_per_coin=100)
        Wallet.objects.filter(user=self.boss).update(balance=500000, coin_units_per_coin=100)
        promotion = make_promotion(discount_rate=95)
        template = Coupon.objects.create(name='满53减1', discount_type='THRESHOLD', threshold=530, amount=10)
        coupon = UserCoupon.objects.create(account=buyer, coupon=template)
        self.login(self.boss)
        quote = self.ok(self.client.post('/api/orders/discount-options-preview/', {'service_id': self.service.pk},
                                        format='json'))
        choice = next(item for item in quote['options'] if item['coupon_id'] == coupon.pk and
                      item['promotion_id'] == promotion.pk)
        order_id, _ = self.prepare(discount_selection_token=choice['selection_token'], expected_amount=5200,
                                   coin_units_per_coin=100, client_request_id='precise-activity-coupon', fulfill=not cancel)
        order = Order.objects.get(pk=order_id)
        self.assertEqual((order.original_amount, order.amount, order.promo_discount, order.coupon_discount),
                         (550, 520, 20, 10))
        coupon.refresh_from_db()
        self.assertEqual((coupon.order_id, coupon.status), (order_id, UserCoupon.Status.USED))
        self.assertEqual(bool(order.funding_terms), selected)
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view', 'order:refund']
        role.save(update_fields=['permissions'])
        if cancel:
            self.login(self.staff)
            path = f'/api/admin/orders/{order_id}/refund/'
            payload = {'reason': '开工前按原支付退款', 'client_request_id': 'precise-activity-coupon-refund'}
            if selected:
                preview = self.ok(self.client.get(f'/api/admin/orders/{order_id}/refund-preview/',
                                                  {'coin_units_per_coin': 100, 'refund_amount': 5200}))
                self.assertTrue(preview['eligible'], preview)
                payload.update(coin_units_per_coin=100, plan_token=preview['plan_token'])
            self.ok(self.client.post(path, payload, format='json'))
            self.ok(self.client.post(path, payload, format='json'))
            self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                             [('PAY', -5200, 100), ('REFUND', 5200, 100)])
            coupon.refresh_from_db()
            self.assertEqual((coupon.order_id, coupon.status), (None, UserCoupon.Status.UNUSED))
            fee = order.platform_service_fees.get()
            self.assertEqual((fee.status, fee.original_coin_hundredths, fee.fee_coin_hundredths), ('NOT_DUE', 5500, 0))
            detail = self.ok(self.client.get(f'/api/admin/orders/{order_id}/platform-service-fee/'))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('NOT_DUE', 0), detail)
            plan = order.precise_settlement
            type(plan).objects.filter(pk=plan.pk).update(discount_terms=None)
            self.assertNotEqual(self.client.post(path, payload, format='json').data['code'], 0)
            self.assertEqual(self.ok(self.client.get(f'/api/admin/orders/{order_id}/platform-service-fee/'))['status'],
                             'REVIEW')
            self.assertEqual(order.refund_records.count(), 1)
            return
        Coupon.objects.filter(pk=template.pk).update(amount=20, is_active=False)
        type(promotion).objects.filter(pk=promotion.pk).update(discount_rate=80, is_active=False)
        type(self.service).objects.filter(pk=self.service.pk).update(commission_rate=25)
        self.settle(order_id, host_lag=timedelta(seconds=30))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                         [('PAY', -5200, 100), ('INCOME', 5115, 100), ('SHOP_INCOME', 85, 100)])
        fee = order.platform_service_fees.get()
        self.assertEqual(list(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME'])
                              .order_by('pk').values_list('created_at', flat=True)), [fee.settled_at, fee.settled_at])
        self.assertEqual((fee.status, fee.original_coin_hundredths, fee.fee_coin_hundredths, fee.license_reference),
                         ('ACCRUED', 5500, 55, str(grant.pk)))
        self.login(self.staff)
        path = f'/api/admin/orders/{order_id}/platform-service-fee/'
        from common.mysql_test_support import mysql_settlement_time
        from stores.db import transaction
        display_at = fee.settled_at + timedelta(seconds=5)
        clock = (mysql_settlement_time(display_at) if transaction.get_connection().vendor == 'mysql'
                 else patch('django.utils.timezone.now', return_value=display_at))
        with clock:
            display = self.ok(self.client.get(path))
            self.assertEqual((display['status'], display['fee_coins']), ('ACCRUED', 0), display)
            plan = order.precise_settlement
            for malformed in (None, {**plan.discount_terms, 'signature': 'invalid'}):
                with transaction.atomic():
                    type(plan).objects.filter(pk=plan.pk).update(discount_terms=malformed)
                    self.assertEqual(self.ok(self.client.get(path))['status'], 'REVIEW')
                    transaction.set_rollback(True)
            with transaction.atomic():
                order.transactions.filter(tx_type='INCOME').update(created_at=fee.payment.created_at - timedelta(seconds=1))
                self.assertEqual(self.ok(self.client.get(path))['status'], 'REVIEW')
                transaction.set_rollback(True)

    def test_continuously_renewed_authority_records_both_grants(self):
        self.assert_fee_uses_payment_grant(timedelta())

    def test_early_renewal_without_a_gap_records_both_grants(self):
        self.assert_fee_uses_payment_grant(-timedelta(hours=1))

    def assert_fee_uses_payment_grant(self, renewal_offset):
        from stores.license_status import status_for_store

        initial, renewal = self.authorize_store(renewal_offset=renewal_offset)
        order_id, _ = self.prepare()
        self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        fee = order.platform_service_fees.get()
        original = status_for_store(self.store, now=fee.payment.created_at)['current']
        at_settlement = status_for_store(self.store, now=order.settled_at)['current']
        self.assertEqual((original['id'], at_settlement['id']), (str(initial.pk), str(renewal.pk)))
        self.assertEqual((fee.status, fee.fee_coin_hundredths), ('ACCRUED', order.original_amount // 10))
        self.assertEqual(fee.license_reference, str(initial.pk))
        self.assertEqual({key: value for key, value in fee.license_terms.items() if key != 'signature'},
                         {**original, 'settlement_license': at_settlement})
        self.assertTrue(fee.license_terms['signature'])
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, order.shop_income)
        with store_context(self.store), patch('django.utils.timezone.now', return_value=order.settled_at):
            self.assertFalse(process_order(order_id))
        self.assertEqual(order.platform_service_fees.count(), 1)

    def test_renewal_without_a_same_store_activation_receipt_keeps_fee_unknown(self):
        _, renewal = self.authorize_store(renewal_offset=timedelta())
        order_id, _ = self.prepare()
        renewal.activation_events.update(store_slug='unverified-store')
        self.settle(order_id)
        fee = Order.objects.get(pk=order_id).platform_service_fees.get()
        self.assertEqual((fee.status, fee.review_reason, fee.fee_coin_hundredths),
                         ('REVIEW', 'PAYMENT_OUTSIDE_LICENSE', None))

    def test_payment_and_settlement_in_renewal_require_its_activation_receipt(self):
        from common.mysql_test_support import mysql_settlement_time
        from stores.db import transaction

        _, renewal = self.authorize_store(renewal_offset=timedelta())
        purchased_at = renewal.starts_at + timedelta(minutes=1)
        clock = (mysql_settlement_time(purchased_at) if transaction.get_connection().vendor == 'mysql'
                 else patch('django.utils.timezone.now', return_value=purchased_at))
        with clock:
            order_id, _ = self.prepare()
        renewal.activation_events.update(store_slug='unverified-store')
        self.settle(order_id, mature_at=purchased_at + timedelta(hours=73))
        fee = Order.objects.get(pk=order_id).platform_service_fees.get()
        self.assertLessEqual(renewal.starts_at, fee.payment.created_at)
        self.assertEqual((fee.status, fee.review_reason, fee.fee_coin_hundredths),
                         ('REVIEW', 'LICENSE_UNCONFIRMED', None))

    def test_renewal_with_conflicting_activation_receipts_keeps_fee_unknown(self):
        _, renewal = self.authorize_store(renewal_offset=timedelta())
        order_id, _ = self.prepare()
        receipt = renewal.activation_events.get()
        renewal.activation_events.create(store_slug=receipt.store_slug, actor_id=receipt.actor_id + 1)
        self.settle(order_id)
        fee = Order.objects.get(pk=order_id).platform_service_fees.get()
        self.assertEqual((fee.status, fee.review_reason, fee.fee_coin_hundredths),
                         ('REVIEW', 'PAYMENT_OUTSIDE_LICENSE', None))

    def test_renewal_with_activation_receipt_after_settlement_keeps_fee_unknown(self):
        _, renewal = self.authorize_store(renewal_offset=timedelta())
        order_id, _ = self.prepare()
        renewal.activation_events.update(created_at=timezone.now() + timedelta(days=10))
        self.settle(order_id)
        fee = Order.objects.get(pk=order_id).platform_service_fees.get()
        self.assertEqual((fee.status, fee.review_reason, fee.fee_coin_hundredths),
                         ('REVIEW', 'PAYMENT_OUTSIDE_LICENSE', None))

    def prepare_two_continuous_renewals(self):
        initial, interim = self.authorize_store(renewal_offset=-timedelta(hours=2), renewal_duration=timedelta(hours=12))
        order_id, _ = self.prepare()
        actor = PlatformAccount.objects.get(username=f'service-fee-owner-{self.store.slug}')
        activation = interim.activation_events.get()
        with patch('django.utils.timezone.now', return_value=interim.starts_at + timedelta(minutes=1)):
            token, _ = issue_tokens(actor, 'SMS', actor.phone)
            final, code = issue(AccessToken(token), store_slug=self.store.slug, tier='PRO', kind='RENEW',
                                starts_at=initial.ends_at - timedelta(minutes=30))
            _activate_after_verified_store_auth(store=self.store, actor_id=activation.actor_id, code=code)
        return order_id, initial, interim, final, actor

    def test_continuous_renewals_preserve_the_interim_grant(self):
        order_id, initial, interim, final, _ = self.prepare_two_continuous_renewals()
        self.settle(order_id)
        fee = Order.objects.get(pk=order_id).platform_service_fees.get()
        self.assertEqual(fee.status, 'ACCRUED')
        self.assertEqual(fee.license_reference, str(initial.pk))
        self.assertEqual([terms['id'] for terms in fee.license_terms['intermediate_renewals']], [str(interim.pk)])
        self.assertEqual(fee.license_terms['settlement_license']['id'], str(final.pk))

    def test_renewal_chain_cannot_skip_an_interim_grant_voided_after_it_began(self):
        order_id, _, interim, _, actor = self.prepare_two_continuous_renewals()
        type(interim).objects.filter(pk=interim.pk).update(voided_at=interim.starts_at + timedelta(minutes=2),
                                                         voided_by=actor, void_reason='隔离异常记录')
        self.settle(order_id)
        fee = Order.objects.get(pk=order_id).platform_service_fees.get()
        self.assertEqual((fee.status, fee.review_reason, fee.fee_coin_hundredths),
                         ('REVIEW', 'PAYMENT_OUTSIDE_LICENSE', None))

    def test_renewal_with_active_period_gap_keeps_fee_unknown(self):
        self.authorize_store(renewal_offset=timedelta(hours=1))
        order_id, _ = self.prepare()
        self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.status, fee.review_reason, fee.fee_coin_hundredths),
                         ('REVIEW', 'PAYMENT_OUTSIDE_LICENSE', None))
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, order.shop_income)

    def test_stored_renewal_evidence_is_required_for_detail_and_period(self):
        self.assert_stored_renewal_evidence_required(overlaps=False)

    def test_missing_settlement_grant_is_unknown_even_while_payment_grant_has_not_ended(self):
        self.assert_stored_renewal_evidence_required(overlaps=True)

    def assert_stored_renewal_evidence_required(self, *, overlaps):
        from orders.platform_service_fee import LEGACY_POLICY_VERSION
        from stores.db import transaction

        initial, renewal = self.authorize_store(renewal_offset=-timedelta(days=1) if overlaps else timedelta(),
                                                initial_duration=timedelta(days=4) if overlaps else None)
        order_id, _ = self.prepare()
        self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        fee = order.platform_service_fees.get()
        self.assertLess(fee.payment.created_at, renewal.starts_at)
        self.assertLessEqual(renewal.starts_at, fee.settled_at)
        if overlaps:
            self.assertLess(fee.settled_at, initial.ends_at)
        self.assertEqual(fee.license_reference, str(initial.pk))
        self.assertEqual(fee.settlement_license_reference, str(renewal.pk))
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        detail_path = f'/api/admin/orders/{order.pk}/platform-service-fee/'
        period_path = '/api/admin/orders/platform-service-fees/'
        period = {'month': timezone.localdate(order.settled_at).strftime('%Y-%m')}
        self.assertEqual(self.ok(self.client.get(detail_path))['fee_coin_hundredths'], fee.fee_coin_hundredths)
        self.assertEqual(self.ok(self.client.get(period_path, period))['net_coin_hundredths'], fee.fee_coin_hundredths)
        unsigned = {key: value for key, value in fee.license_terms.items() if key != 'signature'}
        for malformed in (unsigned, {key: value for key, value in fee.license_terms.items() if key != 'settlement_license'},
                          {**fee.license_terms, 'settlement_license': {**fee.license_terms['settlement_license'],
                                                                     'tier': 'BASIC'}}):
            with transaction.atomic():
                order.platform_service_fees.update(license_terms=malformed)
                self.assertIsNone(self.ok(self.client.get(detail_path))['fee_coin_hundredths'])
                self.assertIsNone(self.ok(self.client.get(period_path, period))['net_coin_hundredths'])
                transaction.set_rollback(True)
        with transaction.atomic():
            truncated = {key: value for key, value in unsigned.items() if key != 'settlement_license'}
            order.platform_service_fees.update(policy_version=LEGACY_POLICY_VERSION, license_terms=truncated)
            self.assertIsNone(self.ok(self.client.get(detail_path))['fee_coin_hundredths'])
            self.assertIsNone(self.ok(self.client.get(period_path, period))['net_coin_hundredths'])
            transaction.set_rollback(True)
        with transaction.atomic():
            order.platform_service_fees.update(policy_version=LEGACY_POLICY_VERSION, license_terms=unsigned,
                                               settlement_license_reference='')
            self.assertEqual(self.ok(self.client.get(detail_path))['fee_coin_hundredths'], fee.fee_coin_hundredths)
            self.assertEqual(self.ok(self.client.get(period_path, period))['net_coin_hundredths'], fee.fee_coin_hundredths)
            transaction.set_rollback(True)

    def test_directory_interface_failure_does_not_roll_back_core_settlement(self):
        self.authorize_store()
        order_id, _ = self.prepare()
        with patch('orders.platform_service_fee.status_for_store', side_effect=InterfaceError('隔离控制库断开')):
            self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        self.assertIsNotNone(order.settled_at)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.status, fee.review_reason), ('REVIEW', 'LICENSE_UNAVAILABLE'))
        self.assertIsNone(fee.fee_coin_hundredths)
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, order.shop_income)

    def test_fee_keeps_two_places_and_floors_only_display(self):
        from orders.platform_service_fee import fee_hundredths, whole_coins

        self.assertEqual(fee_hundredths(25600), 256)
        self.assertEqual(whole_coins(256), 2)
        self.assertEqual(whole_coins(fee_hundredths(25600) * 2), 5)

    def test_fee_detail_and_month_both_check_the_original_legacy_receipts(self):
        from stores.db import transaction

        self.authorize_store()
        buyer = self.accounts[self.boss.pk]
        buyer.boss_type = make_boss_type(discount_rate=90)
        buyer.save(update_fields=['boss_type'])
        order_id, _ = self.prepare()
        self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        detail_path = f'/api/admin/orders/{order.pk}/platform-service-fee/'
        period_path = '/api/admin/orders/platform-service-fees/'
        month = {'month': timezone.localdate(order.settled_at).strftime('%Y-%m')}
        expected = order.platform_service_fees.get().fee_coin_hundredths
        self.assertEqual(self.ok(self.client.get(detail_path))['fee_coin_hundredths'], expected)
        self.assertEqual(self.ok(self.client.get(period_path, month))['net_coin_hundredths'], expected)
        for tx_type in ('PAY', 'INCOME', 'SHOP_INCOME'):
            with self.subTest(tx_type=tx_type), transaction.atomic():
                credit = order.transactions.get(tx_type=tx_type)
                Transaction.objects.filter(pk=credit.pk).update(amount=credit.amount + 1, balance_after=credit.balance_after + 1)
                detail = self.ok(self.client.get(detail_path))
                period = self.ok(self.client.get(period_path, month))
                self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('REVIEW', None))
                self.assertEqual((period['status'], period['net_coin_hundredths']), ('REVIEW', None))
                transaction.set_rollback(True)
        income = order.transactions.get(tx_type='INCOME')
        with transaction.atomic():
            # 冲正自身漏挂订单时，仍按原流水找。结算后的冲正不倒算，恰好在结算时的要拦截。
            for offset, expected_fee in ((1, expected), (0, None)):
                reversal = Transaction.objects.create(wallet=income.wallet, reversal_of=income, status='FAILED',
                    tx_type='INCOME', amount=-income.amount, balance_before=income.amount, balance_after=0)
                Transaction.objects.filter(pk=reversal.pk).update(created_at=order.settled_at + timedelta(seconds=offset))
                self.assertEqual(self.ok(self.client.get(detail_path))['fee_coin_hundredths'], expected_fee)
                self.assertEqual(self.ok(self.client.get(period_path, month))['net_coin_hundredths'], expected_fee)
            transaction.set_rollback(True)
        for changes in (
            {'created_at': order.settled_at + timedelta(days=33)},
            {'coin_units_per_coin': 100, 'amount': income.amount * 10,
             'balance_after': income.balance_before + income.amount * 10},
        ):
            with self.subTest(changes=changes), transaction.atomic():
                Transaction.objects.filter(pk=income.pk).update(**changes)
                self.assertIsNone(self.ok(self.client.get(detail_path))['fee_coin_hundredths'])
                self.assertIsNone(self.ok(self.client.get(period_path, month))['net_coin_hundredths'])
                transaction.set_rollback(True)
        with transaction.atomic():
            paid = order.transactions.get(tx_type='PAY')
            Transaction.objects.create(order=order, wallet=paid.wallet, tx_type=Transaction.TxType.PAY,
                amount=paid.amount, balance_before=paid.balance_before, balance_after=paid.balance_after)
            self.assertIsNone(self.ok(self.client.get(detail_path))['fee_coin_hundredths'])
            self.assertIsNone(self.ok(self.client.get(period_path, month))['net_coin_hundredths'])
            transaction.set_rollback(True)

    def prepare_late_legacy_refund(self):
        from engagement.confirmation import aftersale_deadline

        self.service.price = 10100
        self.service.save(update_fields=['price'])
        buyer = self.accounts[self.boss.pk]
        buyer.boss_type = make_boss_type(discount_rate=90)
        buyer.save(update_fields=['boss_type'])
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:refund', 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        order_id, _ = self.prepare()
        self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.original_coin_hundredths, fee.fee_coin_hundredths), (101000, 1010))
        # Use a separate refund month. The controlled settlement clock created
        # original legacy credits. A timely original case models overlap in
        # historical records without bypassing either refund authorization.
        fee_month = timezone.localtime(fee.settled_at).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        first_of_refund_month = (fee_month + timedelta(days=32)).replace(day=1)
        base = f'/api/admin/orders/{order_id}/'
        partial_request = {'reason': '按原售后退部分店币', 'refund_amount': 40000,
                           'coin_units_per_coin': 100, 'client_request_id': 'platform-fee-partial'}
        with patch('django.utils.timezone.now', return_value=first_of_refund_month):
            self.assertNotEqual(self.client.post(base + 'refund/', partial_request, format='json').data['code'], 0)
        self.assertFalse(order.refund_records.exists())
        self.login(self.boss)
        case = self.ok(self.client.post(f'/api/orders/orders/{order_id}/aftersale/', {
            'reason': '原售后期内提交的核对申请', 'client_request_id': 'platform-fee-original-case',
        }, format='json'))
        self.assertLess(order.aftersales.get(pk=case['id']).created_at, aftersale_deadline(order))
        return order, fee, first_of_refund_month

    def exercise_late_legacy_refund(
        self, *, separate_refund_month=False, renewed_license=False, partial_only=False, initial_duration=None,
    ):
        from stores.db import transaction

        grants = self.authorize_store(renewal_offset=-timedelta(days=1) if renewed_license else None,
                                      initial_duration=timedelta(days=4) if renewed_license else initial_duration)
        order, fee, first_of_refund_month = self.prepare_late_legacy_refund()
        fee_month = timezone.localtime(fee.settled_at).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        base = f'/api/admin/orders/{order.pk}/'
        partial_request = {'reason': '按原售后退部分店币', 'coin_units_per_coin': 100}

        self.login(self.staff)
        refund_time_default = OrderRefund._meta.get_field('created_at')
        refunds = (
            (0, 40000, 61000, 610, 400, 'platform-fee-partial'),
            (1, 50900, 0, 0, 610, 'platform-fee-final'),
        )
        if partial_only:
            refunds = refunds[:1]
        for offset, amount, net, retained, reversed_fee, request_id in refunds:
            refund_at = first_of_refund_month + timedelta(seconds=offset)
            if offset and separate_refund_month:
                refund_at = (first_of_refund_month + timedelta(days=32)).replace(day=1)
            with (patch('django.utils.timezone.now', return_value=refund_at),
                  patch.object(refund_time_default, '_get_default', return_value=refund_at)):
                preview = self.ok(self.client.get(base + 'refund-preview/', {
                    'refund_amount': amount, 'coin_units_per_coin': 100,
                }))
                self.assertTrue(preview['eligible'], preview)
                payload = {**partial_request, 'refund_amount': amount, 'client_request_id': request_id,
                           'plan_token': preview['plan_token']}
                self.ok(self.client.post(base + 'refund/', payload, format='json'))
                self.ok(self.client.post(base + 'refund/', payload, format='json'))
            refund = order.refund_records.get(client_request_id=request_id)
            reversal = fee.reversals.get(order_refund=refund)
            self.assertEqual((reversal.net_original_coin_hundredths, reversal.retained_fee_coin_hundredths,
                              reversal.reversed_fee_coin_hundredths), (net, retained, reversed_fee))
            self.assertEqual((reversal.refunded_at, reversal.refund_month),
                             (refund.customer_transaction.created_at, refund_at.date().replace(day=1)))
            self.assertEqual(reversal.refund_transaction_id, refund.customer_transaction_id)
            data = self.ok(self.client.get(base + 'platform-service-fee/'))
            self.assertEqual((data['status'], data['fee_coins'], data['fee_coin_hundredths']),
                             ('ACCRUED', retained // 100, retained))
            with transaction.atomic():
                credit = refund.customer_transaction
                Transaction.objects.filter(pk=credit.pk).update(
                    amount=credit.amount + 1, balance_after=credit.balance_after + 1)
                data = self.ok(self.client.get(base + 'platform-service-fee/'))
                self.assertEqual((data['status'], data['fee_coin_hundredths'], data['review_reason']),
                                 ('REVIEW', None, 'REFUND_EVIDENCE_UNVERIFIED'))
                transaction.set_rollback(True)
            with transaction.atomic():
                fee.reversals.filter(pk=reversal.pk).update(refund_month=fee_month.date())
                data = self.ok(self.client.get(base + 'platform-service-fee/'))
                self.assertEqual((data['status'], data['fee_coin_hundredths']), ('REVIEW', None))
                transaction.set_rollback(True)
            with transaction.atomic():
                fee.reversals.filter(pk=reversal.pk).delete()
                data = self.ok(self.client.get(base + 'platform-service-fee/'))
                self.assertEqual((data['status'], data['fee_coin_hundredths']), ('REVIEW', None))
                transaction.set_rollback(True)
            with transaction.atomic():
                order.platform_service_fees.update(original_coin_hundredths=fee.original_coin_hundredths + 40000)
                data = self.ok(self.client.get(base + 'platform-service-fee/'))
                self.assertEqual((data['status'], data['fee_coin_hundredths']), ('REVIEW', None))
                transaction.set_rollback(True)
        fee.refresh_from_db()
        self.assertEqual((fee.original_coin_hundredths, fee.fee_coin_hundredths, fee.reversals.count()),
                         (101000, 1010, len(refunds)))
        if renewed_license:
            original, renewal = grants
            self.assertLessEqual(renewal.starts_at, fee.settled_at)
            self.assertLess(fee.settled_at, original.ends_at)
            self.assertEqual(fee.license_reference, str(original.pk))
            self.assertEqual(fee.license_terms['settlement_license']['id'], str(renewal.pk))
        return fee, fee_month.date(), first_of_refund_month.date()

    def test_late_legacy_refund_with_original_case_reverses_only_the_retained_fee(self):
        self.exercise_late_legacy_refund()

    def test_platform_finance_reads_partial_fee_reversal_after_original_staff_loses_access(self):
        fee, charge_month, refund_month = self.exercise_late_legacy_refund(
            partial_only=True, initial_duration=timedelta(days=60),
        )
        refund = fee.order.refund_records.get(client_request_id='platform-fee-partial')
        reversal = fee.reversals.get(order_refund=refund)
        self.assertEqual(refund.operator_account_id, self.accounts[self.staff.pk].pk)
        credit = refund.customer_transaction
        self.assertEqual((credit.amount, credit.coin_units_per_coin), (4000, 10))
        self.assertEqual(reversal.refund_transaction_id, credit.pk)

        with patch('django.utils.timezone.now', return_value=timezone.make_aware(
                datetime.combine(refund_month, time(hour=12)))):
            new_order_id, _ = self.prepare()
            self.settle(new_order_id)
        new_fee = Order.objects.get(pk=new_order_id).platform_service_fees.get()
        self.assertNotEqual(new_fee.payment_id, fee.payment_id)
        self.assertEqual(timezone.localdate(new_fee.settled_at).replace(day=1), refund_month)
        self.assertEqual(new_fee.fee_coin_hundredths, 1010)

        self.login(self.staff)
        order_path = f'/api/admin/orders/{fee.order_id}/'
        detail = order_path + 'platform-service-fee/'
        store_period = '/api/admin/orders/platform-service-fees/'
        refund_query = {'month': refund_month.strftime('%Y-%m')}
        self.assertEqual(self.ok(self.client.get(detail))['fee_coin_hundredths'], 610)
        self.assertEqual(self.ok(self.client.get(store_period, refund_query))['reversed_coin_hundredths'], 400)
        role = self.staff.admin_membership.roles.get()
        role.permissions = [perm for perm in role.permissions if perm not in {'order:refund', 'order:platform_fee_view'}]
        role.save(update_fields=['permissions'])
        self.assertEqual(self.ok(self.client.get(order_path))['id'], fee.order_id)
        for response in (self.client.get(detail), self.client.get(store_period, refund_query)):
            self.assertEqual(response.status_code, 403, response.data)
            self.assertNotIn('data', response.data)

        actor = PlatformAccount.objects.create(username='partial-fee-independent-finance',
                                               phone='13800001206', is_phone_verified=True)
        PlatformRoleGrant.objects.create(account=actor, role=PlatformRoleGrant.Role.FINANCE, scope_slug=self.store.slug)
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        finance = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        platform_period = '/api/admin/platform/service-fees'
        original = self.ok(finance.get(platform_period, {'month': charge_month.strftime('%Y-%m')}))
        current = self.ok(finance.get(platform_period, refund_query))
        for report, accrued, reversed_fee in ((original, 1010, 0), (current, 1010, 400)):
            self.assertEqual((report['status'], report['accrued_coin_hundredths'],
                              report['reversed_coin_hundredths'], report['net_coin_hundredths']),
                             ('VERIFIED', accrued, reversed_fee, accrued - reversed_fee))
            self.assertEqual([(row['slug'], row['status']) for row in report['stores']], [(self.store.slug, 'VERIFIED')])
        self.assertEqual(list(fee.order.refund_records.values_list('pk', 'client_request_id', 'customer_transaction_id')),
                         [(refund.pk, 'platform-fee-partial', refund.customer_transaction_id)])
        self.assertEqual(list(fee.reversals.values_list('pk', 'refund_transaction_id', 'reversed_fee_coin_hundredths')),
                         [(reversal.pk, refund.customer_transaction_id, 400)])

    @skipUnless(settings.DATABASES['default']['ENGINE'] == 'django.db.backends.mysql',
                '需要隔离 MySQL 核对同号退款的订单行锁')
    def test_concurrent_partial_refund_replays_one_credit_and_one_next_month_fee_reversal(self):
        from concurrent.futures import ThreadPoolExecutor
        from time import monotonic, sleep

        from django.db import connections
        from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql
        from stores.db import transaction

        with store_context(self.store):
            observer = transaction.get_connection()
            require_disposable_mysql(observer)
            self.authorize_store(initial_duration=timedelta(days=60))
            order, fee, refund_at = self.prepare_late_legacy_refund()
            payment_id = fee.payment_id
            wallet = Wallet.objects.get(user=self.boss)
            original_balance = wallet.balance
            self.login(self.staff)
            base = f'/api/admin/orders/{order.pk}/'
            url = base + 'refund/'

            def replay():
                try:
                    client = APIClient(**self.client.defaults)
                    client.credentials(HTTP_AUTHORIZATION='Bearer ' + self.tokens[self.staff.pk])
                    return client.post(url, payload, format='json')
                finally:
                    connections.close_all()

            with (patch('django.utils.timezone.now', return_value=refund_at),
                  patch.object(OrderRefund._meta.get_field('created_at'), '_get_default', return_value=refund_at),
                  ThreadPoolExecutor(max_workers=1) as pool):
                amount = {'refund_amount': 40000, 'coin_units_per_coin': 100}
                preview = self.ok(self.client.get(base + 'refund-preview/', amount))
                self.assertTrue(preview['eligible'], preview)
                payload = {**amount, 'reason': '按原售后退部分店币', 'client_request_id': 'platform-fee-partial',
                           'plan_token': preview['plan_token']}
                with transaction.atomic():
                    first = self.ok(self.client.post(url, payload, format='json'))
                    refund = order.refund_records.get(client_request_id=payload['client_request_id'])
                    reversal = fee.reversals.get(order_refund=refund)
                    concurrent = pool.submit(replay)
                    deadline = monotonic() + 8
                    while monotonic() < deadline and not concurrent.done():
                        if mysql_locking_sessions(observer, Order._meta.db_table, row_id=order.pk):
                            break
                        sleep(0.02)
                    else:
                        self.fail('同号退款未等待原订单行锁')
                self.assertEqual(self.ok(concurrent.result(timeout=15)), first)

            self.assertEqual(list(order.refund_records.values_list('pk', 'client_request_id', 'customer_transaction_id')),
                             [(refund.pk, payload['client_request_id'], refund.customer_transaction_id)])
            credits = order.transactions.filter(tx_type=Transaction.TxType.REFUND, wallet=wallet)
            self.assertEqual(list(credits.values_list('pk', 'amount', 'coin_units_per_coin', 'status')),
                             [(refund.customer_transaction_id, 4000, 10, Transaction.Status.SUCCESS)])
            wallet.refresh_from_db()
            self.assertEqual(wallet.balance - original_balance, 4000)
            self.assertEqual(list(order.platform_service_fees.values_list('pk', 'payment_id', 'fee_coin_hundredths')),
                             [(fee.pk, payment_id, 1010)])
            self.assertEqual(list(fee.reversals.values_list(
                'pk', 'order_refund_id', 'refund_transaction_id', 'refund_month',
                'net_original_coin_hundredths', 'retained_fee_coin_hundredths', 'reversed_fee_coin_hundredths',
            )), [(reversal.pk, refund.pk, refund.customer_transaction_id, refund_at.date(), 61000, 610, 400)])

            actor = PlatformAccount.objects.create(username='fee-race-finance', phone='13800001206',
                                                   is_phone_verified=True)
            PlatformRoleGrant.objects.create(account=actor, role=PlatformRoleGrant.Role.FINANCE,
                                             scope_slug=self.store.slug)
            token, _ = issue_tokens(actor, 'SMS', actor.phone)
            finance = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
            for month, accrued, reversed_fee in (
                (timezone.localdate(fee.settled_at), 1010, 0), (refund_at.date(), 0, 400),
            ):
                report = self.ok(finance.get('/api/admin/platform/service-fees', {'month': month.strftime('%Y-%m')}))
                self.assertEqual((report['status'], report['accrued_coin_hundredths'],
                                  report['reversed_coin_hundredths'], report['net_coin_hundredths']),
                                 ('VERIFIED', accrued, reversed_fee, accrued - reversed_fee))
                self.assertEqual([row['slug'] for row in report['stores']], [self.store.slug])

    def test_late_refund_reuses_the_payment_grant_after_continuous_renewal(self):
        from orders.platform_service_fee_refunds import _adjustment_facts
        from stores.db import transaction

        fee, _, month = self.exercise_late_legacy_refund(renewed_license=True)
        url = '/api/admin/orders/platform-service-fees/'
        query = {'month': month.strftime('%Y-%m')}
        self.assertEqual(self.ok(self.client.get(url, query))['reversed_coin_hundredths'], 1010)
        with transaction.atomic():
            terms = {key: value for key, value in fee.license_terms.items() if key != 'settlement_license'}
            fee.order.platform_service_fees.update(license_terms=terms)
            period = self.ok(self.client.get(url, query))
            self.assertEqual((period['status'], period['reversed_coin_hundredths'], period['pending_refund_order_ids']),
                             ('REVIEW', None, [fee.order_id]))
            transaction.set_rollback(True)
        fee.rate_bps *= 2
        fee.fee_coin_hundredths *= 2
        with self.assertRaisesRegex(ValueError, '原计提或付款凭证待核对'):
            _adjustment_facts(fee, list(fee.order.refund_records.all()))

    def test_paid_fee_and_cross_month_refund_survive_another_effective_renewal(self):
        from stores.license_status import status_for_store
        from stores.models import StoreLicenseCode

        fee, charge_month, refund_month = self.exercise_late_legacy_refund(renewed_license=True, partial_only=True)
        order = fee.order
        original_fee = order.platform_service_fees.values().get()
        original_refund = order.refund_records.values().get()
        original_reversal = fee.reversals.values().get()
        credit = Transaction.objects.get(pk=original_refund['customer_transaction_id'])
        self.assertEqual((fee.rate_bps, fee.fee_coin_hundredths), (100, 1010))
        self.assertEqual((credit.amount, credit.coin_units_per_coin, credit.status),
                         (4000, 10, Transaction.Status.SUCCESS))
        self.assertEqual(original_reversal['refund_transaction_id'], credit.pk)
        settled_license = StoreLicenseCode.objects.get(pk=fee.settlement_license_reference)
        actor = PlatformAccount.objects.get(username=f'service-fee-owner-{self.store.slug}')
        renewed_at = credit.created_at + timedelta(seconds=1)
        with patch('django.utils.timezone.now', return_value=renewed_at):
            current = status_for_store(self.store)
            self.assertEqual((current['status'], current['current']['id']), ('ACTIVE', fee.settlement_license_reference))
            token, _ = issue_tokens(actor, 'SMS', actor.phone)
            _, code = issue(AccessToken(token), store_slug=self.store.slug, tier=settled_license.tier, kind='RENEW')
            renewal, activated = _activate_after_verified_store_auth(
                store=self.store, actor_id=settled_license.activated_by_id, code=code,
            )
        self.assertTrue(activated)
        self.assertEqual(renewal.starts_at, settled_license.ends_at)
        self.assertGreater(renewal.activated_at, credit.created_at)

        base = f'/api/admin/orders/{order.pk}/'
        with patch('django.utils.timezone.now', return_value=renewal.starts_at + timedelta(seconds=1)):
            current = status_for_store(self.store)
            self.assertEqual((current['status'], current['current']['id']), ('ACTIVE', str(renewal.pk)))
            replay = self.ok(self.client.post(base + 'refund/', {
                'client_request_id': original_refund['client_request_id'], 'reason': original_refund['reason'],
                'refund_amount': 40000, 'coin_units_per_coin': 100,
            }, format='json'))
            self.assertEqual((replay['id'], replay['payment_status']), (order.pk, Order.PaymentStatus.PARTIALLY_REFUNDED))
            detail = self.ok(self.client.get(base + 'platform-service-fee/'))
            self.assertEqual((detail['status'], detail['fee_coin_hundredths']), ('ACCRUED', 610))
            for month, accrued, reversed_fee in ((charge_month, 1010, 0), (refund_month, 0, 400)):
                month_query = {'month': month.strftime('%Y-%m')}
                period = self.ok(self.client.get('/api/admin/orders/platform-service-fees/', month_query))
                self.assertEqual((period['status'], period['accrued_coin_hundredths'],
                                  period['reversed_coin_hundredths'], period['net_coin_hundredths']),
                                 ('VERIFIED', accrued, reversed_fee, accrued - reversed_fee))
        self.assertEqual(order.platform_service_fees.values().get(), original_fee)
        self.assertEqual(order.refund_records.values().get(), original_refund)
        self.assertEqual(fee.reversals.values().get(), original_reversal)
        self.assertEqual(list(order.transactions.filter(tx_type=Transaction.TxType.REFUND, wallet_id=credit.wallet_id)
                              .values_list('pk', 'amount', 'created_at')), [(credit.pk, 4000, credit.created_at)])

    def test_period_fee_keeps_original_charge_and_separate_actual_refund_month(self):
        from stores.db import transaction

        fee, charged_month, refunded_month = self.exercise_late_legacy_refund()
        url = '/api/admin/orders/platform-service-fees/'
        charged = self.ok(self.client.get(url, {'month': charged_month.strftime('%Y-%m')}))
        refunded = self.ok(self.client.get(url, {'month': refunded_month.strftime('%Y-%m')}))
        self.assertEqual((charged['status'], charged['accrued_coin_hundredths'],
                          charged['reversed_coin_hundredths'], charged['net_coins']),
                         ('VERIFIED', 1010, 0, 10))
        self.assertEqual((refunded['status'], refunded['accrued_coin_hundredths'],
                          refunded['reversed_coin_hundredths'], refunded['net_coins']),
                         ('VERIFIED', 0, 1010, -11))
        with transaction.atomic():
            fee.reversals.order_by('pk').first().delete()
            missing = self.ok(self.client.get(url, {'month': refunded_month.strftime('%Y-%m')}))
            self.assertEqual((missing['status'], missing['net_coin_hundredths']), ('REVIEW', None))
            existing = self.ok(self.client.get(url, {'month': charged_month.strftime('%Y-%m')}))
            self.assertEqual((existing['status'], existing['net_coin_hundredths']), ('VERIFIED', 1010))
            transaction.set_rollback(True)
        with transaction.atomic():
            fee.reversals.all().delete()
            Transaction.objects.filter(pk__in=fee.order.refund_records.values('customer_transaction_id')).update(
                status=Transaction.Status.FAILED)
            missing = self.ok(self.client.get(url, {'month': refunded_month.strftime('%Y-%m')}))
            self.assertEqual((missing['status'], missing['reversed_coin_hundredths'],
                              missing['pending_refund_order_ids']), ('REVIEW', None, [fee.order_id]))
            transaction.set_rollback(True)
        with transaction.atomic():
            fee.reversals.all().delete()
            Transaction.objects.filter(pk__in=fee.order.refund_records.values('customer_transaction_id')).update(
                created_at=fee.settled_at)
            misplaced = self.ok(self.client.get(url, {'month': refunded_month.strftime('%Y-%m')}))
            self.assertEqual((misplaced['status'], misplaced['reversed_coin_hundredths'],
                              misplaced['pending_refund_order_ids']), ('REVIEW', None, [fee.order_id]))
            transaction.set_rollback(True)

    def test_period_fee_floors_only_after_sum_and_marks_a_missing_charge_unknown(self):
        from stores.db import transaction

        self.authorize_store()
        self.service.price = 2560
        self.service.save(update_fields=['price'])
        orders = []
        for _ in range(2):
            order_id, _ = self.prepare()
            self.settle(order_id)
            orders.append(Order.objects.get(pk=order_id))
        month = timezone.localtime(orders[-1].settled_at).strftime('%Y-%m')
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        url = '/api/admin/orders/platform-service-fees/'
        detail = self.ok(self.client.get(url, {'month': month}))
        self.assertEqual((detail['status'], detail['net_coin_hundredths'], detail['net_coins']),
                         ('VERIFIED', 512, 5))
        with transaction.atomic():
            orders[0].platform_service_fees.all().delete()
            missing = self.ok(self.client.get(url, {'month': month}))
            self.assertEqual((missing['status'], missing['net_coin_hundredths'], missing['verified_accrued_coin_hundredths'],
                              missing['pending_accrual_order_ids']), ('REVIEW', None, 256, [orders[0].pk]))
            transaction.set_rollback(True)
        self.login(self.provider)
        self.assertEqual(self.client.get(url, {'month': month}).status_code, 403)

    def test_period_fee_proves_prior_refund_without_relying_on_later_refund_receipt(self):
        from stores.db import transaction

        fee, _, first_month = self.exercise_late_legacy_refund(separate_refund_month=True)
        latest = fee.reversals.order_by('refunded_at').last()
        path = '/api/admin/orders/platform-service-fees/'
        with transaction.atomic():
            # 第二笔退单在上月登记，实际返款在下月。上月不能提前冲回。
            first = fee.reversals.order_by('refunded_at').first()
            OrderRefund.objects.filter(pk=latest.order_refund_id).update(created_at=first.refunded_at + timedelta(days=1))
            for month, amount in ((first_month, -400), (latest.refund_month, -610)):
                report = self.ok(self.client.get(path, {'month': month.strftime('%Y-%m')}))
                self.assertEqual((report['status'], report['net_coin_hundredths']), ('VERIFIED', amount))
            latest.delete()
            prior = self.ok(self.client.get(path, {'month': first_month.strftime('%Y-%m')}))
            self.assertEqual((prior['status'], prior['net_coin_hundredths']), ('VERIFIED', -400))
            later = (first_month + timedelta(days=32)).replace(day=1)
            missing = self.ok(self.client.get(path, {'month': later.strftime('%Y-%m')}))
            self.assertEqual((missing['status'], missing['net_coin_hundredths']), ('REVIEW', None))
            transaction.set_rollback(True)

    def test_period_fee_rechecks_a_later_reversal_booked_in_an_earlier_month(self):
        from stores.db import transaction

        fee, charge_month, first_month = self.exercise_late_legacy_refund(
            separate_refund_month=True, renewed_license=True)
        later = fee.reversals.order_by('refunded_at').last()
        url = '/api/admin/orders/platform-service-fees/'
        for month, accrued, reversed_amount in (
            (charge_month, 1010, 0), (first_month, 0, 400), (later.refund_month, 0, 610),
        ):
            report = self.ok(self.client.get(url, {'month': month.strftime('%Y-%m')}))
            self.assertEqual((report['status'], report['accrued_coin_hundredths'], report['reversed_coin_hundredths']),
                             ('VERIFIED', accrued, reversed_amount), report)

        with transaction.atomic():
            fee.reversals.filter(pk=later.pk).update(refund_month=first_month)
            for month in (first_month, later.refund_month):
                report = self.ok(self.client.get(url, {'month': month.strftime('%Y-%m')}))
                self.assertEqual((report['status'], report['reversed_coin_hundredths'], report['net_coin_hundredths'],
                                  report['pending_refund_order_ids']), ('REVIEW', None, None, [fee.order_id]), report)
            original = self.ok(self.client.get(url, {'month': charge_month.strftime('%Y-%m')}))
            self.assertEqual((original['status'], original['net_coin_hundredths']), ('VERIFIED', 1010), original)
            transaction.set_rollback(True)

    def test_operating_roi_includes_authorized_fee_after_summing_period_hundredths(self):
        self.exercise_operating_fee_cost()

    @skipUnlessDBFeature('has_select_for_update')
    @override_settings(PAYROLL_REFUND_ACCOUNTING_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True)
    def test_operating_roi_adds_the_fee_once_to_each_complete_cost_total(self):
        self.exercise_operating_fee_cost(verify_totals=True)

    def exercise_operating_fee_cost(self, *, verify_totals=False):
        from console.models import BusinessDictionaryItem, SalaryPlan
        from console.payroll_models import PayrollEventBarrier
        from console.test_operating_workflow import seed_payroll_fixture
        from stores.db import transaction
        from wallet.models import SystemConfig, get_platform_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        if verify_totals:
            seed_payroll_fixture()
            PayrollEventBarrier.objects.get_or_create(pk=1)
        self.authorize_store()
        self.service.price = 2560
        self.service.save(update_fields=['price'])
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        shop = get_platform_wallet()
        from wallet.services import get_wallet
        provider = get_wallet(account=self.accounts[self.provider.pk], user=self.provider)
        Wallet.objects.filter(pk__in=[shop.pk, provider.pk]).update(coin_units_per_coin=100)
        Wallet.objects.filter(user=self.boss).update(coin_units_per_coin=100, balance=500000)
        orders = []
        for _ in range(2):
            order_id, _ = self.prepare()
            with store_context(self.store):
                self.assertTrue(process_order(order_id))
            orders.append(Order.objects.get(pk=order_id))
        day = timezone.localdate(orders[-1].settled_at)
        first = timezone.localdate(orders[0].transactions.get(tx_type='PAY').created_at)
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'roi:view', 'salary:view', 'salary:edit', 'salary:confirm', 'cost:edit']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        if verify_totals:
            position = BusinessDictionaryItem.objects.get(type='SALARY_POSITION', code='OPERATIONS')
            plan = SalaryPlan.objects.create(position=position, name='隔离费用成本零薪资')
            days = [first + timedelta(days=offset) for offset in range((day - first).days + 1)]
            for month in sorted({item.strftime('%Y-%m') for item in days}):
                result = self.client.post('/api/admin/salary-assignments/', {
                    'month': month, 'account': self.accounts[self.staff.pk].pk, 'plan': plan.pk,
                }, format='json')
                self.assertEqual((result.status_code, result.data['code']), (201, 0), result.data)
                preview = self.ok(self.client.get('/api/admin/payroll/preview/', {'month': month}))
                self.ok(self.client.post('/api/admin/payroll/confirm/', {
                    'month': month, 'fingerprint': preview['fingerprint'],
                }, format='json'))
            ad = BusinessDictionaryItem.objects.get(type='COST_CATEGORY', code='AD_SPEND')
            channel = BusinessDictionaryItem.objects.get(type='AD_CHANNEL', code='UNKNOWN')
            for item in days:
                result = self.client.post('/api/admin/operating-costs/', {
                    'day': item.isoformat(), 'category': ad.pk, 'channel': channel.pk, 'amount_fen': 0,
                    'note': '隔离成本核对：当日未投流', 'client_request_id': f'fee-cost-ad-{item.isoformat()}',
                }, format='json')
                self.assertEqual(result.data['code'], 0, result.data)

        path = '/api/admin/operating-roi/'
        params = {'start_date': first.isoformat(), 'end_date': day.isoformat()}
        before = self.ok(self.client.get(path, params))
        self.assertNotIn('platform_service_fee', before['operating'])
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        result = self.ok(self.client.get(path, params))
        fee = result['operating']['platform_service_fee']
        self.assertEqual((fee['status'], fee['net_coin_hundredths'], fee['cost_fen'],
                          fee['conversion_remainder_coin_hundredths']), ('VERIFIED', 512, 51, 2))
        with override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False):
            historical = self.ok(self.client.get(path, params))
            self.assertEqual(historical['operating']['platform_service_fee'], fee)
        if verify_totals:
            for view in ('operating', 'provisional'):
                self.assertTrue(before[view]['complete'], before)
                self.assertEqual(result[view]['total_cost_fen'], before[view]['total_cost_fen'] + 51)
                self.assertEqual(result[view]['profit_fen'], before[view]['profit_fen'] - 51)
        prior_day = (first - timedelta(days=1)).isoformat()
        early = self.ok(self.client.get(path, {'start_date': prior_day, 'end_date': prior_day}))
        self.assertEqual(early['operating']['platform_service_fee']['net_coin_hundredths'], 0)
        with transaction.atomic():
            orders[0].platform_service_fees.all().delete()
            unknown = self.ok(self.client.get(path, params))
            fee = unknown['operating']['platform_service_fee']
            self.assertEqual((fee['status'], fee['cost_fen'], fee['verified_accrued_coin_hundredths']),
                             ('REVIEW', None, 256))
            self.assertIsNone(unknown['provisional']['total_cost_fen'])
            transaction.set_rollback(True)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False)
    def test_operating_roi_keeps_previous_scope_when_no_fee_has_been_recorded(self):
        self.authorize_store()
        order_id, _ = self.prepare()
        self.settle(order_id)
        order = Order.objects.get(pk=order_id)
        self.assertFalse(order.platform_service_fees.exists())
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'roi:view', 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        day = timezone.localdate(order.settled_at).isoformat()
        result = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))
        self.assertNotIn('platform_service_fee', result['operating'])

    def test_operating_roi_recognizes_reversed_fee_on_actual_refund_day(self):
        fee, _, _ = self.exercise_late_legacy_refund(separate_refund_month=True)
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'roi:view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        first = fee.reversals.order_by('refunded_at').first()
        day = timezone.localdate(first.refunded_at).isoformat()
        result = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))
        cost = result['operating']['platform_service_fee']
        self.assertEqual((cost['status'], cost['net_coin_hundredths'], cost['cost_fen']), ('VERIFIED', -400, -40))

    def test_period_fee_rejects_a_new_settlement_between_candidate_reads(self):
        from orders.platform_service_fee_period import _period_candidates

        self.authorize_store()
        order_id, _ = self.prepare()
        role = self.staff.admin_membership.roles.get()
        role.permissions = [*role.permissions, 'order:platform_fee_view']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        month = timezone.localtime(timezone.now() + timedelta(hours=73)).strftime('%Y-%m')

        def candidates_then_settle(*args):
            batch = _period_candidates(*args)
            if not Order.objects.get(pk=order_id).settled_at:
                self.settle(order_id)
            return batch

        path = '/api/admin/orders/platform-service-fees/'
        with patch('orders.platform_service_fee_period._period_candidates', side_effect=candidates_then_settle):
            report = self.ok(self.client.get(path, {'month': month}))
        self.assertEqual((report['status'], report['snapshot_changed'], report['net_coin_hundredths']),
                         ('REVIEW', True, None))
        report = self.ok(self.client.get(path, {'month': month}))
        self.assertEqual((report['status'], report['snapshot_changed'], report['net_coin_hundredths']),
                         ('VERIFIED', False, 1000))


@skipUnless({'store_a', 'store_b'}.issubset(settings.DATABASES), 'Requires two isolated store databases')
@override_settings(ISOLATED_CONTROL_PLANE=True, LEGACY_FORCE_AUTH_COMPAT=False, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                   REQUIRE_ORDER_EVIDENCE_IMAGES=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, PLATFORM_IDENTITY_ENABLED=True,
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
class PlatformServiceFeeDetailIsolationTests(APITransactionTestCase):
    databases = {'default', 'store_a', 'store_b'} & settings.DATABASES.keys()
    reset_sequences = True
    login = PlatformServiceFeeTests.login
    ok = PlatformServiceFeeTests.ok
    prepare = PlatformServiceFeeTests.prepare
    settle = PlatformServiceFeeTests.settle
    authorize_store = PlatformServiceFeeTests.authorize_store

    def test_unverified_original_payment_keeps_verified_subtotal_and_same_id_in_other_store(self):
        mature_at = timezone.now() + timedelta(days=4)

        def settle_orders(slug, alias, host, price, count):
            self.store, _ = Store.objects.update_or_create(slug=slug, defaults={
                'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE,
            })
            self.client = APIClient(HTTP_HOST=host)
            with store_context(self.store):
                fixture.ProviderAfterSaleStatusTest.setUp(self)
                self.authorize_store()
                self.service.price = price
                self.service.save(update_fields=['price'])
                role = self.staff.admin_membership.roles.get()
                role.permissions = [*role.permissions, 'order:platform_fee_view']
                role.save(update_fields=['permissions'])
                orders = []
                for _ in range(count):
                    order_id, _ = self.prepare()
                    self.settle(order_id, mature_at=mature_at)
                    orders.append(Order.objects.get(pk=order_id))
                self.login(self.staff)
                return self.store, self.client, orders

        first, local, (affected, sibling) = settle_orders('shenglang', 'store_a', 'sl.esports.club', 2560, 2)
        _, neighbor, (remote,) = settle_orders('xinan', 'store_b', 'xa.esports.club', 5120, 1)
        self.assertEqual(affected.pk, remote.pk)
        path = f'/api/admin/orders/{affected.pk}/platform-service-fee/'
        initial = self.ok(local.get(path))
        self.assertEqual((initial['status'], initial['fee_coin_hundredths']), ('ACCRUED', 256))
        with store_context(first):
            self.assertFalse(affected.refund_records.exists())
            self.assertFalse(affected.transactions.filter(tx_type='REFUND').exists())
            payment = affected.transactions.get(tx_type='PAY')
            Transaction.objects.filter(pk=payment.pk).update(
                amount=payment.amount + 1, balance_after=payment.balance_after + 1)
        detail = self.ok(local.get(path))
        period = self.ok(local.get('/api/admin/orders/platform-service-fees/', {
            'month': timezone.localtime(affected.settled_at).strftime('%Y-%m'),
        }))
        good = self.ok(local.get(f'/api/admin/orders/{sibling.pk}/platform-service-fee/'))
        other = self.ok(neighbor.get(path))
        self.assertEqual((detail['status'], detail['fee_coin_hundredths'], detail['fee_coins'], detail['review_reason']),
                         ('REVIEW', None, None, 'ACCRUAL_EVIDENCE_UNVERIFIED'))
        self.assertEqual((period['status'], period['net_coin_hundredths'], period['verified_accrued_coin_hundredths'],
                          period['pending_accrual_order_ids'], period['pending_refund_order_ids']),
                         ('REVIEW', None, 256, [affected.pk], []))
        self.assertEqual((good['status'], good['fee_coin_hundredths'], good['review_reason']), ('ACCRUED', 256, None))
        self.assertEqual((other['status'], other['fee_coin_hundredths'], other['review_reason']), ('ACCRUED', 512, None))
