from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.test import override_settings, skipIfDBFeature
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient, APITransactionTestCase

from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from console.reservation_deadlines import save_deadlines
from engagement.models import DefaultPaymentSource, RechargePackage
from orders import early_completion_hours as hours
from orders.models import DualHourlyAgreement, Order
from orders.settlement import SettlementError
from orders.tests import test_release_flow as flow
from orders.tests.factories import make_provider, make_service
from orders.tests.test_reservation_api import slot
from stores.context import current_store, resolve_store, store_context
from stores.db import transaction
from stores.models import Store
from wallet.models import IdempotencyKey, ProviderReport, Transaction, Wallet


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, PROVIDER_WECHAT_GATE_ENABLED=False,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, EARLY_COMPLETION_HOURS_ENABLED=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False)
class DualHourlyRefundTest(APITransactionTestCase):
    databases = {'default', 'store_a'} if settings.ISOLATED_CONTROL_PLANE else {'default'}
    databases |= {'store_b'} if 'store_b' in settings.DATABASES else set()
    reset_sequences = True
    login = flow.ReleaseFlowTest.login
    ok = flow.ReleaseFlowTest.ok

    def setUp(self):
        if settings.ISOLATED_CONTROL_PLANE:
            Store.objects.update_or_create(slug='shenglang', defaults={
                'name': '声浪', 'database_alias': 'store_a', 'status': Store.Status.ACTIVE,
                'initialized_at': timezone.now(),
            })
            self.enterContext(store_context(resolve_store('shenglang', publish_snapshot=False)))
            self.client = APIClient(HTTP_HOST='sl.esports.club')
        self.set_up_hourly_fixtures()

    def set_up_hourly_fixtures(self):
        flow.ReleaseFlowTest.setUp(self)
        save_deadlines(30, 60, 0, lambda *_: None)
        from console.room_confirmation_config import save_room_confirmation

        save_room_confirmation(60, 0, lambda *_: None)
        self.boss_account = self.accounts[self.boss.pk]
        self.affected_account = self.accounts[self.provider.pk]
        self.other = make_provider(deposit_paid=40000)
        self.other_account = get_or_create_account_for_legacy_user(self.other)
        self.accounts[self.other.pk] = self.other_account
        link_legacy_relations(self.other, self.other_account)
        profile = self.other.escort_profile
        profile.account = self.other_account
        profile.save(update_fields=['account'])
        self.service = make_service(price=10000, commission_rate=20, billing_provider_count=2,
                                    fulfillment_provider_count=2, price_unit='小时')
        RechargePackage.objects.create(amount=100000, gift_amount=0, active=True)

    def paid_order(self, *, booked_hours=2, coupon=None):
        start = slot(hour=10)
        self.login(self.admin)
        self.ok(self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.boss_account.pk, 'amount': 100000, 'gift_amount': 0,
            'trade_no': 'isolated-dual-hourly-topup', 'proof_image': flow.screenshot(),
            'client_request_id': 'dual-hourly-topup',
        }, format='multipart'))
        self.login(self.boss)
        if coupon:
            owned = self.ok(self.client.post(f'/api/coupons/{coupon.pk}/claim/', {}, format='json'))['id']
        booking = self.ok(self.client.post('/api/orders/reservations/', {
            'service_id': self.service.pk,
            'provider_account_ids': [self.affected_account.pk, self.other_account.pk],
            'start_time': start.isoformat(), 'end_time': (start + timedelta(hours=booked_hours)).isoformat(),
        }, format='json'))
        booking_url = f"/api/orders/reservations/{booking['id']}/"
        for user in (self.provider, self.other):
            self.login(user)
            self.ok(self.client.post(booking_url + 'confirm/', {}, format='json'))
        self.login(self.boss)
        data = {'expected_amount': self.service.price * 2 * booked_hours, 'client_request_id': 'dual-hourly-payment'}
        if coupon:
            quote = self.ok(self.client.get(booking_url + 'quote/'))
            self.assertEqual((quote['original_amount'], quote['amount'], quote['discount_option_key']),
                             (2000, 2000 - coupon.amount, f'none|coupon:{owned}'))
            data.update(expected_amount=quote['amount'], expected_service=quote['service'],
                        discount_selection_token=quote['discount_selection_token'])
        order_id = self.ok(self.client.post(booking_url + 'convert/', data, format='json'))['order']['id']
        for user in (self.provider, self.other):
            self.login(user)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/',
                                     {'entry_image': flow.screenshot()}, format='multipart'))
        return Order.objects.get(pk=order_id)

    def submit_completion(self, order, provider, at):
        self.login(provider)
        with flow.settlement_time(at):
            return self.ok(self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
                'completion_image': flow.screenshot(), 'client_request_id': f'dual-hourly-complete-{provider.pk}',
            }, format='multipart'))

    def early_url(self, order, seat=1):
        return f'/api/orders/orders/{order.pk}/early-completion/hours/seats/{seat}/'

    def transfer_hourly_seat(self, order, *, minutes, retained, transferred):
        from orders.models import OrderOriginalShareTransfer

        incoming = make_provider(deposit_paid=40000)
        account = get_or_create_account_for_legacy_user(incoming)
        self.accounts[incoming.pk] = account
        link_legacy_relations(incoming, account)
        profile = incoming.escort_profile
        profile.account = account
        profile.save(update_fields=['account'])
        handover = order.in_service_at + timedelta(minutes=minutes)
        url = f'/api/orders/orders/{order.pk}/'
        self.login(self.admin)
        with flow.settlement_time(handover):
            self.ok(self.client.post(f'/api/admin/orders/{order.pk}/transfer/', {
                'reason': '隔离同席转单验收', 'transfers': [{
                    'old_provider_id': self.affected_account.pk, 'new_provider_id': account.pk,
                    'original_share': {'retained': retained, 'transferred': transferred, 'agreement': '双方确认原价份额'},
                }],
            }, format='json'))
            event = OrderOriginalShareTransfer.objects.get(previous_segment__attribution__order=order)
            self.login(self.provider)
            self.ok(self.client.post(url + 'participation-evidence/', {
                'segment_id': event.previous_segment_id, 'completion_image': flow.screenshot(),
            }, format='multipart'))
            self.login(incoming)
            self.ok(self.client.post(url + 'participation-start/', {
                'segment_id': event.next_segment_id, 'entry_image': flow.screenshot(),
                'client_request_id': 'seat-plan-handover-start',
            }, format='multipart'))

        return incoming, account, event, handover

    def review_hourly_segment(self, order, segment_id, user):
        self.login(user)
        for action, values in (('open', {}), ('upload', {'image': flow.screenshot()}), ('submit', {'version': 0})):
            self.ok(self.client.post(f'/api/orders/orders/{order.pk}/segment-report/', {
                'action': action, 'segment_id': segment_id,
                'client_request_id': f'confirmed-seat-{segment_id}-{action}', **values,
            }, format='multipart' if action == 'upload' else 'json'))
        self.login(self.admin)
        result = self.client.post(f'/api/admin/orders/{order.pk}/segments/{segment_id}/report-review/',
            {'action': 'approve', 'version': 1}, format='json')
        self.assertEqual(self.ok(result)['status'], 'APPROVED')
        return result

    def test_transferred_shared_coupon_uses_original_seat_payment(self):
        self.check_transferred_shared_coupon()

    def test_transferred_shared_coupon_matures_in_xinan_with_colliding_ids(self):
        if 'store_b' not in self.databases:
            self.skipTest('需要登记的第二门店测试库')
        first_order, first_coupon, first_voucher = self.check_transferred_shared_coupon()
        first_store = self.store

        self.set_up_xinan()
        order, coupon, voucher = self.check_transferred_shared_coupon(
            face=600, provider_incomes=(154, 236, 560), deductions=(70, 100))
        self.assertEqual(self.store.slug, 'xinan')
        self.assertEqual((order.pk, coupon.pk, voucher), (first_order.pk, first_coupon.pk, first_voucher))

        with store_context(first_store):
            original = Order.objects.get(pk=order.pk)
            self.assertEqual(list(original.transactions.exclude(tx_type__in=['INCOME', 'SHOP_INCOME'])
                                  .order_by('pk').values_list('tx_type', 'amount')),
                             [('PAY', -1600), ('REFUND', 300)])
            self.assertEqual(original.platform_service_fees.get().fee_coin_hundredths, 170)
            self.assertEqual((original.coupon_discount, original.used_coupons.get().pk), (400, voucher))

    @override_settings(PLATFORM_IDENTITY_ENABLED=True, SEGMENT_STANDARD_TRANSFER_ENABLED=True,
                       SEGMENT_ECONOMICS_CAPTURE_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                       SEGMENT_REPORT_ENABLED=True, SEGMENT_SETTLEMENT_ENABLED=True)
    def check_transferred_shared_coupon(self, *, face=400, provider_incomes=(156, 234, 640), deductions=(100, 150)):
        from coupons.models import SharedHourlyCouponPayment
        from engagement.confirmation import aftersale_deadline, process_order
        from orders.dual_hourly_transfer_refund import PROOF
        from orders.platform_service_fee_refunds import fee_after_refunds
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests

        self.store = current_store() or resolve_store()
        PlatformServiceFeeTests.authorize_store(self)
        order, coupon = self.shared_coupon_order(face=face)
        seat_paid = 1000 - face // 2
        paid = 2 * seat_paid
        returned = seat_paid - 500
        balance = 100000 - paid + returned
        original_net = (2000 - returned) * 10
        fee_amount = original_net // 100
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((payment.amount, order.coupon_discount, payment.wallet.balance), (-paid, face, 100000 - paid))
        incoming, account, event, handover = self.transfer_hourly_seat(
            order, minutes=20, retained=400, transferred=600)
        other = event.previous_segment.attribution.segments.get(provider_account=self.other_account)
        cutoff = handover + timedelta(minutes=15)
        self.submit_completion(order, incoming, cutoff)
        coupon.threshold = 1500
        coupon.save(update_fields=['threshold'])
        with flow.settlement_time(cutoff + timedelta(seconds=1)):
            for user, key, seconds in (
                (self.provider, 'coupon-transfer-a', 1200),
                (incoming, 'coupon-transfer-c', 900),
                (self.boss, 'coupon-transfer-boss', 2100),
            ):
                signed = self.confirm_by_http(order, user, key, seconds=seconds)
                self.assertEqual(signed.status_code, 201, signed.data)
            self.review_hourly_segment(order, event.previous_segment_id, self.provider)
            self.review_hourly_segment(order, event.next_segment_id, incoming)

            self.login(incoming)
            ready = self.ok(self.client.get(self.early_url(order)))
            self.assertEqual((ready['actual_seconds'], ready['billable_seconds'],
                              ready['ready_refund_amount'], ready['can_apply_refund']), (2100, 1800, returned, True))
            with transaction.atomic():
                SharedHourlyCouponPayment.objects.filter(payment=payment).update(signed_terms='bad-signature')
                self.assertEqual(self.refund_by_http(order, incoming).status_code, 409)
                self.assertFalse(order.refund_records.exists())
                self.assertFalse(IdempotencyKey.objects.filter(request_id='dual-seat-refund').exists())
                transaction.set_rollback(True)
            receipt = self.ok(self.refund_by_http(order, incoming))
            self.assertEqual(self.ok(self.refund_by_http(order, incoming)), receipt)
            self.assertEqual(self.refund_by_http(order, incoming, 'another-coupon-refund').status_code, 409)

        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), ('IN_SERVICE', 'PARTIALLY_REFUNDED'))
        self.assertIsNone(order.work_stints.get(account=self.other_account).completed_at)
        self.assertFalse(order.platform_service_fees.exists())
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                         [('PAY', -paid), ('REFUND', returned)])
        refund = order.refund_records.get()
        self.assertEqual((refund.pk, refund.customer_transaction.wallet_id), (receipt['refund_id'], payment.wallet_id))
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual((source.refunded_amount, source.allocation.refunded_amount, source.allocation.lot.remaining),
                         (returned, returned, balance))
        voucher = order.used_coupons.get()
        self.assertEqual(voucher.status, 'USED')
        self.assertEqual(refund.benefit_effects['order_coupon_results'][0]['outcome'], 'NOT_RETURNED')
        proof = refund.benefit_effects[PROOF]
        self.assertEqual(proof['shared_coupon']['threshold'], 2000)
        self.assertEqual([(row['original'], row['paid']) for row in proof['shared_coupon']['seats']],
                         [(1000, seat_paid), (1000, seat_paid)])
        self.assertEqual(dict(proof['deductions']),
                         {event.previous_segment_id: deductions[0], event.next_segment_id: deductions[1]})
        self.assertEqual(proof['rounding_to_store'], 10)

        self.submit_completion(order, self.other, order.in_service_at + timedelta(hours=1))
        order.refresh_from_db()
        reviewed_at = order.completed_at + timedelta(seconds=1)
        with flow.settlement_time(reviewed_at):
            self.review_hourly_segment(order, other.pk, self.other)
        due = max(aftersale_deadline(order), reviewed_at + timedelta(hours=order.service_freeze_hours))
        with store_context(self.store), flow.settlement_time(due):
            process_order(order.pk)
            order.refresh_from_db()
            fee = order.platform_service_fees.get()
            self.assertEqual((fee.status, fee.payment_id, fee.original_coin_hundredths,
                              fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                             ('ACCRUED', payment.pk, 20000, original_net, fee_amount), fee.review_reason)
            self.assertEqual(fee_after_refunds(fee), (fee_amount, None))
            for record, changes in (
                (SharedHourlyCouponPayment.objects.filter(payment=payment), {'signed_terms': 'bad-signature'}),
                (Transaction.objects.filter(pk=refund.customer_transaction_id),
                 {'amount': returned - 10, 'balance_after': balance - 10}),
            ):
                with transaction.atomic():
                    record.update(**changes)
                    self.assertEqual(fee_after_refunds(fee), (None, 'REFUND_EVIDENCE_UNVERIFIED'))
                    transaction.set_rollback(True)
            self.assertEqual(fee_after_refunds(fee), (fee_amount, None))
        self.assertEqual(dict(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount')),
                         dict(zip((self.affected_account.pk, account.pk, self.other_account.pk), provider_incomes)))
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, paid - returned - sum(provider_incomes))
        return order, coupon, voucher.pk

    def test_transferred_paid_seat_plan_totals_time_once_and_preserves_the_other_seat(self):
        self.check_transferred_seat_return()

    def test_transferred_paid_seat_refund_matures_in_xinan(self):
        if 'store_b' not in self.databases:
            self.skipTest('需要登记的第二门店测试库')
        self.set_up_xinan()
        self.check_transferred_seat_return(late_signing=True)

    def set_up_xinan(self):
        Store.objects.update_or_create(slug='xinan', defaults={
            'name': '兴安', 'database_alias': 'store_b', 'status': Store.Status.ACTIVE,
            'initialized_at': timezone.now(),
        })
        self.enterContext(store_context(resolve_store('xinan', publish_snapshot=False)))
        self.client = APIClient(HTTP_HOST='xa.esports.club')
        self.set_up_hourly_fixtures()

    @override_settings(SEGMENT_STANDARD_TRANSFER_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, PRESTART_SCOPE_SNAPSHOT_ENABLED=True,
                       SEGMENT_REPORT_ENABLED=True, SEGMENT_SETTLEMENT_ENABLED=True)
    def check_transferred_seat_return(self, *, late_signing=False):
        from dataclasses import replace
        from django.test.utils import CaptureQueriesContext

        from console.payroll_models import PayrollEventBarrier
        from engagement.confirmation import aftersale_deadline, process_order
        from engagement.models import ClubOperationConfig
        from orders.dual_hourly_transfer_refund import PROOF
        from orders.dual_hourly_transfer_plan import Confirmation, plan_transferred_seat_completion
        from orders.models import OrderSegmentPersonSettlement, TransferredHourlyAgreement
        from orders.platform_service_fee_refunds import fee_after_refunds
        from orders.services import settle_order
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from wallet.models import IdempotencyKey, SystemConfig, WalletBookWriteGate
        from wallet.money import COIN_HUNDREDTHS, coin_amount_limit
        from wallet.settlement_clocks import ClockUnavailable

        self.store = current_store()
        mysql = transaction.get_connection().vendor == 'mysql'
        wallet_gate_supported = mysql and settings.ISOLATED_CONTROL_PLANE
        license_ = PlatformServiceFeeTests.authorize_store(self)
        ClubOperationConfig.objects.get_or_create(pk=1)
        order = self.paid_order()
        incoming, account, event, handover = self.transfer_hourly_seat(order, minutes=40, retained=8000, transferred=12000)
        url = f'/api/orders/orders/{order.pk}/'

        completion_at = handover + timedelta(minutes=30)
        other_completion_at = order.in_service_at + timedelta(hours=2)
        before_boundary = completion_at - timedelta(seconds=1)
        with flow.settlement_time(before_boundary):
            rejected = self.confirm_by_http(order, self.boss, 'original-boss', seconds=4200)
            self.assertEqual(rejected.status_code, 409, rejected.data)
            self.assertIn('超出目标席可核对时间', rejected.data['msg'])
            self.assertNotIn('errorCode', rejected.data)
            pending = self.confirm_by_http(order, incoming, 'original-c', seconds=1800)
            self.assertEqual(pending.status_code, 409, pending.data)
            self.assertNotIn('errorCode', pending.data)
            self.assertFalse(IdempotencyKey.objects.filter(account=account, request_id='original-c').exists())
            pending_read = self.ok(self.client.get(self.early_url(order)))
            self.assertEqual(pending_read['state'], 'AWAITING_CONFIRMATIONS')
            self.assertIsNone(pending_read['segment_confirmations'][1]['confirmation'])
            self.assertFalse(TransferredHourlyAgreement.objects.filter(order=order).exists())
            self.assertFalse(IdempotencyKey.objects.filter(account=self.boss_account, request_id='original-boss').exists())
            self.assertFalse(order.provider_completion_facts.filter(provider_account=account).exists())
            self.assertFalse(order.refund_records.exists())
            payment = order.transactions.get(tx_type='PAY')
            source = DefaultPaymentSource.objects.get(snapshot__order=order)
            self.assertEqual((payment.wallet.balance, source.refunded_amount), (60000, 0))
            self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -40000)])
        at = completion_at
        if late_signing:
            self.submit_completion(order, incoming, completion_at)
            at += timedelta(seconds=10)
            with flow.settlement_time(at), transaction.atomic():
                order.provider_completion_facts.filter(provider_account=account).update(completed_at=at + timedelta(seconds=1))
                rejected = self.confirm_by_http(order, incoming, 'bad-end', seconds=1800)
                self.assertEqual(rejected.status_code, 409, rejected.data)
                self.assertIn('本人结单凭证', rejected.data['msg'])
                self.assertFalse(IdempotencyKey.objects.filter(request_id='bad-end').exists())
                transaction.set_rollback(True)
            with transaction.atomic():
                self.submit_completion(order, self.other, other_completion_at)
                completed = Order.objects.get(pk=order.pk)
                with flow.settlement_time(aftersale_deadline(completed)):
                    rejected = self.confirm_by_http(order, self.boss, 'expired-boss', seconds=4200)
                    self.assertEqual(rejected.status_code, 409, rejected.data)
                    self.assertIn('售后期限', rejected.data['msg'])
                with flow.settlement_time(other_completion_at + timedelta(seconds=1)):
                    self.assertEqual(self.confirm_by_http(order, self.boss, 'completed-boss', seconds=4200).status_code, 201)
                transaction.set_rollback(True)
        boss = Confirmation(self.boss_account.pk, self.boss_account.business_cycle, 4200, at)
        signer_a = Confirmation(self.affected_account.pk, self.affected_account.business_cycle, 2400, at)
        signer_c = Confirmation(account.pk, account.business_cycle, 1800, at)
        old_id, new_id = event.previous_segment_id, event.next_segment_id
        confirmations = {old_id: signer_a, new_id: signer_c}

        def plan(boss_signature=boss, segment_signatures=confirmations, seat=1):
            return plan_transferred_seat_completion(order.pk, seat, boss=boss_signature,
                confirmations=segment_signatures, threshold_seconds=2700)

        with flow.settlement_time(at):
            with self.assertRaisesRegex(SettlementError, '各段陪玩'):
                plan(segment_signatures={old_id: signer_a})
            with self.assertRaisesRegex(SettlementError, '履约段本人'):
                plan(segment_signatures={old_id: signer_a, new_id: replace(signer_c, actor_id=self.other_account.pk)})
            with self.assertRaisesRegex(SettlementError, '超出履约段'):
                plan(segment_signatures={old_id: signer_a, new_id: replace(signer_c, actual_seconds=1801)})
            with self.assertRaisesRegex(SettlementError, '各履约段合计'):
                plan(boss_signature=replace(boss, actual_seconds=4199))
            with self.assertRaisesRegex(SettlementError, '原预约归属'):
                plan(seat=2)

            self.login(incoming)
            unconfirmed = self.ok(self.client.get(self.early_url(order)))
            self.assertEqual(unconfirmed['state'], 'AWAITING_CONFIRMATIONS')
            self.assertIsNone(unconfirmed['coin_units_per_coin'])
            self.assertEqual((unconfirmed['ready_refund_amount'], unconfirmed['can_apply_refund']), (None, False))
            self.assertEqual(self.confirm_by_http(order, self.other, 'other-seat', seconds=1800).status_code, 404)
            self.assertEqual(self.confirm_by_http(order, incoming, 'wrong-seat', seconds=1800, seat=2).status_code, 404)
            with patch('orders.dual_hourly_transfer_confirmation.sample', side_effect=ClockUnavailable):
                unknown = self.confirm_by_http(order, self.provider, 'original-a', seconds=2401)
            self.assertEqual(unknown.status_code, 409, unknown.data)
            self.assertNotIn('errorCode', unknown.data)
            outside = self.confirm_by_http(order, self.provider, 'original-a', seconds=2401)
            self.assertEqual(outside.status_code, 409, outside.data)
            self.assertEqual((outside.data['code'], outside.data['errorCode'], outside.data['data']),
                (409, 'EARLY_COMPLETION_DURATION_OUT_OF_RANGE', {'client_request_id': 'original-a'}))
            self.assertFalse(IdempotencyKey.objects.filter(account=self.affected_account, request_id='original-a').exists())
            self.assertEqual(self.ok(self.client.get(self.early_url(order)))['state'], 'AWAITING_CONFIRMATIONS')
            outside_c = self.confirm_by_http(order, incoming, 'outside-c', seconds=1801)
            self.assertEqual(outside_c.status_code, 409, outside_c.data)
            self.assertEqual(outside_c.data.get('errorCode'),
                             'EARLY_COMPLETION_DURATION_OUT_OF_RANGE' if late_signing else None)
            if late_signing:
                rejected = self.confirm_by_http(order, self.boss, 'outside-boss', seconds=4201)
                self.assertEqual(rejected.status_code, 409, rejected.data)
                self.assertIn('超出目标席可核对时间', rejected.data['msg'])
                self.assertEqual(rejected.data.get('errorCode'), 'EARLY_COMPLETION_DURATION_OUT_OF_RANGE')
                self.login(incoming)
                repeated_end = self.client.post(url + 'complete/', {'completion_image': flow.screenshot(),
                    'client_request_id': 'replace-incoming-completion'}, format='multipart')
                self.assertEqual(repeated_end.data['code'], 400, repeated_end.data)
            a = self.confirm_by_http(order, self.provider, 'original-a', seconds=2400)
            self.assertEqual(a.status_code, 201, a.data)
            occupied = self.confirm_by_http(order, self.provider, 'original-a', seconds=2401)
            self.assertEqual(occupied.status_code, 409, occupied.data)
            self.assertNotIn('errorCode', occupied.data)
            self.assertEqual(self.confirm_by_http(order, self.provider, 'original-a', seconds=2400).data, a.data)
            if late_signing:
                missing = self.refund_by_http(order, incoming, 'original-seat-refund')
                self.assertEqual(missing.status_code, 409, missing.data)
                self.assertIn('三方原时长确认', missing.data['msg'])
                self.assertFalse(IdempotencyKey.objects.filter(request_id='original-seat-refund').exists())
            boss_result = self.confirm_by_http(order, self.boss, 'original-boss', seconds=4200)
            self.assertEqual(boss_result.status_code, 201, boss_result.data)
            self.assertEqual(boss_result.data['data']['state'], 'AWAITING_OTHER_PARTY')
            self.assertEqual(parse_datetime(boss_result.data['data']['boss_confirmation']['confirmed_at']), at)
            self.assertEqual(IdempotencyKey.objects.filter(account=self.boss_account, request_id='original-boss').count(), 1)
            print(f'store={self.store.slug} order={order.order_no} original-boss=4200 '
                  f'at_4199={before_boundary.isoformat()} rejected=409 confirmation=0 receipt=0 refund=0 '
                  f'wallet=60000 original_principal_returned=0 retry_at={at.isoformat()} accepted=201', flush=True)
            SystemConfig.objects.update_or_create(key='order_hourly_completion_threshold', defaults={
                'value': '{"threshold_seconds": 500, "version": 1}',
            })
            self.assertEqual(self.confirm_by_http(order, incoming, 'original-c', seconds=1799).status_code, 409)
            self.assertFalse(IdempotencyKey.objects.filter(request_id='original-c').exists())
            c = self.confirm_transferred_seat_with_replay(order, incoming, account, at)
            self.assertEqual(c.status_code, 201, c.data)
            final = self.ok(self.client.get(self.early_url(order)))
            self.assertEqual(self.ok(self.client.get(self.early_url(order))), final)
            self.assertEqual(final, {**c.data['data'], 'ready_refund_amount': None, 'can_apply_refund': False})
            self.assertEqual((final['state'], final['actual_seconds'], final['billable_seconds'],
                              final['threshold_seconds'], final['threshold_version']),
                             ('CONFIRMED', 4200, 5400, 2700, 0))
            self.assertEqual([(row['segment_id'], row['confirmation']['actual_seconds'])
                              for row in final['segment_confirmations']], [(old_id, 2400), (new_id, 1800)])
            self.assertEqual(final['segment_confirmations'][1]['confirmation']['client_request_id'], 'original-c')
            self.assertNotIn('client_request_id', final['segment_confirmations'][0]['confirmation'])
            for user, key, seconds, response in (
                (self.provider, 'original-a', 2400, a),
                (self.boss, 'original-boss', 4200, boss_result),
                (incoming, 'original-c', 1800, c),
            ):
                retry = self.confirm_by_http(order, user, key, seconds=seconds)
                self.assertEqual((retry.status_code, retry.data), (201, response.data))
                read = self.ok(self.client.get(self.early_url(order)))
                if user == self.provider:
                    self.assertNotIn('ready_refund_amount', read)
                    self.assertNotIn('can_apply_refund', read)
                my_signature = read['boss_confirmation'] if user == self.boss else next(
                    entry['confirmation'] for entry in read['segment_confirmations']
                    if 'client_request_id' in entry['confirmation'])
                self.assertEqual(my_signature['client_request_id'], key)
                self.assertEqual(self.confirm_by_http(order, user, key, seconds=seconds - 1).status_code, 409)
            agreement = TransferredHourlyAgreement.objects.get(order=order)
            signed = {row.segment_id: Confirmation(row.actor_id, row.business_cycle, row.actual_seconds,
                                                    row.confirmed_at) for row in agreement.confirmations.all()}
            candidate = plan_transferred_seat_completion(
                order.pk, seat_number=1, boss=signed.pop(None), confirmations=signed,
                threshold_seconds=agreement.threshold_seconds)

        payment = order.transactions.get(tx_type='PAY')
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual((candidate.payment_id, candidate.source_id), (payment.pk, source.pk))
        self.assertEqual((candidate.actual_seconds, candidate.billable_seconds, candidate.refund_amount),
                         (4200, 5400, 5000))
        self.assertEqual(candidate.provider_deductions, {old_id: 1600, new_id: 2400})
        self.assertEqual(candidate.rounding_to_store, 0)
        self.assertEqual({row.account_id: row.income for row in candidate.settlement.persons},
                         {self.affected_account.pk: 4800, account.pk: 7200, self.other_account.pk: 16000})
        self.assertEqual((candidate.settlement.deal_amount, candidate.settlement.store_income), (40000, 7000))
        self.assertEqual((payment.balance_after, payment.wallet.balance, source.refunded_amount), (60000, 60000, 0))
        if not late_signing:
            self.submit_completion(order, incoming, at + timedelta(seconds=1))
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), (Order.Status.IN_SERVICE, Order.PaymentStatus.PAID))
        self.assertFalse(order.provider_completion_facts.filter(provider_account=self.other_account).exists())
        self.assertTrue(order.provider_completion_facts.filter(provider_account=account, segment_id=new_id).exists())
        self.login(incoming)
        with flow.settlement_time(at + timedelta(seconds=2)):
            self.assertEqual(self.ok(self.client.get(self.early_url(order))), final)

        # Exercise the actual review and refund routes with the signed order.
        other_id = event.previous_segment.attribution.segments.get(provider_account=self.other_account).pk

        at += timedelta(seconds=3)
        with flow.settlement_time(at):
            reviews = [self.review_hourly_segment(order, old_id, self.provider)]
            pre_completion = self.refund_by_http(order, incoming, 'original-seat-refund')
            self.assertEqual(pre_completion.status_code, 409, pre_completion.data)
            self.assertFalse(order.refund_records.exists())
        due_at = other_completion_at + timedelta(seconds=4, hours=max(order.service_freeze_hours, order.service_aftersale_hours))
        with flow.settlement_time(at + timedelta(seconds=2)):
            self.assertEqual(self.refund_by_http(order, incoming, 'original-seat-refund').status_code, 409)
            reviews.append(self.review_hourly_segment(order, new_id, incoming))
            receipts = IdempotencyKey.objects.count()
            conditions = (
                (incoming, 5000, True),
                (self.boss, 5000, False),
            )
            for user, amount, can_apply in conditions:
                self.login(user)
                with CaptureQueriesContext(transaction.get_connection()) as reads:
                    result = self.ok(self.client.get(self.early_url(order)))
                self.assertEqual((result['state'], result['ready_refund_amount'], result['can_apply_refund'],
                                  result['coin_units_per_coin']), ('CONFIRMED', amount, can_apply, 10))
                for query in reads.captured_queries:
                    sql = query['sql'].upper().lstrip()
                    self.assertFalse(sql.startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'REPLACE ')), sql)
                    if 'FOR UPDATE' in sql or 'LOCK IN SHARE MODE' in sql:
                        self.assertIn('ORDERS_ORDER', sql)
                        self.assertNotIn('ORDERS_ORDERFINANCIALLOCK', sql)
                        self.assertNotIn('WALLET_WALLET', sql)
            self.assertEqual(IdempotencyKey.objects.count(), receipts)
            self.assertFalse(order.refund_records.exists())
            self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -40000)])
            for user in (self.provider, self.other):
                self.login(user)
                response = self.client.get(self.early_url(order))
                if user == self.provider:
                    result = self.ok(response)
                    self.assertNotIn('ready_refund_amount', result)
                    self.assertNotIn('can_apply_refund', result)
                else:
                    self.assertEqual(response.status_code, 404, response.data)
            self.login(incoming)
            gate = WalletBookWriteGate.objects
            gate.update_or_create(pk=1, defaults={'paused': False, 'pause_request_id': ''})
            barrier = PayrollEventBarrier.objects
            barrier.get_or_create(pk=1)
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True), transaction.atomic():
                self.assertTrue(gate.filter(pk=1, paused=False, pause_request_id='').exists())
                seen = self.ok(self.client.get(self.early_url(order)))
                if wallet_gate_supported:
                    self.assertEqual((seen['ready_refund_amount'], seen['can_apply_refund']), (5000, True))
                else:
                    self.assertEqual((seen['ready_refund_amount'], seen['can_apply_refund']), (None, False))
                    unavailable = self.refund_by_http(order, incoming, 'original-seat-refund')
                    self.assertEqual((unavailable.status_code, unavailable.data.get('errorCode')),
                                     (503, 'WALLET_BOOK_GATE_UNAVAILABLE'))
                gate.filter(pk=1).update(paused=True, pause_request_id='sa08-test-wallet-book-pause')
                self.assertTrue(gate.filter(pk=1, paused=True, pause_request_id='sa08-test-wallet-book-pause').exists())
                seen = self.ok(self.client.get(self.early_url(order)))
                self.assertEqual((seen['ready_refund_amount'], seen['can_apply_refund']), (None, False))
                if wallet_gate_supported:
                    paused = self.refund_by_http(order, incoming, 'original-seat-refund')
                    self.assertEqual((paused.status_code, paused.data.get('errorCode')),
                                     (503, 'WALLET_BOOK_WRITE_PAUSED'))
                transaction.set_rollback(True)
            self.assertTrue(gate.filter(pk=1, paused=False).exists())
            with override_settings(PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True), transaction.atomic():
                self.assertTrue(barrier.filter(pk=1).exists())
                seen = self.ok(self.client.get(self.early_url(order)))
                self.assertEqual((seen['ready_refund_amount'], seen['can_apply_refund']),
                                 (5000, True) if mysql else (None, False))
                barrier.filter(pk=1).delete()
                self.assertFalse(barrier.filter(pk=1).exists())
                seen = self.ok(self.client.get(self.early_url(order)))
                self.assertEqual((seen['ready_refund_amount'], seen['can_apply_refund']), (None, False))
                transaction.set_rollback(True)
            self.assertTrue(barrier.filter(pk=1).exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id='original-seat-refund').exists())
            with patch('orders.dual_hourly_transfer_confirmation.sample', side_effect=ClockUnavailable):
                unknown = self.ok(self.client.get(self.early_url(order)))
                self.assertEqual((unknown['state'], unknown['ready_refund_amount'], unknown['can_apply_refund']),
                                 ('CONFIRMED', None, False))
            with transaction.atomic():
                Wallet.objects.filter(pk=payment.wallet_id).update(coin_units_per_coin=COIN_HUNDREDTHS)
                wrong_unit = self.ok(self.client.get(self.early_url(order)))
                self.assertEqual((wrong_unit['ready_refund_amount'], wrong_unit['can_apply_refund']), (None, False))
                transaction.set_rollback(True)
            with transaction.atomic():
                Wallet.objects.filter(pk=payment.wallet_id).update(balance=coin_amount_limit(10))
                no_capacity = self.ok(self.client.get(self.early_url(order)))
                self.assertEqual((no_capacity['ready_refund_amount'], no_capacity['can_apply_refund']), (None, False))
                self.assertEqual(self.refund_by_http(order, incoming, 'original-seat-refund').status_code, 409)
                transaction.set_rollback(True)
            print(f'store={self.store.slug} order={order.order_no} state=CONFIRMED C=5000:true boss=5000:false '
                  f'A=omitted B=404 mysql={mysql} wallet_gate_supported={wallet_gate_supported} '
                  'blocked_gate=null:false before_post_refunds=0 unit=10', flush=True)
        with transaction.atomic():
            self.submit_completion(order, self.other, other_completion_at)
            with flow.settlement_time(other_completion_at + timedelta(seconds=1)):
                self.review_hourly_segment(order, other_id, self.other)
            with flow.settlement_time(due_at):
                # After the deadline, consensus still blocks the original gross plan.
                self.assertEqual(settle_order(Order.objects.select_for_update().get(pk=order.pk)), [])
                expired = self.refund_by_http(order, incoming, 'original-seat-refund')
                self.assertEqual(expired.status_code, 409, expired.data)
                self.assertIn('售后期限', expired.data['msg'])
                self.assertFalse(order.refund_records.exists())
                self.assertFalse(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME']).exists())
            transaction.set_rollback(True)

        with flow.settlement_time(at + timedelta(seconds=3)), transaction.atomic():
            order.provider_completion_facts.filter(segment_id=new_id).update(evidence='')
            rejected = self.refund_by_http(order, incoming, 'original-seat-refund')
            self.assertEqual(rejected.status_code, 409, rejected.data)
            self.assertIn('本人结单凭证', rejected.data['msg'])
            self.assertFalse(order.refund_records.exists())
            transaction.set_rollback(True)
        with flow.settlement_time(at + timedelta(seconds=4)), transaction.atomic():
            agreement.confirmations.filter(segment_id=new_id).update(actual_seconds=1799)
            self.assertEqual(self.refund_by_http(order, incoming, 'original-seat-refund').status_code, 409)
            self.assertFalse(order.refund_records.exists())
            transaction.set_rollback(True)
        with flow.settlement_time(at + timedelta(seconds=4)), transaction.atomic():
            order.transfer_limit_seats.filter(current_account=account).update(current_account=self.affected_account)
            self.assertEqual(self.refund_by_http(order, incoming, 'original-seat-refund').status_code, 409)
            self.assertFalse(order.refund_records.exists())
            transaction.set_rollback(True)
        other_assignment = order.providers.get(provider_account=self.other_account)
        with flow.settlement_time(at + timedelta(seconds=5)), override_settings(
            WALLET_BOOK_WRITE_GATE_ENABLED=wallet_gate_supported, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=mysql,
        ):
            self.assertEqual(self.refund_by_http(order, self.provider, 'outgoing-refund').status_code, 403)
            self.assertEqual(self.refund_by_http(order, self.other, 'other-refund').status_code, 403)
            self.assertEqual(self.refund_by_http(order, incoming, 'wrong-seat-refund', seat=2).status_code, 403)
            first = self.ok(self.refund_by_http(order, incoming, 'original-seat-refund'))
            confirmed_refund = self.ok(self.client.get(self.early_url(order)))
            self.assertEqual((confirmed_refund['state'], confirmed_refund['refund_id']), ('APPLIED', first['refund_id']))
            self.assertEqual((confirmed_refund['ready_refund_amount'], confirmed_refund['can_apply_refund'],
                              confirmed_refund['refund_amount']), (None, False, 5000))
            with override_settings(EARLY_COMPLETION_HOURS_ENABLED=False, ORDER_PLATFORM_SERVICE_FEE_ENABLED=False):
                self.assertEqual(self.ok(self.refund_by_http(order, incoming, 'original-seat-refund')), first)
                self.assertEqual(self.refund_by_http(order, incoming, 'another-refund').status_code, 409)
                self.assertEqual(self.confirm_by_http(order, incoming, 'original-c', seconds=1800).data, c.data)
            self.assertEqual((first['state'], first['refund_amount'], first['coin_units_per_coin']), ('APPLIED', 5000, 10))
            refund = order.refund_records.get(pk=first['refund_id'])
            self.assertEqual(refund.benefit_effects[PROOF]['deductions'], [[old_id, 1600], [new_id, 2400]])
            credit = refund.customer_transaction
            self.assertEqual((credit.wallet_id, credit.amount, credit.balance_before, credit.balance_after),
                             (payment.wallet_id, 5000, 60000, 65000))
            order.refresh_from_db()
            return_phase = f'{order.status}/{order.payment_status}'
            self.assertEqual((order.status, order.payment_status, order.completed_at),
                             (Order.Status.IN_SERVICE, Order.PaymentStatus.PARTIALLY_REFUNDED, None))
            self.assertFalse(order.provider_completion_facts.filter(provider_account=self.other_account).exists())
            self.assertFalse(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME']).exists())
            after = order.providers.get(pk=other_assignment.pk)
            self.assertEqual((after.provider_account_id, after.settlement_base, after.provider_income, after.released_at),
                (other_assignment.provider_account_id, other_assignment.settlement_base, other_assignment.provider_income, None))
            self.login(self.other)
            self.ok(self.client.post(url + 'segment-report/', {'segment_id': other_id,
                'action': 'open', 'client_request_id': 'other-open-before-completion'}, format='json'))
            waiting = self.client.post(url + 'segment-report/', {'segment_id': other_id, 'action': 'submit',
                'version': 0, 'client_request_id': 'other-submit-before-completion'}, format='json')
            self.assertEqual(waiting.data['msg'], '本次履约结束后才能提交报单')
        self.submit_completion(order, self.other, other_completion_at)
        order.refresh_from_db()
        self.assertEqual((order.status, order.completed_at), (Order.Status.COMPLETED, other_completion_at))
        with flow.settlement_time(other_completion_at + timedelta(seconds=1)):
            reviews.append(self.review_hourly_segment(order, other_id, self.other))
            summary = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/segment-settlement-plan/'))
            self.assertEqual({row['account_id']: row['income'] for row in summary['persons']},
                             {self.affected_account.pk: 4800, account.pk: 7200, self.other_account.pk: 16000})
            self.assertEqual(summary['store_income'], 7000)

        if 'store_b' in self.databases:
            from club_accounts.tokens import issue_account_tokens

            other_slug = 'xinan' if self.store.slug == 'shenglang' else 'shenglang'
            other_alias = 'store_b' if other_slug == 'xinan' else DualHourlyStoreIsolationTest.first_alias
            other_host = 'xa.esports.club' if other_slug == 'xinan' else 'sl.esports.club'
            other_store, _, _ = DualHourlyStoreIsolationTest.store_order(other_slug, other_alias, order_id=order.pk)
            crossed = APIClient(HTTP_HOST=other_host,
                HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
            endpoint = self.early_url(order)
            statuses = (crossed.get(endpoint).status_code, crossed.post(endpoint, {
                'actual_seconds': 1800, 'client_request_id': 'original-c',
            }, format='json').status_code, crossed.post(endpoint + 'refund/', {
                'client_request_id': 'original-seat-refund',
            }, format='json').status_code)
            self.assertEqual(statuses, (401, 401, 401))
            with store_context(other_store):
                collision = Order.objects.get(pk=order.pk)
                self.assertEqual(collision.order_no, f'{other_slug}-isolation')
                self.assertFalse(TransferredHourlyAgreement.objects.filter(order=collision).exists())
                self.assertFalse(collision.refund_records.exists())
                self.assertFalse(IdempotencyKey.objects.filter(request_id__in=['original-c', 'original-seat-refund']).exists())
            print(f'cross_store={self.store.slug}->{other_slug} same_order_id={order.pk} statuses={statuses} '
                  'other_store_confirmations=0 other_store_refunds=0 other_store_receipts=0', flush=True)

        with flow.settlement_time(other_completion_at + timedelta(seconds=2)), transaction.atomic():
            pending = settle_order(Order.objects.select_for_update().get(pk=order.pk))
            self.assertEqual(pending, [])
        self.assertFalse(order.platform_service_fees.exists())
        self.assertFalse(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME']).exists())
        with flow.settlement_time(due_at), transaction.atomic():
            DefaultPaymentSource.objects.filter(pk=source.pk).update(refunded_amount=0)
            with self.assertRaisesRegex(SettlementError, '原双陪预约付款来源待核对'):
                process_order(order.pk)
            self.assertFalse(order.transactions.filter(tx_type__in=['INCOME', 'SHOP_INCOME']).exists())
            transaction.set_rollback(True)
        with flow.settlement_time(due_at):
            process_order(order.pk)
            order.refresh_from_db()
            self.assertIsNotNone(order.settled_at)
            process_order(order.pk)
            self.assertEqual(self.ok(self.refund_by_http(order, incoming, 'original-seat-refund')), first)
            self.assertEqual(self.confirm_by_http(order, self.boss, 'original-boss', seconds=4200).data, boss_result.data)
            fee = order.platform_service_fees.get()
            self.assertEqual((fee.payment_id, fee.license_reference, fee.original_coin_hundredths,
                              fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                             (payment.pk, str(license_.pk), 400000, 350000, 3500), fee.review_reason)
            self.assertEqual(fee_after_refunds(fee), (3500, None))
            with transaction.atomic():
                OrderSegmentPersonSettlement.objects.filter(manifest__order=order, account=account).update(amount=9600)
                self.assertEqual(fee_after_refunds(fee), (None, 'REFUND_EVIDENCE_UNVERIFIED'))
                transaction.set_rollback(True)
        credits = dict(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount'))
        self.assertEqual(credits, {self.affected_account.pk: 4800, account.pk: 7200, self.other_account.pk: 16000})
        shop = order.transactions.get(tx_type='SHOP_INCOME')
        self.assertEqual(shop.amount, 7000)
        self.assertEqual(refund.amount + sum(credits.values()) + shop.amount, -payment.amount)

        source.refresh_from_db()
        payment.wallet.refresh_from_db()
        self.assertEqual((payment.wallet.balance, source.refunded_amount), (65000, 5000))
        self.assertEqual((source.allocation.refunded_amount, source.allocation.lot.remaining), (5000, 65000))
        self.assertEqual(order.refund_records.count(), 1)
        self.assertEqual(IdempotencyKey.objects.filter(request_id='original-seat-refund').count(), 1)
        print(f'store={self.store.slug} order={order.order_no} payment={payment.pk} source={source.pk} '
              f'seat=1 agreement={agreement.pk} original_request=dual-hourly-payment '
              f'A={old_id}:2400:original-a C={new_id}:1800:original-c boss=4200:original-boss '
              f'billable={final["billable_seconds"]} original_replay=201 rejected_changes=409 '
              f'other_seat_write=404 other_seat_completed=True order_status={order.status}/{order.payment_status} '
              f'refund_phase={return_phase} actual_c_end={order.provider_completion_facts.get(segment_id=new_id).completed_at} '
              f'boss_signed_at={boss_result.data["data"]["boss_confirmation"]["confirmed_at"]} other_ended_at={order.completed_at} '
              f'reviews={[response.data for response in reviews]} original-seat-refund={first!r} '
              f'source_refunded={source.refunded_amount} balance={payment.wallet.balance} '
              f'credits={credits} shop={shop.amount} fee={fee.fee_coin_hundredths}', flush=True)
        print(f'A_accept={a.data!r}\nboss_accept={boss_result.data!r}\nC_accept_and_read={c.data!r}', flush=True)

    def confirm_transferred_seat_with_replay(self, order, incoming, account, at):
        observer = transaction.get_connection()
        if observer.vendor != 'mysql':
            return self.confirm_by_http(order, incoming, 'original-c', seconds=1800)

        from concurrent.futures import ThreadPoolExecutor
        from time import monotonic, sleep

        from django.db import connections
        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql

        require_disposable_mysql(observer)
        endpoint = self.early_url(order)
        token = issue_account_tokens(account)[0]
        host = self.client.defaults.get('HTTP_HOST', 'testserver')

        def replay():
            try:
                client = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)
                return client.post(endpoint, {'actual_seconds': 1800, 'client_request_id': 'original-c'}, format='json')
            finally:
                connections.close_all()

        # The writer uses the fixture clock. The waiting request replays the
        # first signed response from the original confirmation timestamp.
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Order.objects.select_for_update().get(pk=order.pk)
                waiting = pool.submit(replay)
                deadline = monotonic() + 8
                while monotonic() < deadline and not waiting.done():
                    if mysql_locking_sessions(observer, Order._meta.db_table, row_id=order.pk):
                        break
                    sleep(0.02)
                else:
                    self.fail('第二个签认请求没有等待同一笔订单的行锁')
                first = self.confirm_by_http(order, incoming, 'original-c', seconds=1800)
            second = waiting.result(timeout=15)
        self.assertEqual((first.status_code, second.status_code, second.data), (201, 201, first.data))
        self.assertEqual(IdempotencyKey.objects.filter(account=account, request_id='original-c').count(), 1)
        self.assertEqual(order.transferred_hourly_agreement.confirmations.filter(actor=account).count(), 1)
        print(f'store={self.store.slug} order={order.order_no} at={at.isoformat()} '
              f'original-c first=201 concurrent_replay=201 receipts=1 confirmations=1', flush=True)
        return first

    def confirm_by_http(self, order, user, key, *, seconds=3900, seat=1, **headers):
        self.login(user)
        return self.client.post(self.early_url(order, seat), {
            'actual_seconds': seconds, 'client_request_id': key,
        }, format='json', **headers)

    def refund_by_http(self, order, user, key='dual-seat-refund', *, seat=1, **headers):
        self.login(user)
        return self.client.post(self.early_url(order, seat) + 'refund/', {
            'client_request_id': key,
        }, format='json', **headers)

    def shared_coupon_order(self, *, threshold=2000, face=400, room=False, attribution=True):
        from coupons.models import Coupon
        from engagement.models import ClubOperationConfig

        self.enterContext(override_settings(DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True,
                                            BOSS_FUNDING_SELECTION_ENABLED=False, ORIGINAL_ATTRIBUTION_ENABLED=attribution))
        ClubOperationConfig.objects.get_or_create(pk=1)
        self.service.price, self.service.room_enabled = 1000, room
        self.service.save(update_fields=['price', 'room_enabled'])
        coupon = Coupon.objects.create(name='双席小时满减', discount_type='THRESHOLD', threshold=threshold,
                                       amount=face, service_ids=[self.service.pk])
        return self.paid_order(booked_hours=1, coupon=coupon), coupon

    def confirm_coupon_seat(self, order, *, seconds=2100, seat=1):
        provider = self.provider if seat == 1 else self.other
        with flow.settlement_time(order.in_service_at + timedelta(seconds=seconds + 1)):
            boss = self.confirm_by_http(order, self.boss, 'coupon-boss', seconds=seconds, seat=seat)
            self.assertEqual(boss.status_code, 201, boss.data)
            confirmed = self.confirm_by_http(order, provider, 'coupon-provider', seconds=seconds, seat=seat)
            self.assertEqual(confirmed.status_code, 201, confirmed.data)
            self.assertEqual(confirmed.data['data']['state'], 'READY')
            self.assertEqual(self.confirm_by_http(order, self.boss, 'coupon-boss', seconds=seconds, seat=seat).data,
                             boss.data)
            return confirmed.data['data']['ready_refund_amount']

    @override_settings(PLATFORM_IDENTITY_ENABLED=True)
    def test_shared_threshold_coupon_refunds_only_confirmed_seat(self):
        from engagement.confirmation import aftersale_deadline, process_order
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests

        self.store = resolve_store()
        PlatformServiceFeeTests.authorize_store(self)
        order, coupon = self.shared_coupon_order()
        payment = order.transactions.get(tx_type='PAY')
        self.assertEqual((payment.amount, payment.coin_units_per_coin), (-1600, 10))
        # The changed template would qualify at the retained gross of 150 coins.
        coupon.threshold = 1500
        coupon.save(update_fields=['threshold'])
        self.assertEqual(self.confirm_coupon_seat(order), 300)
        finished_at = order.in_service_at + timedelta(minutes=35, seconds=2)
        self.submit_completion(order, self.provider, finished_at)
        with flow.settlement_time(finished_at + timedelta(seconds=1)):
            response = self.ok(self.refund_by_http(order, self.provider))
            self.assertEqual(self.ok(self.refund_by_http(order, self.provider)), response)
            self.assertEqual(self.refund_by_http(order, self.provider, 'another-refund').status_code, 409)
            self.assertEqual(self.ok(self.client.get(self.early_url(order)))['refund_amount'], 300)
            self.assertEqual(self.confirm_by_http(order, self.boss, 'coupon-boss', seconds=2099).status_code, 409)
        order.refresh_from_db()
        refund = order.refund_records.get()
        self.assertEqual((refund.pk, refund.amount, refund.customer_transaction.wallet_id),
                         (response['refund_id'], 300, payment.wallet_id))
        self.assertEqual((order.status, order.payment_status, order.amount), ('IN_SERVICE', 'PARTIALLY_REFUNDED', 1600))
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                         [('PAY', -1600), ('REFUND', 300)])
        self.assertEqual(payment.wallet.balance, 98700)
        source = DefaultPaymentSource.objects.get(snapshot__order=order)
        self.assertEqual((source.refunded_amount, source.allocation.refunded_amount, source.allocation.lot.remaining),
                         (300, 300, 98700))
        self.assertEqual(order.used_coupons.get().status, 'USED')
        self.assertEqual(refund.benefit_effects['order_coupon_results'][0]['outcome'], 'NOT_RETURNED')
        self.assertIsNone(order.work_stints.get(account=self.other_account).completed_at)
        other = order.providers.get(provider_account=self.other_account)
        self.assertEqual((other.settlement_base, other.provider_income, other.settled_at), (800, 640, None))
        self.assertEqual(order.provider_reports.get(provider=self.other).amount, 800)
        self.assertFalse(order.platform_service_fees.exists())

        self.submit_completion(order, self.other, order.in_service_at + timedelta(hours=1))
        order.refresh_from_db()
        self.assertEqual(order.status, 'COMPLETED')
        for user in (self.provider, self.other):
            report = order.provider_reports.get(provider=user)
            self.approve_original_report(report, user, order.completed_at + timedelta(minutes=1))
        due = max(aftersale_deadline(order), report.submitted_at + timedelta(hours=order.service_freeze_hours))
        with store_context(self.store), flow.settlement_time(due):
            process_order(order.pk)
        self.assertEqual(dict(order.transactions.filter(tx_type='INCOME').values_list('wallet__account_id', 'amount')),
                         {self.affected_account.pk: 400, self.other_account.pk: 640})
        self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').amount, 260)
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.status, fee.payment_id, fee.original_coin_hundredths,
                          fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                         ('ACCRUED', payment.pk, 20000, 17000, 170), fee.review_reason)

    def test_shared_coupon_rechecks_inclusive_threshold_and_duration_on_seat_two(self):
        order, _ = self.shared_coupon_order(threshold=1500, attribution=False)
        self.assertFalse(hasattr(order, 'original_attribution'))
        with flow.settlement_time(order.in_service_at + timedelta(minutes=46)):
            denied = self.confirm_by_http(order, self.boss, 'full-hour', seconds=2700, seat=2)
            self.assertEqual(denied.status_code, 409, denied.data)
            self.assertFalse(order.dual_hourly_agreements.exists())
        self.assertEqual(self.confirm_coupon_seat(order, seconds=2699, seat=2), 500)

    @override_settings(ROOM_COMPLETION_REVIEW_ENABLED=True, ROOM_BOSS_CONFIRMATION_ENABLED=True)
    def test_shared_coupon_room_keeps_prorated_discount_and_waits_for_refund_if_both_finished(self):
        order, _ = self.shared_coupon_order(face=1200, room=True)
        self.assertEqual(self.confirm_coupon_seat(order), 200)
        at = order.in_service_at + timedelta(hours=1)
        self.submit_completion(order, self.other, at)
        self.submit_completion(order, self.provider, at + timedelta(seconds=1))
        room = f'/api/orders/orders/{order.pk}/room/'
        with flow.settlement_time(at + timedelta(seconds=2)):
            before_refund = self.client.post(room + 'completion-requests/', {
                'description': '两席已结单', 'client_request_id': 'before-refund',
            }, format='json')
            self.assertEqual(before_refund.status_code, 409, before_refund.data)
            self.assertEqual(self.ok(self.refund_by_http(order, self.provider))['refund_amount'], 200)
            self.assertEqual(self.ok(self.client.get(room))['order_status'], 'IN_SERVICE')
        self.assertFalse(order.status_logs.filter(action='COMPLETE').exists())

    def test_shared_coupon_missing_or_inconsistent_payment_evidence_stays_pending(self):
        from coupons.models import SharedHourlyCouponPayment

        order, _ = self.shared_coupon_order()
        saved = SharedHourlyCouponPayment.objects.get(payment__order=order)
        at = order.in_service_at + timedelta(minutes=36)
        with flow.settlement_time(at), transaction.atomic():
            saved.delete()
            self.login(self.boss)
            self.assertEqual(self.client.get(self.early_url(order)).status_code, 409)
            denied = self.confirm_by_http(order, self.boss, 'missing-original-coupon', seconds=2100)
            self.assertEqual(denied.status_code, 409, denied.data)
            self.assertFalse(order.dual_hourly_agreements.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id='missing-original-coupon').exists())
            transaction.set_rollback(True)
        self.assertEqual(self.confirm_coupon_seat(order), 300)
        self.submit_completion(order, self.provider, at)
        with flow.settlement_time(at + timedelta(seconds=1)), transaction.atomic():
            order.providers.filter(provider=self.provider).update(settlement_base=790, provider_income=632)
            order.providers.filter(provider=self.other).update(settlement_base=810, provider_income=648)
            self.assertEqual(self.refund_by_http(order, self.provider).status_code, 409)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id='dual-seat-refund').exists())
            self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, 98400)
            transaction.set_rollback(True)

    @override_settings(ROOM_COMPLETION_REVIEW_ENABLED=True, ROOM_BOSS_CONFIRMATION_ENABLED=True)
    def test_shared_coupon_room_waits_for_other_seat_and_original_refund(self):
        from orders.tests.factories import make_console_user

        order, _ = self.shared_coupon_order(room=True)
        room = f'/api/orders/orders/{order.pk}/room/'
        requests = room + 'completion-requests/'
        data = {'description': '两席均已提交结单截图', 'client_request_id': 'room-complete'}
        self.assertEqual(self.confirm_coupon_seat(order), 300)
        at = order.in_service_at + timedelta(minutes=36)
        self.submit_completion(order, self.provider, at)
        with flow.settlement_time(at + timedelta(seconds=1)):
            self.ok(self.refund_by_http(order, self.provider))
            self.assertEqual(self.client.post(requests, data, format='json').status_code, 409)
            detail = f'/api/orders/orders/{order.pk}/'
            self.assertNotIn('COMPLETE', self.ok(self.client.get(detail))['allowed_actions'])
            self.login(self.other)
            self.assertEqual(self.ok(self.client.get(room))['order_status'], 'IN_SERVICE')
            continuing = self.ok(self.client.get(detail))
            self.assertEqual(continuing['status'], 'IN_SERVICE')
            self.assertIn('COMPLETE', continuing['allowed_actions'])
        later = order.in_service_at + timedelta(hours=1)
        self.submit_completion(order, self.other, later)
        with flow.settlement_time(later + timedelta(seconds=2)):
            self.assertEqual(self.ok(self.client.get(room))['order_status'], 'IN_SERVICE')
            self.assertNotIn('COMPLETE', self.ok(self.client.get(detail))['allowed_actions'])
            replaced = self.client.post(detail + 'complete/', {'completion_image': flow.screenshot(),
                                        'client_request_id': 'replace-after-completion'}, format='multipart')
            self.assertNotEqual(replaced.data['code'], 0, replaced.data)
            request_id = self.ok(self.client.post(requests, data, format='json'))['id']
            reviewer = make_console_user(['order:view', 'support:edit'])
            self.accounts[reviewer.pk] = get_or_create_account_for_legacy_user(reviewer)
            reviewer.admin_membership.account = self.accounts[reviewer.pk]
            reviewer.admin_membership.save(update_fields=['account'])
            self.login(reviewer)
            self.ok(self.client.post(f'/api/admin/room-completion-requests/{request_id}/review/', {
                'decision': 'VERIFIED', 'note': '两席凭证已核对', 'client_request_id': 'room-reviewed',
            }, format='json'))
            self.login(self.boss)
            self.ok(self.client.post(f'{requests}{request_id}/confirm/', {'client_request_id': 'boss-room'},
                                     format='json'))
            self.assertEqual(self.ok(self.client.get(room))['order_status'], 'COMPLETED')
            self.assertEqual(self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))['status'], 'COMPLETED')
        self.assertEqual(order.status_logs.filter(action='COMPLETE').count(), 1)
        self.assertEqual(order.refund_records.count(), 1)

    @skipUnless(settings.DATABASES['default']['ENGINE'] == 'django.db.backends.mysql', '需要 MySQL 核对退款行锁')
    def test_shared_coupon_concurrent_original_refund_request_recovers_one_credit(self):
        from concurrent.futures import ThreadPoolExecutor
        from time import monotonic, sleep

        from django.db import connections
        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_locking_sessions, require_disposable_mysql

        observer = transaction.get_connection()
        require_disposable_mysql(observer)
        order, _ = self.shared_coupon_order()
        self.assertEqual(self.confirm_coupon_seat(order), 300)
        at = order.in_service_at + timedelta(minutes=36)
        self.submit_completion(order, self.provider, at)
        endpoint = self.early_url(order) + 'refund/'

        def replay(token):
            try:
                client = APIClient(**self.client.defaults)
                client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                return client.post(endpoint, {'client_request_id': 'dual-seat-refund'}, format='json')
            finally:
                connections.close_all()

        with flow.settlement_time(at + timedelta(seconds=1)), ThreadPoolExecutor(max_workers=1) as pool:
            token = issue_account_tokens(self.affected_account)[0]
            with transaction.atomic():
                Order.objects.select_for_update().get(pk=order.pk)
                concurrent = pool.submit(replay, token)
                deadline = monotonic() + 8
                while monotonic() < deadline and not concurrent.done():
                    if mysql_locking_sessions(observer, Order._meta.db_table, row_id=order.pk):
                        break
                    sleep(0.02)
                else:
                    self.fail('第二个退款请求没有等待同一笔订单的行锁')
                first = self.ok(self.refund_by_http(order, self.provider))
            self.assertEqual(self.ok(concurrent.result(timeout=15)), first)
        self.assertEqual((first['refund_amount'], order.refund_records.count()), (300, 1))
        self.assertEqual(list(order.transactions.filter(tx_type='REFUND').values_list('amount', flat=True)), [300])
        self.assertEqual(IdempotencyKey.objects.filter(account=self.affected_account, request_id='dual-seat-refund').count(), 1)

    def ready_order(self, *, other_first=False, public=False):
        order = self.paid_order()
        agreed_at = order.in_service_at + timedelta(minutes=65)
        with flow.settlement_time(agreed_at), patch.object(hours, 'now', return_value=agreed_at):
            if public:
                self.login(self.boss)
                initial = self.ok(self.client.get(self.early_url(order)))
                self.assertEqual(initial['state'], 'AWAITING_CONFIRMATIONS')
                for user, key, state in ((self.boss, 'dual-confirm-boss', 'AWAITING_OTHER_PARTY'),
                                         (self.provider, 'dual-confirm-provider', 'READY')):
                    result = self.confirm_by_http(order, user, key)
                    self.assertEqual(result.status_code, 201, result.data)
                    self.assertEqual(result['Cache-Control'], 'no-store')
                    self.assertEqual(result.data['data']['state'], state)
                    self.assertEqual(result.data, self.confirm_by_http(order, user, key).data)
                self.ready = order.dual_hourly_agreements.get(seat__number=1)
                self.assertEqual((self.ready.ready_amount, self.ready.confirmations.count()), (5000, 2))
                self.assert_no_refund(order)
                self.assertEqual(self.refund_by_http(order, self.provider).status_code, 409)
            else:
                for actor in (self.boss_account, self.affected_account):
                    hours.confirm_dual_hourly_seat(order.pk, 1, actor=actor, actual_seconds=3900)
                self.ready = hours.prepare_dual_hourly_seat_refund(order.pk, 1)
        self.at = agreed_at + timedelta(seconds=1)
        if other_first:
            self.at = order.in_service_at + timedelta(hours=2, seconds=1)
            self.submit_completion(order, self.other, self.at - timedelta(seconds=1))
        self.submit_completion(order, self.provider, self.at)
        return order

    def apply(self, order, *, actor=None, key='dual-seat-refund'):
        with flow.settlement_time(self.at + timedelta(seconds=1)):
            return hours.apply_dual_hourly_seat_refund(order.pk, 1, actor=actor or self.affected_account,
                                                      client_request_id=key)

    def assert_no_refund(self, order):
        from site_messages.models import OrderRefundNotice

        self.assertEqual(list(order.transactions.values_list('tx_type', 'amount')), [('PAY', -40000)])
        self.assertFalse(order.refund_records.exists())
        self.assertFalse(OrderRefundNotice.objects.filter(refund__order=order).exists())
        self.assertFalse(IdempotencyKey.objects.filter(request_id='dual-seat-refund').exists())
        self.assertIsNone(DualHourlyAgreement.objects.get(pk=self.ready.pk).refund_id)
        source = DefaultPaymentSource.objects.select_related('allocation__lot').get(pk=self.ready.ready_source_id)
        self.assertEqual((source.refunded_amount, source.allocation.refunded_amount, source.allocation.lot.remaining),
                         (0, 0, 60000))
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, 60000)

    def test_refund_summary_checks_the_original_seat_return(self):
        order = self.ready_order(public=True)
        with flow.settlement_time(self.at + timedelta(seconds=1)):
            self.ok(self.refund_by_http(order, self.provider))
        row = order.refund_records.get()
        payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
        wallet = row.customer_transaction.wallet
        book = (list(order.transactions.order_by('pk').values()), wallet.balance)
        credit = {'transaction_id': row.customer_transaction_id, 'amount': 5000, 'coin_units_per_coin': 10}
        self.assertEqual((payment.amount, payment.coin_units_per_coin, wallet.balance), (-40000, 10, 65000))

        def summaries():
            self.login(self.boss)
            detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
            listing = self.ok(self.client.get('/api/orders/orders/'))
            listed = next(item for item in listing if item['id'] == order.pk)
            self.login(self.admin)
            admin = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
            return [item['refund_summary'] for item in (detail, listed, admin)]

        proof = {**row.benefit_effects, 'invalid_fixture_marker': True}
        for label, records, change in (
            ('valid', order.refund_records, {}),
            ('proof', order.refund_records, {'benefit_effects': proof}),
            ('incorrect zero', order.refund_records, {'amount': 0}),
            ('order payment status', Order.objects.filter(pk=order.pk), {'payment_status': Order.PaymentStatus.PAID}),
            ('original payment unit', Transaction.objects.filter(pk=payment.pk), {'coin_units_per_coin': 100}),
            ('refund unit', Transaction.objects.filter(pk=row.customer_transaction_id), {'coin_units_per_coin': 100}),
        ):
            with self.subTest(label=label), transaction.atomic():
                if change:
                    records.update(**change)
                self.login(self.boss)
                seat = self.client.get(self.early_url(order))
                self.assertEqual(seat.status_code, 409 if change else 200, seat.data)
                expected = (None, None, None, None) if change else (5000, 35000, 5000, credit)
                for endpoint, summary in zip(('detail', 'list', 'admin'), summaries()):
                    with self.subTest(endpoint=endpoint):
                        record = summary['records'][0]
                        self.assertEqual(record['id'], row.pk)
                        self.assertEqual((summary['amount'], summary['remaining_amount'], record['amount'],
                                          record.get('wallet_credit')), expected, summary)
                        self.assertEqual(summary['coin_units_per_coin'], 10)
                        if change == {}:
                            self.assertEqual(summary['original_amount'], 40000)
                            self.assertEqual(summary['amount'] + summary['remaining_amount'],
                                             summary['original_amount'])
                transaction.set_rollback(True)

        with transaction.atomic():
            # Inject an unrelated zero-coin record to check that no credit is borrowed from the seat.
            other = order.refund_records.create(amount=0, reason='隔离的其他退款记录')
            for summary in summaries():
                records = {record['id']: record for record in summary['records']}
                self.assertIsNone(summary['amount'])
                self.assertIsNone(summary['remaining_amount'])
                self.assertEqual(summary['coin_units_per_coin'], 10)
                self.assertIsNone(records[row.pk]['amount'])
                self.assertIsNone(records[row.pk].get('wallet_credit'))
                self.assertEqual(records[other.pk]['amount'], 0)
                self.assertIsNone(records[other.pk].get('wallet_credit'))
            transaction.set_rollback(True)
        wallet.refresh_from_db()
        self.assertEqual((list(order.transactions.order_by('pk').values()), wallet.balance), book)

    def test_refund_summary_normalizes_dual_hourly_credit_units(self):
        from types import SimpleNamespace
        from orders.refunds import refund_summary

        order = self.ready_order(public=True)
        with flow.settlement_time(self.at + timedelta(seconds=1)):
            self.ok(self.refund_by_http(order, self.provider))
        row = order.refund_records.get()
        credit = SimpleNamespace(amount=5000, coin_units_per_coin=100, pk=row.customer_transaction_id)
        with patch('orders.refunds._dual_hourly_summary_credits', return_value={row.pk: credit}):
            summary = refund_summary(order, account=self.boss_account, customer_owner=True)
        self.assertEqual((summary['coin_units_per_coin'], summary['original_amount'], summary['amount'],
                          summary['remaining_amount'], summary['records'][0]['amount']),
                         (10, 40000, 500, 39500, 500))
        self.assertEqual(summary['records'][0]['wallet_credit'],
                         {'amount': 5000, 'coin_units_per_coin': 100,
                          'transaction_id': row.customer_transaction_id})

    def test_refund_summary_quarantines_unverified_dual_hourly_effects(self):
        from django.test.utils import CaptureQueriesContext

        order = self.ready_order(public=True)
        with flow.settlement_time(self.at + timedelta(seconds=1)):
            self.ok(self.refund_by_http(order, self.provider))
        row = order.refund_records.get()
        receipt = IdempotencyKey.objects.get(scope=hours.DUAL_REFUND_SCOPE,
                                             account_id=row.operator_account_id, request_id=row.client_request_id)
        self.assertEqual((receipt.response, receipt.request_fingerprint),
                         ({'refund_id': row.pk}, row.request_fingerprint))
        book = (list(Transaction.objects.order_by('pk').values()), list(Wallet.objects.order_by('pk').values()),
                list(IdempotencyKey.objects.order_by('pk').values()))

        fake = {'gift_naming': True, 'gift_claim_results': ['未经核对'], 'order_coupon_results': ['未经核对']}
        for label, effects in (
            ('malformed shared effects', {**row.benefit_effects, **fake}),
            ('missing marker and agreement link', {}),
        ):
            with self.subTest(label=label), transaction.atomic():
                if not effects:
                    order.dual_hourly_agreements.filter(refund_id=row.pk).update(refund_id=None)
                order.refund_records.filter(pk=row.pk).update(benefit_effects=effects)
                # Report an HTTP 500 as an assertion error without preventing the other probes.
                self.client.raise_request_exception = False
                with CaptureQueriesContext(transaction.get_connection()) as reads:
                    self.login(self.boss)
                    detail = self.client.get(f'/api/orders/orders/{order.pk}/')
                    listing = self.client.get('/api/orders/orders/')
                    self.login(self.admin)
                    admin = self.client.get(f'/api/admin/orders/{order.pk}/')
                writes = [query['sql'] for query in reads if query['sql'].lstrip().upper().startswith(
                    ('INSERT ', 'UPDATE ', 'DELETE ', 'REPLACE '))]
                self.assertEqual(writes, [])
                for endpoint, response in (('detail', detail), ('list', listing), ('admin', admin)):
                    with self.subTest(endpoint=endpoint):
                        self.assertEqual(response.status_code, 200)
                        data = self.ok(response)
                        if endpoint == 'list':
                            data = next(item for item in data if item['id'] == order.pk)
                        summary = data['refund_summary']
                        record = summary['records'][0]
                        self.assertEqual((record['id'], summary['amount'], summary['remaining_amount'],
                                          record['amount'], record.get('wallet_credit')),
                                         (row.pk, None, None, None, None))
                        self.assertEqual(summary['coin_units_per_coin'], 10)
                        for field in ('gift_naming_result', 'gift_claim_results', 'coupon_results'):
                            self.assertNotIn(field, record)
                        self.assertIsNone(record.get('benefit_effects'))
                        self.assertIsNone(summary.get('benefit_effects'))
                if not effects:
                    # Even a receipt matching a different row's key and response
                    # must not identify the row without the original order fingerprint.
                    unrelated_fingerprint = 'a' * 64
                    other = order.refund_records.create(amount=35, reason='其他退款',
                        operator_account_id=row.operator_account_id, client_request_id='other-refund',
                        request_fingerprint=unrelated_fingerprint)
                    IdempotencyKey.objects.create(scope=hours.DUAL_REFUND_SCOPE, account_id=row.operator_account_id,
                        request_id=other.client_request_id, request_fingerprint=unrelated_fingerprint,
                        response={'refund_id': other.pk})
                    detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))['refund_summary']
                    self.assertEqual(next(item['amount'] for item in detail['records'] if item['id'] == other.pk), 35)
                transaction.set_rollback(True)
        self.assertEqual((list(Transaction.objects.order_by('pk').values()), list(Wallet.objects.order_by('pk').values()),
                          list(IdempotencyKey.objects.order_by('pk').values())), book)

    def test_public_guards_and_original_request_number(self):
        from wallet.models import RechargeRecord, SystemConfig
        from wallet.settlement_clocks import sample

        order = self.paid_order()
        agreed_at = order.in_service_at + timedelta(minutes=65)
        with flow.settlement_time(agreed_at), patch.object(hours, 'now', return_value=agreed_at):
            self.client.credentials()
            self.assertEqual(self.client.get(self.early_url(order)).status_code, 401)
            self.assertEqual(self.confirm_by_http(order, self.admin, 'staff-confirm').status_code, 403)
            self.assertEqual(self.confirm_by_http(order, self.other, 'wrong-seat').status_code, 404)
            self.assertEqual(self.refund_by_http(order, self.boss).status_code, 403)
            self.assertEqual(self.refund_by_http(order, self.other).status_code, 403)
            with override_settings(EARLY_COMPLETION_HOURS_ENABLED=False):
                self.assertEqual(self.confirm_by_http(order, self.boss, 'off-confirm').status_code, 404)
            with override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False):
                self.assertEqual(self.confirm_by_http(order, self.boss, 'no-fee-confirm').status_code, 404)
            self.assertEqual(self.confirm_by_http(order, self.boss, 'future-confirm', seconds=3901).status_code, 400)
            with transaction.atomic():
                RechargeRecord.objects.filter(account=self.boss_account).update(proof_image='')
                denied = self.confirm_by_http(order, self.boss, 'missing-original')
                self.assertEqual(denied.status_code, 409, denied.data)
                transaction.set_rollback(True)
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(promo_discount=1)
                denied = self.confirm_by_http(order, self.boss, 'out-of-scope-discount')
                self.assertEqual(denied.status_code, 409, denied.data)
                transaction.set_rollback(True)
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(unit_price_snapshot=9999)
                denied = self.confirm_by_http(order, self.boss, 'missing-fee-basis')
                self.assertEqual(denied.status_code, 409, denied.data)
                self.assertIn('原价', denied.data['msg'])
                transaction.set_rollback(True)
            self.assertFalse(order.dual_hourly_agreements.exists())
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id__in=[
                'staff-confirm', 'wrong-seat', 'off-confirm', 'no-fee-confirm', 'future-confirm', 'missing-original',
                'out-of-scope-discount', 'missing-fee-basis',
            ]).exists())

            original = self.confirm_by_http(order, self.boss, 'original-confirm')
            self.assertEqual(original.status_code, 201, original.data)
            self.assertEqual(parse_datetime(original.data['data']['boss_confirmation']['confirmed_at']), sample().at)
            self.assertEqual(self.confirm_by_http(order, self.boss, 'original-confirm', seconds=3899).status_code, 409)
            self.assertEqual(self.confirm_by_http(order, self.provider, 'different-duration', seconds=3899).status_code, 409)
            self.assertEqual(self.confirm_by_http(order, self.boss, 'another-seat', seat=2).status_code, 409)
            self.assertFalse(order.dual_hourly_agreements.filter(ready_at__isnull=False).exists())
            SystemConfig.objects.update_or_create(key=hours.CONFIG_KEY, defaults={
                'value': '{"threshold_seconds": 300, "version": 1}',
            })
            matched = self.confirm_by_http(order, self.provider, 'matching-duration')
            self.assertEqual(matched.status_code, 201, matched.data)
            self.assertEqual((matched.data['data']['threshold_version'], matched.data['data']['ready_refund_amount']),
                             (0, 5000))
            self.assertEqual(self.confirm_by_http(order, self.boss, 'original-confirm').data, original.data)
            self.login(self.provider)
            smuggled = self.client.post(self.early_url(order) + 'refund/', {
                'client_request_id': 'overridden-amount', 'refund_amount': 40000,
            }, format='json')
            self.assertEqual(smuggled.status_code, 400, smuggled.data)
        self.ready = order.dual_hourly_agreements.get()
        self.assertEqual(self.ready.confirmations.count(), 2)
        self.assert_no_refund(order)

    @skipUnless(settings.DATABASES['default']['ENGINE'] == 'django.db.backends.mysql',
                'Requires isolated MySQL row locks')
    @override_settings(PLATFORM_IDENTITY_ENABLED=True)
    def test_last_report_approval_posts_after_mysql_money_lock_across_month_end(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import ExitStack
        from queue import Queue
        from time import monotonic, sleep

        from django.db import connections

        from club_accounts.tokens import issue_account_tokens
        from common.mysql_test_support import mysql_locking_sessions, mysql_settlement_time, require_disposable_mysql
        from engagement.confirmation import aftersale_deadline, process_order
        from orders.models import OrderFinancialLock
        from orders.platform_service_fee_period import fee_period
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from stores.context import resolve_store, store_context
        from wallet.models import SettlementClockEvidence
        from wallet.settlement_clocks import sample

        observer = transaction.get_connection()
        require_disposable_mysql(observer)
        self.store = resolve_store()
        PlatformServiceFeeTests.authorize_store(self, initial_duration=timedelta(days=70))
        order = self.ready_order(public=True)
        payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
        with flow.settlement_time(self.at + timedelta(seconds=1)):
            self.ok(self.refund_by_http(order, self.provider))
        self.submit_completion(order, self.other, order.in_service_at + timedelta(hours=2))
        order.refresh_from_db()

        first = order.provider_reports.get(provider=self.provider)
        last = order.provider_reports.get(provider=self.other)
        self.approve_original_report(first, self.provider, order.completed_at + timedelta(minutes=5))
        self.login(self.other)
        submitted_at = order.completed_at + timedelta(minutes=10)
        with flow.settlement_time(submitted_at):
            endpoint = f'/api/wallet/reports/{last.pk}/'
            self.ok(self.client.post(endpoint + 'images/', {'kind': 'RESULT', 'image': flow.screenshot()},
                                     format='multipart'))
            self.ok(self.client.post(endpoint + 'submit/'))
        submission = SettlementClockEvidence.objects.get(
            order=order, subject_type='SUBMISSION', operation='SUBMIT', observed_at=submitted_at,
        )
        due = max(aftersale_deadline(order), submitted_at + timedelta(hours=order.service_freeze_hours))
        month = timezone.localtime(due).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        month_end = (month + timedelta(days=32)).replace(day=1)
        approved_at = month_end - timedelta(seconds=1)
        posted_at = month_end + timedelta(seconds=1)

        with store_context(self.store), flow.settlement_time(due):
            process_order(order.pk)
        credits = order.transactions.filter(tx_type=Transaction.TxType.INCOME)
        first_credit = credits.get(wallet__account_id=self.affected_account.pk)
        self.assertEqual((first_credit.amount, first_credit.created_at), (12000, due))
        self.assertEqual(credits.count(), 1)
        self.assertFalse(order.platform_service_fees.exists())

        table = OrderFinancialLock._meta.db_table
        report_table = ProviderReport._meta.db_table
        writer_session = Queue(maxsize=1)

        def approve():
            with store_context(self.store):
                writer = transaction.get_connection()
                require_disposable_mysql(writer)
                try:
                    with ExitStack() as clock:
                        clock.enter_context(mysql_settlement_time(approved_at))
                        with writer.cursor() as cursor:
                            cursor.execute('SET SESSION innodb_lock_wait_timeout = 15')
                            cursor.execute('SELECT CONNECTION_ID()')
                            writer_session.put(cursor.fetchone()[0])
                        audited = False
                        after_lock = None

                        def advance_after_lock(execute, sql, params, many, context):
                            nonlocal audited, after_lock
                            result = execute(sql, params, many, context)
                            statement = sql.lower()
                            if statement.startswith(f'update `{report_table}`') and '`audited_at`' in statement:
                                audited = True
                            # Refund verification holds this row before the audit. Move time at the later settlement lock.
                            if audited and after_lock is None and f'`{table}`' in statement and 'for update' in statement:
                                clock.enter_context(mysql_settlement_time(posted_at))
                                after_lock = sample(fresh=True)
                            return result

                        token = issue_account_tokens(self.accounts[self.admin.pk])[0]
                        client = APIClient(**self.client.defaults)
                        client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
                        with writer.execute_wrapper(advance_after_lock):
                            response = client.post(f'/api/admin/reports/{last.pk}/approve/')
                        return response, after_lock
                finally:
                    connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool, store_context(self.store):
            with transaction.atomic():
                mutex = OrderFinancialLock.objects.select_for_update().get(pk=1)
                with observer.cursor() as cursor:
                    cursor.execute('SELECT CONNECTION_ID()')
                    holder_id = cursor.fetchone()[0]
                audit = pool.submit(approve)
                writer_id = writer_session.get(timeout=10)
                self.assertNotEqual(writer_id, holder_id)
                deadline = monotonic() + 8
                while monotonic() < deadline and not audit.done():
                    if mysql_locking_sessions(observer, table, session_id=writer_id, row_id=mutex.pk):
                        break
                    sleep(0.02)
                else:
                    self.fail(f'Approval session {writer_id} did not wait for held {table}[{mutex.pk}]')
            response, after_lock = audit.result(timeout=15)

        self.ok(response)
        self.assertIsNotNone(after_lock)
        self.assertEqual((after_lock.at, after_lock.evidence['connection_id']), (posted_at, writer_id))
        last.refresh_from_db()
        order.refresh_from_db()
        review = SettlementClockEvidence.objects.get(
            order=order, subject_type='SUBMISSION', subject_id=submission.subject_id, operation='REVIEW',
        )
        self.assertEqual((last.status, last.audited_at, review.observed_at, review.clock_evidence['connection_id']),
                         (ProviderReport.Status.APPROVED, approved_at, approved_at, writer_id))

        last_credit = credits.get(wallet__account_id=self.other_account.pk)
        shop_credit = order.transactions.get(tx_type=Transaction.TxType.SHOP_INCOME)
        last_seat = order.providers.get(provider_account=self.other_account)
        fee = order.platform_service_fees.get()
        self.assertEqual((last_credit.amount, shop_credit.amount, fee.payment_id, fee.fee_coin_hundredths),
                         (16000, 7000, payment.pk, 3500))
        with store_context(self.store), flow.settlement_time(posted_at):
            periods = [fee_period(timezone.localdate(at).replace(day=1)) for at in (approved_at, posted_at)]
        monthly_fees = [(period['month'], period['status'], period['net_coin_hundredths']) for period in periods]
        posting_times = (last_credit.created_at, last_seat.settled_at, shop_credit.created_at,
                         order.settled_at, fee.settled_at)
        self.assertEqual(
            posting_times, (posted_at,) * len(posting_times),
            f'{order.order_no}: session {writer_id} waited for {holder_id}; '
            f'review {review.observed_at}, post-lock clock {after_lock.at}, fee months {monthly_fees}',
        )
        self.assertEqual(monthly_fees, [
            (approved_at.strftime('%Y-%m'), 'VERIFIED', 0),
            (posted_at.strftime('%Y-%m'), 'VERIFIED', 3500),
        ])
        first_credit.refresh_from_db()
        self.assertEqual((first_credit.amount, first_credit.created_at), (12000, due))

    def test_refund_reuses_original_payment_and_only_stops_the_confirmed_seat(self):
        from site_messages.models import OrderRefundNotice

        order = self.ready_order()
        source = DefaultPaymentSource.objects.select_related('allocation__lot').get(pk=self.ready.ready_source_id)
        lot = source.allocation.lot
        original_payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
        with self.assertRaises(PermissionDenied):
            self.apply(order, actor=self.other_account)
        with patch.object(hours, 'verify_dual_hourly_refund', side_effect=SettlementError('隔离回滚演练')):
            with self.assertRaisesRegex(SettlementError, '隔离回滚演练'):
                self.apply(order)
        self.assert_no_refund(order)

        refund = self.apply(order)
        self.assertEqual(self.apply(order).pk, refund.pk)
        with self.assertRaises(hours.EarlyCompletionConflict):
            self.apply(order, key='different-request')
        order.refresh_from_db()
        lot.refresh_from_db()
        source.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.amount, order.settled_at),
                         (Order.Status.IN_SERVICE, Order.PaymentStatus.PARTIALLY_REFUNDED, 40000, None))
        self.assertEqual((refund.amount, refund.customer_transaction.wallet_id, lot.remaining, source.refunded_amount),
                         (5000, original_payment.wallet_id, 65000, 5000))
        self.assertEqual(Wallet.objects.get(account=self.boss_account).balance, 65000)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')), [
            (original_payment.pk, 'PAY', -40000), (refund.customer_transaction_id, 'REFUND', 5000),
        ])
        self.assertEqual(list(OrderRefundNotice.objects.filter(refund=refund).values_list('account_id', flat=True)),
                         [self.boss_account.pk])
        self.assertEqual((order.original_amount, order.provider_income, order.shop_income), (40000, 32000, 8000))
        self.assertIsNone(order.work_stints.get(account=self.other_account).completed_at)
        other_report = ProviderReport.objects.get(order=order, provider_account=self.other_account)
        self.assertEqual((other_report.amount, other_report.commission_rate, bool(other_report.completion_image)),
                         (20000, 20, False))
        evidence = hours.verify_dual_hourly_refund(order, refund)
        self.assertEqual((evidence.settlement.affected_provider_income, evidence.settlement.other_provider_income,
                          evidence.settlement.shop_income), (12000, 16000, 7000))
        self.assertEqual((evidence.original_coin_hundredths, evidence.net_original_coin_hundredths,
                          evidence.fee_coin_hundredths), (400000, 350000, 3500))
        with self.assertRaisesRegex(SettlementError, '实际收益尚待核对'):
            hours.dual_hourly_fee_basis(original_payment, None, 400000, refund)

    def test_unverified_original_fee_basis_blocks_the_write(self):
        order = self.ready_order()
        with transaction.atomic():
            Order.objects.filter(pk=order.pk).update(unit_price_snapshot=9999)
            with self.assertRaisesRegex(SettlementError, '平台服务费.*原价'):
                self.apply(order)
            transaction.set_rollback(True)
        self.assert_no_refund(order)

    def test_unverified_original_recharge_blocks_the_write(self):
        from wallet.models import RechargeRecord

        order = self.ready_order()
        with transaction.atomic():
            RechargeRecord.objects.filter(account=self.boss_account).update(proof_image='')
            with self.assertRaisesRegex(SettlementError, '唯一原充值本金凭证'):
                self.apply(order)
            transaction.set_rollback(True)
        self.assert_no_refund(order)

    def test_other_seat_can_finish_first_without_preempting_the_ready_refund(self):
        order = self.ready_order(other_first=True)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), (Order.Status.IN_SERVICE, Order.PaymentStatus.PAID))
        self.assertEqual(order.provider_completion_facts.count(), 2)
        self.assert_no_refund(order)

        refund = self.apply(order)
        self.assertEqual(self.apply(order).pk, refund.pk)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status), (Order.Status.COMPLETED, Order.PaymentStatus.PARTIALLY_REFUNDED))
        self.assertEqual(order.status_logs.filter(action='COMPLETE').count(), 1)
        self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                         [('PAY', -40000), ('REFUND', 5000)])

    @override_settings(PLATFORM_IDENTITY_ENABLED=True)
    def test_maturity_task_posts_both_real_reports_and_accrues_the_fee(self):
        self.assert_mature_settlement(other_first=False)

    @override_settings(PLATFORM_IDENTITY_ENABLED=True)
    def test_maturity_scan_resumes_after_original_review_clock_is_restored(self):
        from engagement.confirmation import aftersale_deadline
        from engagement.tasks import confirm_due_consumption
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from wallet.models import SettlementClockEvidence
        from wallet.settlement_clocks import ClockConflict

        self.store = resolve_store()
        PlatformServiceFeeTests.authorize_store(self)
        order = self.ready_order(public=True)
        with flow.settlement_time(self.at + timedelta(seconds=1)):
            data = self.ok(self.refund_by_http(order, self.provider))
        refund = order.refund_records.get(pk=data['refund_id'])
        self.submit_completion(order, self.other, order.in_service_at + timedelta(hours=2))
        order.refresh_from_db()

        first = order.provider_reports.get(provider=self.provider)
        last = order.provider_reports.get(provider=self.other)
        self.approve_original_report(first, self.provider, order.completed_at + timedelta(minutes=5))
        self.approve_original_report(last, self.other, order.completed_at + timedelta(minutes=10))
        freeze = timedelta(hours=order.service_freeze_hours)
        deadline = aftersale_deadline(order)
        first_due = max(deadline, first.submitted_at + freeze)
        last_due = max(deadline, last.submitted_at + freeze)
        self.assertLess(first_due, last_due)

        def scan(at):
            with store_context(self.store), flow.settlement_time(at):
                confirm_due_consumption.apply(headers={'store_slug': self.store.slug}, throw=True)

        scan(first_due)
        first_credit = order.transactions.get(tx_type=Transaction.TxType.INCOME)
        self.assertEqual((first_credit.wallet.account_id, first_credit.amount, first_credit.created_at),
                         (self.affected_account.pk, 12000, first_due))

        def ledger_rows():
            return list(order.transactions.order_by('pk').values_list(
                'pk', 'wallet_id', 'tx_type', 'amount', 'created_at', 'balance_before', 'balance_after'))

        original_ledger = ledger_rows()
        self.assertEqual(len(original_ledger), 3)
        self.assertFalse(order.platform_service_fees.exists())

        reviews = SettlementClockEvidence.objects.filter(order=order, subject_type='SUBMISSION',
                                                         operation='REVIEW', observed_at=last.audited_at)
        review = reviews.values().get()
        with transaction.atomic():
            deleted, _ = reviews.delete()
            self.assertEqual(deleted, 1)
            with self.assertLogs('engagement.tasks', level='ERROR') as blocked:
                scan(last_due)
            (failure,) = blocked.records
            self.assertIsInstance(failure.exc_info[1], ClockConflict)
            self.assertIn('原审核通过回执缺失', str(failure.exc_info[1]))
            self.assertEqual(ledger_rows(), original_ledger)
            order.refresh_from_db()
            self.assertIsNone(order.settled_at)
            self.assertIsNone(order.providers.get(provider_account=self.other_account).settled_at)
            self.assertFalse(order.platform_service_fees.exists())
            with store_context(self.store), flow.settlement_time(last_due):
                self.assert_seat_display(order, self.other, status='REVIEW', expected=None, posted_at=None)
            # Restore the original database receipt by rolling back only the test's deletion.
            transaction.set_rollback(True)

        self.assertEqual(reviews.values().get(), review)
        restored_at = last_due + timedelta(seconds=1)
        scan(restored_at)
        order.refresh_from_db()
        last.refresh_from_db()
        last_credit = order.transactions.get(tx_type=Transaction.TxType.INCOME, wallet__account=self.other_account)
        shop_credit = order.transactions.get(tx_type=Transaction.TxType.SHOP_INCOME)
        self.assertEqual((last_credit.amount, shop_credit.amount), (16000, 7000))
        self.assertEqual((last_credit.created_at, shop_credit.created_at, order.settled_at), (restored_at,) * 3)
        self.assertEqual(last.audited_at, review['observed_at'])
        settled_ledger = ledger_rows()
        self.assertEqual(len(settled_ledger), len(original_ledger) + 2)
        self.assertEqual(settled_ledger[:len(original_ledger)], original_ledger)

        scan(restored_at)
        self.assertEqual(ledger_rows(), settled_ledger)
        self.assertEqual(list(order.refund_records.values_list('pk', 'customer_transaction_id', 'client_request_id')),
                         [(refund.pk, refund.customer_transaction_id, 'dual-seat-refund')])
        self.assertEqual(reviews.values().get(), review)
        self.assertEqual(order.platform_service_fees.count(), 1)

    @override_settings(PLATFORM_IDENTITY_ENABLED=True)
    def test_other_seat_can_finish_first_and_both_reports_still_settle(self):
        self.assert_mature_settlement(other_first=True)

    @skipIfDBFeature('has_select_for_update')
    @override_settings(PLATFORM_IDENTITY_ENABLED=True)
    def test_last_report_approval_posts_after_financial_lock(self):
        from engagement.confirmation import aftersale_deadline, process_order
        from orders.financial_lock import lock_order_money
        from orders.platform_service_fee_period import fee_period
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from stores.context import resolve_store, store_context
        from wallet.models import SettlementClockEvidence

        self.store = resolve_store()
        PlatformServiceFeeTests.authorize_store(self, initial_duration=timedelta(days=70))
        order = self.ready_order(public=True)
        with flow.settlement_time(self.at + timedelta(seconds=1)):
            self.ok(self.refund_by_http(order, self.provider))
        self.submit_completion(order, self.other, order.in_service_at + timedelta(hours=2))
        order.refresh_from_db()

        first = order.provider_reports.get(provider=self.provider)
        last = order.provider_reports.get(provider=self.other)
        self.approve_original_report(first, self.provider, order.completed_at + timedelta(minutes=5))
        freeze = timedelta(hours=order.service_freeze_hours)
        first_due = max(aftersale_deadline(order), first.submitted_at + freeze)
        month = timezone.localtime(first_due).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        boundary = (month + timedelta(days=32)).replace(day=1)
        before, after = boundary - timedelta(seconds=1), boundary + timedelta(seconds=1)
        with store_context(self.store), flow.settlement_time(first_due):
            process_order(order.pk)
        credits = order.transactions.filter(tx_type__in=[Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME])
        first_credit = credits.get()
        self.assertEqual((first_credit.wallet.account_id, first_credit.created_at),
                         (self.affected_account.pk, first_due))
        self.assertFalse(order.platform_service_fees.exists())

        with flow.settlement_time(after - freeze):
            self.submit_original_report(last, self.other)
        last.refresh_from_db()
        self.assertLess(before, last.submitted_at + freeze)
        self.assertEqual(last.submitted_at + freeze, after)
        self.login(self.admin)
        with flow.settlement_time(before) as clock:
            def lock_across_month_end():
                lock_order_money()
                clock.return_value = after

            with patch('orders.financial_lock.lock_order_money', side_effect=lock_across_month_end) as money_lock:
                self.ok(self.client.post(f'/api/admin/reports/{last.pk}/approve/'))
            money_lock.assert_called_once_with()

        last.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual((last.status, last.audited_at), (ProviderReport.Status.APPROVED, before))
        self.assertTrue(SettlementClockEvidence.objects.filter(
            order=order, subject_type='SUBMISSION', operation='REVIEW', observed_at=before).exists())
        self.assertEqual(order.settled_at, after)
        self.assertEqual(list(credits.order_by('pk').values_list('tx_type', 'amount', 'created_at')), [
            (Transaction.TxType.INCOME, 12000, first_due),
            (Transaction.TxType.INCOME, 16000, after),
            (Transaction.TxType.SHOP_INCOME, 7000, after),
        ])
        fee = order.platform_service_fees.get()
        self.assertEqual((fee.payment_id, fee.settled_at, fee.fee_coin_hundredths),
                         (order.transactions.get(tx_type=Transaction.TxType.PAY).pk, after, 3500))
        with store_context(self.store), flow.settlement_time(after):
            for instant, expected in ((before, 0), (after, 3500)):
                period = fee_period(instant.date().replace(day=1))
                self.assertEqual((period['status'], period['net_coin_hundredths']), ('VERIFIED', expected))

    def submit_original_report(self, report, provider):
        self.login(provider)
        endpoint = f'/api/wallet/reports/{report.pk}/'
        self.ok(self.client.post(endpoint + 'images/', {'kind': 'RESULT', 'image': flow.screenshot()},
                                 format='multipart'))
        self.ok(self.client.post(endpoint + 'submit/'))

    def approve_original_report(self, report, provider, submitted_at):
        with flow.settlement_time(submitted_at):
            self.submit_original_report(report, provider)
            self.login(self.admin)
            self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        report.refresh_from_db()

    def assert_seat_display(self, order, provider, *, status, expected, posted_at):
        self.login(provider)
        detail = self.client.get(f'/api/orders/orders/{order.pk}/')
        reports = self.client.get('/api/wallet/reports/', {'order_id': order.pk})
        self.ok(detail)
        self.assertEqual(len(self.ok(reports)), 1)
        order_data, report_data = detail.json()['data'], reports.json()['data'][0]
        self.assertEqual(str(report_data['id']), str(order.provider_reports.get(provider=provider).pk))
        for data in (order_data, report_data):
            self.assertEqual((data['settlement_status'], data['expected_income']), (status, expected))
            self.assertEqual(parse_datetime(data['settled_at']) if data['settled_at'] else None, posted_at)
            precise = data['precise_income']
            self.assertEqual(precise['coin_units_per_coin'], 100)
            self.assertEqual(precise['expected_income'], expected * 10 if expected is not None else None)
            self.assertEqual(precise['posted_income'], expected * 10 if posted_at is not None else None)
            self.assertEqual(parse_datetime(precise['posted_at']) if precise['posted_at'] else None, posted_at)
            self.assertEqual(data['refund_summary']['net_income'], expected if posted_at is not None else None)
        self.assertEqual(report_data['payout_amount'], expected)
        self.assertEqual(order_data['my_assignment_settled'], None if status == 'REVIEW' else posted_at is not None)
        breakdown = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/settlement-breakdown/'))
        self.assertEqual(breakdown['status'], {'REVIEW': 'REVIEW', 'WAITING': 'PENDING', 'SETTLED': 'POSTED'}[status])
        self.assertEqual(breakdown['totals']['posted_income_raw'],
                         None if expected is None else expected if posted_at else 0)
        if status == 'REVIEW':
            self.assertTrue(report_data['refund_summary']['income_breakdown_unavailable'])

    def assert_staff_display(self, order, seat_times, *, damaged=False):
        self.login(self.admin)
        detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
        self.assertEqual(detail['settlement_status'], 'REVIEW' if damaged else 'SETTLED')
        self.assertEqual(detail['precise_income'],
                         {'coin_units_per_coin': 10, 'provider_income': None if damaged else 28000,
                          'shop_income': None if damaged else 7000})
        assigned = {str(row['id']): row for row in detail['providers']}
        for participant, amount, posted_at in seat_times:
            assignment = order.providers.get(provider=participant)
            report = order.provider_reports.get(provider=participant)
            report_data = self.ok(self.client.get(f'/api/admin/reports/{report.pk}/'))
            for row in (assigned[str(assignment.pk)], report_data):
                self.assertEqual(row['expected_income'], None if damaged else amount)
                self.assertEqual(row['precise_income']['posted_at'], None if damaged else posted_at)
            self.assertEqual(report_data['settlement_status'], detail['settlement_status'])
        breakdown = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/settlement-breakdown/'))
        posted = [row['totals']['posted_income_raw'] for row in breakdown['providers']]
        if damaged:
            self.assertEqual([row['status'] for row in breakdown['providers']], ['REVIEW', 'REVIEW'])
            self.assertEqual(posted, [None, None])
        else:
            self.assertEqual(sorted(posted), [12000, 16000])

    def assert_mature_settlement(self, *, other_first):
        from engagement.confirmation import aftersale_deadline, process_order
        from engagement.tasks import confirm_due_consumption
        from orders.models import PlatformServiceFeeAccrual
        from orders.platform_service_fee_evidence import accrued_license_matches
        from orders.platform_service_fee_period import fee_period
        from orders.platform_service_fee_refunds import fee_after_refunds
        from orders.tests.test_platform_service_fee import PlatformServiceFeeTests
        from stores.context import resolve_store, store_context
        from wallet.models import RechargeRecord, SettlementClockEvidence, get_platform_wallet
        from wallet.money import COIN_HUNDREDTHS

        self.store = resolve_store()
        license_ = PlatformServiceFeeTests.authorize_store(self)
        order = self.ready_order(other_first=other_first, public=True)
        payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
        with flow.settlement_time(self.at + timedelta(seconds=1)):
            with override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=False):
                denied = self.refund_by_http(order, self.provider)
                self.assertEqual(denied.status_code, 409, denied.data)
            self.assert_no_refund(order)
            data = self.ok(self.refund_by_http(order, self.provider))
        refund = order.refund_records.get(pk=data['refund_id'])
        self.assertEqual((data['state'], data['refund_amount'], data['coin_units_per_coin']), ('APPLIED', 5000, 10))
        self.assertEqual(parse_datetime(data['refunded_at']), refund.created_at)
        with override_settings(EARLY_COMPLETION_HOURS_ENABLED=False, ORDER_PLATFORM_SERVICE_FEE_ENABLED=False):
            self.assertEqual(self.ok(self.refund_by_http(order, self.provider)), data)
            denied = self.refund_by_http(order, self.provider, 'refund-another-number')
            self.assertEqual(denied.status_code, 409, denied.data)
            historical = self.confirm_by_http(order, self.boss, 'dual-confirm-boss')
            self.assertEqual(historical.status_code, 201, historical.data)
            self.assertEqual(historical.data['data']['state'], 'AWAITING_OTHER_PARTY')
            self.assertEqual(self.ok(self.client.get(self.early_url(order)))['state'], 'APPLIED')
        if not other_first:
            continued_at = order.in_service_at + timedelta(hours=2)
            self.login(self.other)
            with flow.settlement_time(continued_at), transaction.atomic():
                DualHourlyAgreement.objects.filter(pk=self.ready.pk).update(refund=None)
                denied = self.client.post(f'/api/orders/orders/{order.pk}/complete/', {
                    'completion_image': flow.screenshot(), 'client_request_id': f'dual-hourly-complete-{self.other.pk}',
                }, format='multipart')
                self.assertEqual(denied.data['code'], 400, denied.data)
                self.assertFalse(order.provider_completion_facts.filter(provider_account=self.other_account).exists())
                transaction.set_rollback(True)
            self.submit_completion(order, self.other, continued_at)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status),
                         (Order.Status.COMPLETED, Order.PaymentStatus.PARTIALLY_REFUNDED))
        original_reports = {report.provider_id: report for report in order.provider_reports.all()}
        provider_order = (self.other, self.provider) if other_first else (self.provider, self.other)
        due_times = []
        for offset, provider in enumerate(provider_order, start=1):
            self.login(provider)
            report = original_reports[provider.pk]
            reports = self.ok(self.client.get('/api/wallet/reports/', {'order_id': order.pk}))
            self.assertEqual([row['id'] for row in reports], [report.pk])
            self.assertTrue(reports[0]['can_submit'])
            endpoint = f'/api/wallet/reports/{report.pk}/'
            submitted_at = order.completed_at + timedelta(minutes=5 * offset)
            with flow.settlement_time(submitted_at):
                if offset == 1:
                    with transaction.atomic():
                        DualHourlyAgreement.objects.filter(pk=self.ready.pk).update(refund=None)
                        denied = self.client.post(endpoint + 'images/',
                                                  {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart')
                        self.assertEqual(denied.data['code'], 400, denied.data)
                        self.assertFalse(report.result_images.exists())
                        transaction.set_rollback(True)
            self.approve_original_report(report, provider, submitted_at)
            self.assertEqual((report.status, report.amount, report.commission_rate, report.payout_amount,
                              report.submitted_at, report.audited_at),
                             (ProviderReport.Status.APPROVED, 20000, 20, 16000, submitted_at, submitted_at))
            due_times.append(max(aftersale_deadline(order), report.submitted_at + timedelta(hours=order.service_freeze_hours)))

        receipts = SettlementClockEvidence.objects.filter(order=order, subject_type='SUBMISSION')
        self.assertEqual(list(receipts.order_by('observed_at', 'pk').values_list('operation', 'observed_at')), [
            (operation, original_reports[provider.pk].submitted_at)
            for provider in provider_order for operation in ('SUBMIT', 'REVIEW')
        ])
        self.assertLess(due_times[0], due_times[1])
        credits = order.transactions.filter(tx_type__in=[Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME])
        with store_context(self.store), flow.settlement_time(due_times[0] - timedelta(seconds=1)):
            self.assertFalse(process_order(order.pk))
            self.assert_seat_display(order, self.provider, status='WAITING', expected=12000, posted_at=None)
            self.assert_seat_display(order, self.other, status='WAITING', expected=16000, posted_at=None)
        self.assertFalse(credits.exists())
        self.assertFalse(order.platform_service_fees.exists())

        first_account = self.accounts[provider_order[0].pk]
        with store_context(self.store), flow.settlement_time(due_times[0]):
            self.assertFalse(process_order(order.pk))
            self.assertFalse(process_order(order.pk))
            for provider, amount in ((self.provider, 12000), (self.other, 16000)):
                posted = provider == provider_order[0]
                self.assert_seat_display(order, provider, status='SETTLED' if posted else 'WAITING',
                                         expected=amount, posted_at=due_times[0] if posted else None)
        first_credit = credits.get()
        self.assertEqual((first_credit.wallet.account_id, first_credit.amount, first_credit.created_at),
                         (first_account.pk, 16000 if other_first else 12000, due_times[0]))
        order.refresh_from_db()
        self.assertIsNone(order.settled_at)
        self.assertFalse(order.platform_service_fees.exists())

        with store_context(self.store), flow.settlement_time(due_times[1]), transaction.atomic():
            Transaction.objects.filter(pk=first_credit.pk).update(created_at=due_times[0] - timedelta(seconds=1))
            with self.assertRaisesRegex(SettlementError, '已结算陪玩收益流水待核对'):
                process_order(order.pk)
            self.assertEqual(credits.get().pk, first_credit.pk)
            self.assertFalse(order.platform_service_fees.exists())
            transaction.set_rollback(True)
        if not other_first:
            with store_context(self.store), flow.settlement_time(due_times[1]), transaction.atomic():
                Wallet.objects.filter(pk=get_platform_wallet().pk).update(coin_units_per_coin=COIN_HUNDREDTHS)
                with self.assertRaisesRegex(SettlementError, '收益金额单位与收款钱包不一致'):
                    process_order(order.pk)
                self.assertEqual(credits.get().pk, first_credit.pk)
                self.assertFalse(order.providers.filter(provider_account=self.other_account,
                                                        settled_at__isnull=False).exists())
                order.refresh_from_db()
                self.assertIsNone(order.settled_at)
                self.assertFalse(order.platform_service_fees.exists())
                transaction.set_rollback(True)
        with flow.settlement_time(due_times[1]):
            confirm_due_consumption.apply(headers={'store_slug': self.store.slug}, throw=True)
            order.refresh_from_db()
            self.assertEqual(order.settled_at, due_times[1])
            with store_context(self.store):
                process_order(order.pk)
            for provider, amount in ((self.provider, 12000), (self.other, 16000)):
                self.assert_seat_display(order, provider, status='SETTLED', expected=amount,
                                         posted_at=due_times[provider_order.index(provider)])
            seat_times = [(provider, amount, due_times[provider_order.index(provider)])
                          for provider, amount in ((self.provider, 12000), (self.other, 16000))]
            self.assert_staff_display(order, seat_times)
            with transaction.atomic():
                RechargeRecord.objects.filter(account=self.boss_account).update(proof_image='')
                for provider in (self.provider, self.other):
                    self.assert_seat_display(order, provider, status='REVIEW', expected=None, posted_at=None)
                self.assert_staff_display(order, seat_times, damaged=True)
                self.assertEqual(credits.count(), 3)
                transaction.set_rollback(True)
            if not other_first:
                with transaction.atomic():
                    Transaction.objects.filter(pk=first_credit.pk).update(status=Transaction.Status.FAILED)
                    self.assert_seat_display(order, self.provider, status='REVIEW', expected=None, posted_at=None)
                    self.assert_seat_display(order, self.other, status='SETTLED', expected=16000, posted_at=due_times[1])
                    transaction.set_rollback(True)
                with transaction.atomic():
                    DualHourlyAgreement.objects.filter(pk=self.ready.pk).update(refund=None)
                    self.assert_seat_display(order, self.provider, status='REVIEW', expected=None, posted_at=None)
                    transaction.set_rollback(True)
                self.login(self.boss)
                detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
                self.assertEqual((detail['settlement_status'], detail['precise_income']), ('SETTLED', None))
                denied = self.client.get(f'/api/orders/orders/{order.pk}/settlement-breakdown/')
                self.assertEqual(denied.status_code, 403)
        self.assertEqual((order.settled_at, order.amount, order.provider_income, order.shop_income),
                         (due_times[1], 40000, 32000, 8000))
        self.assertEqual(list(order.providers.order_by('provider_account_id').values_list(
            'settlement_base', 'commission_rate', 'provider_income')), [(20000, 20, 16000), (20000, 20, 16000)])
        self.assertEqual(list(order.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')[:2]),
                         [(payment.pk, 'PAY', -40000), (refund.customer_transaction_id, 'REFUND', 5000)])
        self.assertEqual(order.transactions.count(), 5)
        source = DefaultPaymentSource.objects.select_related('allocation__lot').get(pk=self.ready.ready_source_id)
        self.assertEqual((source.refunded_amount, source.allocation.refunded_amount, source.allocation.lot.remaining),
                         (5000, 5000, 65000))
        self.assertEqual((refund.customer_transaction.wallet_id, Wallet.objects.get(account=self.boss_account).balance),
                         (payment.wallet_id, 65000))
        self.assertEqual(DualHourlyAgreement.objects.get(pk=self.ready.pk).refund_id, refund.pk)
        for account, amount in ((self.affected_account, 12000), (self.other_account, 16000)):
            wallet = Wallet.objects.get(account=account)
            credit = credits.get(wallet=wallet)
            assignment = order.providers.get(provider_account=account)
            self.assertEqual((wallet.balance, credit.amount, credit.created_at),
                             (amount, amount, assignment.settled_at))
        shop_credit = credits.get(tx_type=Transaction.TxType.SHOP_INCOME)
        self.assertEqual((shop_credit.amount, shop_credit.created_at), (7000, due_times[1]))
        self.assertEqual(shop_credit.wallet.balance, shop_credit.balance_after)

        fee = order.platform_service_fees.get()
        self.assertTrue(accrued_license_matches(fee))
        self.assertEqual((fee.status, fee.payment_id, fee.license_reference, fee.original_coin_hundredths,
                          fee.net_original_coin_hundredths, fee.fee_coin_hundredths),
                         (PlatformServiceFeeAccrual.Status.ACCRUED, payment.pk, str(license_.pk), 400000, 350000, 3500),
                         fee.review_reason)
        month = timezone.localdate(order.settled_at).replace(day=1)
        self.assertFalse(fee.reversals.exists())
        with store_context(self.store), flow.settlement_time(due_times[1]):
            self.assertEqual(fee_after_refunds(fee), (3500, None))
            period = fee_period(month)
            self.assertEqual((period['accrued_coin_hundredths'], period['reversed_coin_hundredths']), (3500, 0))
            for credit in credits:
                with self.subTest(unverified_credit=credit.pk), transaction.atomic():
                    Transaction.objects.filter(pk=credit.pk).update(status=Transaction.Status.FAILED)
                    self.assertEqual(fee_after_refunds(fee), (None, 'REFUND_EVIDENCE_UNVERIFIED'))
                    self.assertIn(order.pk, fee_period(month)['pending_accrual_order_ids'])
                    transaction.set_rollback(True)
            if not other_first:
                for receipt in receipts.filter(observed_at=original_reports[self.provider.pk].submitted_at):
                    with self.subTest(unverified_clock=receipt.operation), transaction.atomic():
                        SettlementClockEvidence.objects.filter(pk=receipt.pk).update(clock_evidence={})
                        self.assertEqual(fee_after_refunds(fee), (None, 'REFUND_EVIDENCE_UNVERIFIED'))
                        period = fee_period(month)
                        self.assertEqual((period['status'], period['net_coin_hundredths']), ('REVIEW', None))
                        self.assertIn(order.pk, period['pending_accrual_order_ids'])
                        transaction.set_rollback(True)
                self.assertEqual(fee_after_refunds(fee), (3500, None))

    def test_verified_zero_share_stays_distinct_from_missing_income_evidence(self):
        from engagement.confirmation import process_order

        self.service.commission_rate = 100
        self.service.save(update_fields=['commission_rate'])
        order = self.ready_order()
        self.apply(order)
        self.submit_completion(order, self.other, order.in_service_at + timedelta(hours=2))
        order.refresh_from_db()
        for provider in (self.provider, self.other):
            self.approve_original_report(order.provider_reports.get(provider=provider), provider,
                                         order.completed_at + timedelta(minutes=5))

        order.refresh_from_db()
        due = order.consumption_ready_at
        with flow.settlement_time(due - timedelta(seconds=1)):
            self.assert_seat_display(order, self.provider, status='WAITING', expected=0, posted_at=None)
        with flow.settlement_time(due):
            process_order(order.pk)
            self.assert_seat_display(order, self.provider, status='SETTLED', expected=0, posted_at=due)
            self.assert_seat_display(order, self.other, status='SETTLED', expected=0, posted_at=due)
        self.assertFalse(order.transactions.filter(tx_type=Transaction.TxType.INCOME).exists())
        self.assertEqual(order.transactions.get(tx_type=Transaction.TxType.SHOP_INCOME).amount, 35000)



@skipUnless('store_b' in settings.DATABASES, 'requires isolated two-store databases')
@override_settings(LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['sl.esports.club', 'xa.esports.club'],
                   EARLY_COMPLETION_HOURS_ENABLED=True, ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
class DualHourlyStoreIsolationTest(APITransactionTestCase):
    first_alias = 'store_a' if settings.ISOLATED_CONTROL_PLANE else 'default'
    databases = {'default', first_alias, 'store_b'} if 'store_b' in settings.DATABASES else {'default'}

    @staticmethod
    def store_order(slug, alias, *, order_id=890030):
        from club_accounts.models import ClubAccount
        from club_accounts.tokens import issue_account_tokens
        from stores.context import resolve_store, store_context
        from stores.models import Store

        Store.objects.update_or_create(slug=slug, defaults={
            'name': slug, 'database_alias': alias, 'status': Store.Status.ACTIVE, 'initialized_at': timezone.now(),
        })
        store = resolve_store(slug)
        with store_context(store):
            boss = ClubAccount.objects.create_account(
                id=890010, username='hourly-isolation-boss', account_type='BOSS',
                nickname='预约验收老板', account_no='B890010')
            provider = ClubAccount.objects.create_account(
                id=890020, username='hourly-isolation-provider', account_type='PROVIDER',
                nickname='预约验收陪玩', account_no='P890020')
            service = make_service(price=10000, price_unit='小时')
            Order.objects.create(id=order_id, order_no=f'{slug}-isolation', service=service,
                customer_account=boss, provider_account=provider, amount=40000, original_amount=40000)
            return store, issue_account_tokens(boss)[0], issue_account_tokens(provider)[0]

    def test_tokens_from_the_other_store_cannot_read_confirm_or_refund_colliding_order(self):
        from stores.context import store_context

        first_store, boss_token, provider_token = self.store_order('shenglang', self.first_alias)
        other_store, other_boss_token, _ = self.store_order('xinan', 'store_b')
        url = '/api/orders/orders/890030/early-completion/hours/seats/1/'

        same_host = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + other_boss_token)
        self.assertEqual(same_host.get(url).status_code, 409)  # Its own existing order is out of the slice.
        crossed_boss = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + boss_token)
        crossed_provider = APIClient(HTTP_HOST='xa.esports.club', HTTP_AUTHORIZATION='Bearer ' + provider_token)
        self.assertEqual(crossed_boss.get(url).status_code, 401)
        self.assertEqual(crossed_boss.post(url, {
            'actual_seconds': 1800, 'client_request_id': 'crossed-boss',
        }, format='json').status_code, 401)
        self.assertEqual(crossed_provider.post(url + 'refund/', {
            'client_request_id': 'crossed-provider',
        }, format='json').status_code, 401)
        for store in (first_store, other_store):
            with store_context(store):
                order = Order.objects.get(pk=890030)
                self.assertEqual(order.order_no, f'{store.slug}-isolation')
                self.assertFalse(order.dual_hourly_agreements.exists())
                self.assertFalse(order.refund_records.exists())
                self.assertFalse(IdempotencyKey.objects.filter(request_id__startswith='crossed-').exists())
