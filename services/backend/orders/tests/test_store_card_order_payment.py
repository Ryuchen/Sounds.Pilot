import json
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from django.conf import settings
from django.db import IntegrityError, OperationalError, connections
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from coupons.models import Coupon, UserCoupon
from engagement.models import (
    ClubOperationConfig, ConsumptionConfirmation, LicenseRefundVipDecision, MemberProfile, PointFundingLot, PointLedger,
)
from orders.models import Order, OrderPointsRedemption, OrderRefund
from orders.refunds import RefundError
from orders.serializers import CreateOrderSerializer
from orders.services import refund_to_customer
from orders.settlement import SettlementError
from orders.tests.factories import make_console_user, make_promotion, make_provider, make_service, make_user
from orders.tests.test_release_flow import screenshot, settlement_time
from stores.context import store_context
from stores.db import transaction
from stores.license_benefits import check_new_benefits
from stores.license_features import change_feature
from wallet.models import (
    IdempotencyKey, ProviderReport, StoreCardOrderPayment, StoreCardOrderReturn, StoreReceiptClaim, Transaction,
    get_platform_wallet,
)
from wallet.receipts import fingerprint_for
from wallet.services import get_wallet
from wallet.store_card_bank import StoreCardBankEntry, lock_store_card_directory, verify_store_card_bank_reversal
from wallet.store_card_issuance import LICENSE_FEATURE
from wallet.store_card_models import review_store_card_tier, save_store_card_draft, set_store_card_tier_enabled
from wallet.test_store_card_issuance import OPENING_FEN, StoreCardIssuanceFixtures, store_card_test_settings


CARD_PATH = '/api/orders/store-card/create/'
ORDER_PATH = '/api/orders/create/'


@skipUnless(settings.ISOLATED_CONTROL_PLANE, 'requires separate directory and store databases')
@store_card_test_settings
@override_settings(KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, BROADCAST_ENABLED=False,
                   PROVIDER_WECHAT_GATE_ENABLED=False, DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=False,
                   ORDER_PLATFORM_SERVICE_FEE_ENABLED=False, WALLET_HUNDREDTHS_API_ENABLED=False)
class StoreCardOrderPaymentTest(StoreCardIssuanceFixtures, TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        super().setUp()
        self.set_feature_mode('FULL')
        self.prepare_card_order_owner()

    def prepare_card_order_owner(self):
        self.configure(threshold=600_000)
        self.sale = self.seed_opening(self.store, bank=True, price_rate=100)
        with store_context(self.store):
            self.opening = self.credit(self.sale, 'pilot-card-service-original-opening')
            self.card = self.opening.receipt.card
            self.buyer = make_user(username=self.sale.boss.username)
            self.account = get_or_create_account_for_legacy_user(self.buyer)
            self.assertEqual(self.account.pk, self.sale.boss.pk)
            self.wallet = get_wallet(account=self.account, user=self.buyer)
            self.wallet.balance = 7000
            self.wallet.save(update_fields=['balance'])
            self.wallet_lot = PointFundingLot.objects.create(
                account=self.account, source_key='pilot-control-prepaid', kind='PREPAID', remaining=7000,
            )
            self.service = make_service(pk=11, price=1000, service_type='COMPANION', provider_kind='COMPANION',
                                        commission_override=True, commission_rate=20)
            provider = make_provider(deposit_mode='CASH', deposit_paid=40000)
            self.provider = get_or_create_account_for_legacy_user(provider)
            provider.escort_profile.account = self.provider
            provider.escort_profile.save(update_fields=['account'])
            ClubOperationConfig.objects.update_or_create(pk=1, defaults={'points_enabled': False})
            self.bearer = 'Bearer ' + issue_account_tokens(self.account)[0]

    def test_store_card_resolve_replay_conflicts_seal_and_cross_store_isolation(self):
        client = self.boss_http()
        payload = self.payload()
        body = {'client_request_id': payload['client_request_id'], 'payload': payload}
        url = CARD_PATH + 'resolve/'
        paid = self.pay()
        self.assertEqual((paid.status_code, paid.data['code']), (200, 0), paid.data)
        response = client.post(url, body, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data'], {'status': 'COMMITTED', 'fundResult': paid.data})
        tampered = client.post(url, {
            'client_request_id': payload['client_request_id'],
            'payload': self.payload(expected_amount=1001),
        }, format='json')
        self.assertEqual((tampered.status_code, tampered.data['errorCode']), (409, 'REQUEST_ID_CONFLICT'))
        wrong_path = client.post(ORDER_PATH + 'resolve/', body, format='json')
        self.assertEqual((wrong_path.status_code, wrong_path.data['errorCode']), (409, 'REQUEST_ID_CONFLICT'))
        wrong_store = self.make_store('xinan', 'store_b')
        denied = self.boss_http(store=wrong_store).post(url, body, format='json')
        self.assertEqual(denied.status_code, 401, denied.data)
        seal_payload = self.payload(client_request_id='seal-card-unused')
        sealed = client.post(url, {
            'client_request_id': seal_payload['client_request_id'], 'payload': seal_payload,
        }, format='json')
        self.assertEqual((sealed.status_code, sealed.data['data']), (200, {'status': 'SEALED'}))
        blocked = self.pay(client_request_id='seal-card-unused')
        self.assertEqual((blocked.status_code, blocked.data['errorCode']), (409, 'FUND_REQUEST_SEALED'))
        with store_context(self.store):
            self.assertEqual(StoreCardOrderPayment.objects.count(), 1)
            self.assertEqual(Order.objects.count(), 1)
            self.assert_wallet_unchanged()

    def payload(self, **overrides):
        return {
            'service_id': self.service.pk, 'provider_id': self.provider.pk, 'dispatch_mode': 'BOSS_SELECT',
            'game_rounds': 1, 'expected_amount': 1000, 'coin_units_per_coin': 10,
            'client_request_id': 'pilot-card-service-order-a', 'card_id': self.card.pk,
        } | overrides

    def boss_http(self, *, store=None, bearer=None):
        host = 'xa.esports.club' if (store or self.store).slug == 'xinan' else 'sl.esports.club'
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=bearer or self.bearer)

    def pay(self, *, store=None, bearer=None, **overrides):
        return self.boss_http(store=store, bearer=bearer).post(CARD_PATH, self.payload(**overrides), format='json')

    def assert_wallet_unchanged(self):
        self.wallet.refresh_from_db()
        self.wallet_lot.refresh_from_db()
        self.assertEqual((self.wallet.balance, self.wallet_lot.remaining), (7000, 7000))
        self.assertFalse(Transaction.objects.filter(wallet=self.wallet, order__isnull=False).exists())

    def open_neighbor_card(self):
        with store_context(self.store):
            neighbor = self.seed_bank_payment(self.sale.clerk, self.sale.registrar, self.account, self.sale.tier,
                                              'PILOT-CARD-SERVICE-NEIGHBOR', OPENING_FEN)
            return self.credit(neighbor, 'pilot-card-service-other-opening').receipt.card

    def card_paid_order(self):
        response = self.pay()
        self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
        with store_context(self.store):
            return Order.objects.get(pk=response.data['data']['id'])

    def staff_http(self, permissions):
        with store_context(self.store):
            user = make_console_user(permissions)
            account = get_or_create_account_for_legacy_user(user)
            user.admin_membership.account = account
            user.admin_membership.save(update_fields=['account'])
            token = issue_account_tokens(account)[0]
        return APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

    def credit_request(self, sale, request_id):
        with store_context(self.store):
            token = issue_account_tokens(sale.clerk)[0]
        client = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
        return lambda: client.post('/api/admin/store-card-funding/post/', {
            'trade_no': sale.proof.trade_no, 'receipt_version': sale.proof.version,
            'policy_version': 1, 'client_request_id': request_id,
        }, format='json')

    def on_bank_connection(self, operation, *, observe_alias=None, observer=None):
        try:
            with connections[observe_alias].execute_wrapper(observer) if observer else nullcontext():
                return operation()
        finally:
            connections[self.store.database_alias].close()
            connections['default'].close()

    def complete_and_approve(self, order):
        with store_context(self.store):
            bearer = 'Bearer ' + issue_account_tokens(self.provider)[0]
        provider_http = self.boss_http(bearer=bearer)
        staff = self.staff_http(['report:view', 'report:audit', 'order:view', 'order:settle'])
        self.approve_fulfilled_order(order, provider_http, staff)

    def approve_fulfilled_order(self, order, provider_http, staff, *, after_start=None):
        case_id = None
        for action, field in (('start', 'entry_image'), ('complete', 'completion_image')):
            response = provider_http.post(f'/api/orders/orders/{order.pk}/{action}/',
                                          {field: screenshot(), 'client_request_id': f'card-order-{action}'},
                                          format='multipart')
            self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
            if action == "start" and after_start:
                case_id = after_start()
        with store_context(self.store):
            report = ProviderReport.objects.get(order=order)
        response = provider_http.post(f'/api/wallet/reports/{report.pk}/images/',
                                      {'kind': 'RESULT', 'image': screenshot()}, format='multipart')
        self.assertEqual(response.data['code'], 0, response.data)
        response = provider_http.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        response = staff.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json')
        self.assertEqual(response.data['code'], 0, response.data)

        return case_id

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       PAYROLL_REFUND_ACCOUNTING_ENABLED=True,
                       ORDER_SETTLEMENT_MODE="REPORT_APPROVAL", REQUIRE_ORDER_EVIDENCE_IMAGES=True)
    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_discounted_card_first_negotiated_partial_return(self):
        change_feature(self.token, tier="BASIC", feature="VIP_GROWTH", mode="FULL")
        self.assert_card_partial_return(discounted=True)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       PAYROLL_REFUND_ACCOUNTING_ENABLED=True,
                       ORDER_SETTLEMENT_MODE="REPORT_APPROVAL", REQUIRE_ORDER_EVIDENCE_IMAGES=True)
    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_completed_service_first_negotiated_partial_return(self):
        from orders.models import NegotiationExecution

        change_feature(self.token, tier="BASIC", feature="VIP_GROWTH", mode="FULL")
        first_store = self.store
        first_run = self.assert_card_partial_return(check_owner_history=True)
        with patch.object(self, "store", self.make_store("xinan", "store_b")):
            self.prepare_card_order_owner()
            second_run = self.assert_card_partial_return(check_owner_history=True)
            self.assertEqual(self.boss_http(store=first_store).get(
                f'/api/wallet/store-cards/{self.card.pk}/').status_code, 401)
        self.assertEqual(first_run, second_run)
        with store_context(first_store):
            self.assertEqual(NegotiationExecution.objects.count(), 1)

    def assert_card_partial_return(self, *, check_owner_history=False, discounted=False):
        from engagement.confirmation import aftersale_deadline, process_order
        from engagement.services import completed_consumption
        from orders.models import NegotiationExecution

        if discounted:
            _, self.card = self.open_discounted_card()
            response = self.pay(expected_amount=950)
            self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
            with store_context(self.store):
                order = Order.objects.get(pk=response.data['data']['id'])
        else:
            order = self.card_paid_order()
        neighbor = self.open_neighbor_card()
        with store_context(self.store):
            provider = self.boss_http(bearer="Bearer " + issue_account_tokens(self.provider)[0])
        staff = self.staff_http(["order:view", "order:refund", "support:edit", "report:view", "report:audit",
                                 "order:settle"])

        def open_case():
            result = staff.post("/api/admin/aftersales/open-negotiation/", {
                "order_id": order.pk, "reason": "实际服务部分退款",
                "client_request_id": "card37-case", "affected_provider_account_ids": [self.provider.pk],
            }, format="json")
            self.assertEqual(result.data["code"], 0, result.data)
            return result.data["data"]["id"]

        case_id = self.approve_fulfilled_order(order, provider, staff, after_start=open_case)
        case_url = f"/api/admin/aftersales/{case_id}/"
        proposal_data = {
            "request_id": "card37-proposal", "expected_version": 0, "refund_units": 200,
            "provider_terms": [{"account_id": self.provider.pk, "retained_units": 600}],
            "explanation": "陪玩本单待结承担20店币",
        }
        created = staff.post(case_url + "negotiation-proposal/", proposal_data, format="json")
        self.assertEqual(created.data["code"], 0, created.data)
        proposal_id = created.data["data"]["id"]
        request = {"proposal_id": proposal_id, "client_request_id": "card37-execute"}
        execution_url = case_url + "negotiation-execution/"
        not_found = staff.get(execution_url, request)
        self.assertEqual(not_found.data["data"]["status"], "NOT_FOUND")
        decision_url = f"/api/orders/orders/{order.pk}/negotiation-proposal/"
        decision_data = {"proposal_id": proposal_id, "accepted": True}
        boss_accepted = self.boss_http(bearer=self.bearer).post(decision_url, decision_data, format="json")
        self.assertEqual(boss_accepted.data["code"], 0, boss_accepted.data)
        denied = staff.post(execution_url, request, format="json")
        self.assertGreaterEqual(denied.status_code, 400, denied.data)
        with store_context(self.store):
            self.assertFalse(order.refund_records.exists())
        accepted = provider.post(decision_url, decision_data, format="json")
        self.assertEqual(accepted.data["code"], 0, accepted.data)
        with patch("orders.store_card_refund.NegotiationExecution.objects.create",
                   side_effect=ValueError("test rollback after card posting")):
            aborted = staff.post(execution_url, request, format="json")
        self.assertGreaterEqual(aborted.status_code, 400, aborted.data)
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 - (9_500 if discounted else 10_000))
            self.assertFalse(StoreCardOrderReturn.objects.exists())
            self.assertFalse(order.refund_records.exists())
            self.assertTrue(order.aftersales.filter(status="OPEN").exists())
        with self.paused_card_wallet_book():
            blocked = staff.post(execution_url, request, format='json')
        self.assertEqual((blocked.status_code, blocked.data['errorCode']), (503, 'WALLET_BOOK_WRITE_PAUSED'), blocked.data)
        posted = staff.post(execution_url, request, format="json")
        self.assertEqual(posted.data["code"], 0, posted.data)
        self.assert_card_paused_replay(staff, execution_url, request, posted.data["data"])
        case_result = self.boss_http().get(f"/api/orders/orders/{order.pk}/aftersale/")
        self.assertEqual(case_result.status_code, 200, case_result.data)
        self.assertEqual(case_result.data["data"]["id"], case_id)
        self.assertEqual(case_result.data["data"]["status"], "PARTIALLY_REFUNDED")
        self.assertEqual(case_result.data["data"]["confirmed_termination_provider_ids"], [self.provider.pk])
        self.assertEqual((case_result.data["data"]["refunded_amount"],
                          case_result.data["data"]["coin_units_per_coin"]), (200, 10))
        with store_context(self.store):
            self.assertIsNone(order.providers.get().released_at)

        self.assertEqual(posted.data["data"]["returned_hundredths"], 2_000)
        wrong_number = staff.post(execution_url, request | {"client_request_id": "card37-other"}, format="json")
        self.assertGreaterEqual(wrong_number.status_code, 400, wrong_number.data)
        for replay in (staff.post(execution_url, request, format="json"), staff.get(execution_url, request)):
            self.assertEqual(replay.data["data"], posted.data["data"])
        with store_context(self.store):
            order.refresh_from_db()
            self.card.refresh_from_db()
            neighbor.refresh_from_db()
            debit = order.store_card_payment
            receipt = NegotiationExecution.objects.get(refund__order=order)
            returned = receipt.store_card_return
            self.assertEqual((order.status, order.payment_status, order.amount), ("COMPLETED", "PARTIALLY_REFUNDED", 950 if discounted else 1000))
            self.assertEqual((returned.payment_id, returned.refund_id), (debit.pk, receipt.refund_id))
            self.assertEqual((debit.debited_hundredths, returned.returned_hundredths), (9_500 if discounted else 10_000, 2_000))
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 - (7_500 if discounted else 8_000))
            self.assertEqual(neighbor.principal_hundredths, OPENING_FEN * 10)
            self.assertIsNone(receipt.customer_transaction_id)
            with self.assertRaises(IntegrityError), transaction.atomic():
                NegotiationExecution.objects.filter(pk=receipt.pk).update(store_card_return=None)
            self.assertFalse(order.transactions.exists())
            share = receipt.shares.get()
            self.assertEqual((share.pending_deduction, share.retained_income, order.shop_income), (200, 600, 150 if discounted else 200))
            from django.utils import timezone
            from datetime import datetime, time
            from console.dictionary_models import BusinessDictionaryItem
            from console.payroll_calculation import plan_snapshot
            from console.payroll_models import SalaryActivity, SalaryAssignment, SalaryPlan
            from console.payroll_refund_performance import monthly_payment_refund_events
            from rest_framework.exceptions import ValidationError

            refund = receipt.refund
            month = timezone.localdate(debit.created_at).replace(day=1)
            events = monthly_payment_refund_events(month)
            self.assertEqual([(event['kind'], event['id'], event['account_id'], event['occurred_at'], event['amount_fen'])
                              for event in events],
                             [('PAYMENT', debit.pk, None, debit.created_at, 950 if discounted else 1000),
                              ('REFUND', receipt.refund_id, None, order.refunded_at, -200)])
            self.assertEqual(monthly_payment_refund_events(month, period_end=order.refunded_at), events[:1])
            later = timezone.localtime(refund.created_at).replace(day=28) + timedelta(days=4)
            next_month = later.date().replace(day=1)
            midnight = timezone.make_aware(datetime.combine(next_month, time.min))
            posting_time = midnight + timedelta(seconds=1)
            with transaction.atomic():
                OrderRefund.objects.filter(pk=refund.pk).update(created_at=midnight - timedelta(seconds=1))
                NegotiationExecution.objects.filter(pk=receipt.pk).update(
                    created_at=midnight, termination_processed_at=posting_time + timedelta(seconds=1))
                Order.objects.filter(pk=order.pk).update(refunded_at=posting_time)
                self.assertEqual(monthly_payment_refund_events(month), events[:1])
                self.assertEqual(monthly_payment_refund_events(next_month),
                                 [{**events[1], 'occurred_at': posting_time}])
                transaction.set_rollback(True)
            with transaction.atomic():
                Order.objects.filter(pk=order.pk).update(refunded_at=later)
                for affected in (month, next_month):
                    with self.assertRaisesRegex(ValidationError, '原返款时点待核对'):
                        monthly_payment_refund_events(affected)
                transaction.set_rollback(True)
            self.assertNotEqual(self.sale.clerk.pk, receipt.operator_id)
            owner = SalaryActivity.objects.create(kind='DISPATCH', account=self.sale.clerk, order=order,
                source_key=f'ORDER:{order.pk}', performed_at=debit.created_at,
                reason='隔离历史派单归属夹具', created_by=self.sale.clerk)
            self.assertEqual([event['account_id'] for event in monthly_payment_refund_events(month)],
                             [owner.account_id, owner.account_id])
            self.assertEqual(monthly_payment_refund_events(month, cutoff=order.refunded_at), events)
            position = BusinessDictionaryItem.objects.create(type='SALARY_POSITION', code='CARD37_PAYROLL',
                                                             name='卡实退工资核对')
            plan = SalaryPlan.objects.create(position=position, name='个人绩效', target_fen=1000,
                                             performance_fen=500, base_fen=1400)
            SalaryAssignment.objects.create(month=month, account=owner.account, plan=plan,
                                            plan_snapshot=plan_snapshot(plan), created_by=owner.account)
            preview = self.staff_http(['salary:view']).get('/api/admin/payroll/preview/', {'month': month.strftime('%Y-%m')})
            self.assertEqual(preview.status_code, 200, preview.data)
            line, = preview.data['data']['lines']
            self.assertEqual((line['account'], line['performance_basis_fen'], line['total_fen']),
                             (owner.account_id, 750 if discounted else 800, 1775 if discounted else 1800))
            self.assert_wallet_unchanged()
            ClubOperationConfig.objects.filter(pk=1).update(points_enabled=True)
            deadline = max(aftersale_deadline(order), order.consumption_ready_at)
            with settlement_time(deadline - timedelta(seconds=1)):
                self.assertFalse(process_order(order.pk))
            self.assertFalse(order.transactions.exists())
            with settlement_time(deadline):
                process_order(order.pk)
                self.assertFalse(process_order(order.pk))
            self.assertCountEqual(order.transactions.values_list("tx_type", "amount"), [("INCOME", 600), ("SHOP_INCOME", 150 if discounted else 200)])
            self.assert_card_fee(order, 10000, 8000, 80)
            credit = order.transactions.get(tx_type="INCOME")
            with self.assertRaises(IntegrityError), transaction.atomic():
                NegotiationExecution.objects.filter(pk=receipt.pk).update(customer_transaction=credit)
            confirmation = ConsumptionConfirmation.objects.get(order=order)
            self.assertEqual((confirmation.amount, confirmation.refunded_amount), (950 if discounted else 1000, 200))
            self.assertEqual(completed_consumption(self.account), 750 if discounted else 800)
            decision = LicenseRefundVipDecision.objects.get(order=order)
            self.assertEqual((decision.paid_units, decision.refunded_units, decision.outcome), (950 if discounted else 1000, 200, "ALLOW"))
            self.assertFalse(PointLedger.objects.filter(account=self.account).exists())
            print(f"{self.store.slug} {order.order_no} case={case_id} proposal={proposal_id} "
                  f"buyer={self.account.pk} provider={self.provider.pk} staff={receipt.operator_id} "
                  f"payment={debit.request.request_id} refund={request['client_request_id']} "
                  f"card={returned.payment.card_id} debit={debit.debited_hundredths} returned={returned.returned_hundredths} "
                  f"card_principal={returned.principal_before_hundredths}->{returned.principal_after_hundredths} "
                  f"provider={share.original_income}->{share.retained_income} shop={order.shop_income} "
                  f"net_sale={confirmation.amount - confirmation.refunded_amount} license={decision.outcome}")
        with override_settings(NEGOTIATION_REFUND_EXECUTION_ENABLED=False):
            self.assertEqual(staff.get(execution_url, request).data["data"], posted.data["data"])
            if check_owner_history:
                # History comparison places three additional orders, outside the single-order ROI sample.
                self.assert_owner_card_history(order, neighbor)
        return order.pk, case_id, proposal_id, returned.payment.card_id

    def assert_owner_card_history(self, order, neighbor):
        boss = self.boss_http()
        list_url = '/api/wallet/store-cards/'
        detail_url = f'{list_url}{self.card.pk}/'
        with store_context(self.store):
            ClubOperationConfig.objects.filter(pk=1).update(points_enabled=False)
        same_card_order = self.pay(client_request_id='card37-same-card-second-payment')
        self.assertEqual((same_card_order.status_code, same_card_order.data['code']), (200, 0), same_card_order.data)
        other_card_order = self.pay(card_id=neighbor.pk, client_request_id='card37-neighbor-payment')
        self.assertEqual((other_card_order.status_code, other_card_order.data['code']), (200, 0), other_card_order.data)
        ordinary_payload = self.payload(client_request_id='card37-ordinary-payment')
        del ordinary_payload['card_id']
        ordinary = boss.post(ORDER_PATH, ordinary_payload, format='json')
        self.assertEqual((ordinary.status_code, ordinary.data['code']), (200, 0), ordinary.data)

        def amounts(data):
            return data['consumed_amount'], data['refunded_amount']

        with (CaptureQueriesContext(connections[self.store.database_alias]) as queries,
              CaptureQueriesContext(connections['default']) as control_queries):
            detail = boss.get(detail_url)
            cards = boss.get(list_url)
        self.assertEqual((detail.status_code, cards.status_code), (200, 200))
        self.assertEqual((detail.data['data']['coin_units_per_coin'], detail.data['data']['balance'],
                          amounts(detail.data['data'])), (100, OPENING_FEN * 10 - 18_000, (20_000, 2_000)))
        self.assertEqual({row['card_id']: amounts(row) for row in cards.data['data']},
                         {self.card.pk: (20_000, 2_000), neighbor.pk: (10_000, None)})
        statements = [query['sql'].lstrip().upper() for query in (*queries, *control_queries)]
        self.assertFalse(any(sql.startswith(('INSERT ', 'UPDATE ', 'DELETE ', 'REPLACE '))
                             or 'FOR UPDATE' in sql or 'LOCK IN SHARE MODE' in sql for sql in statements))

        with store_context(self.store):
            refund = order.refund_records.get()
            request = order.store_card_payment.request
        self.assert_bad_card_history(boss, detail_url, OrderRefund, refund.pk, 'amount',
                                     refund.amount, refund.amount + 10, (20_000, None))
        original = request.response
        result = original['data']
        for damaged in ({}, original | {'code': False}, original | {'data': result | {
                'payment': result['payment'] | {'card_id': True}}}, original | {'data': result | {
                'id': float(result['id'])}}, original | {'data': result | {
                'amount': result['amount'] + 1}}, original | {'data': result | {
                'amount': float(result['amount'])}}):
            self.assert_bad_card_history(boss, detail_url, IdempotencyKey, request.pk, 'response',
                                         original, damaged, (None, None))

    def write_json_evidence(self, model, pk, field, value):
        # MySQL may skip a same-value JSON update because 880 equals 880.0
        # numerically, so first reset the column to an independent empty object,
        # then write the real evidence and read it back for strict comparison.
        rows = model.objects.filter(pk=pk)
        rows.update(**{field: {}})
        rows.update(**{field: value})
        stored = rows.values_list(field, flat=True).get()
        self.assertEqual(json.dumps(stored, sort_keys=True), json.dumps(value, sort_keys=True))

    def assert_bad_card_history(self, boss, url, model, pk, field, original, damaged, expected):
        json_evidence = isinstance(original, dict)
        with store_context(self.store):
            if json_evidence:
                self.write_json_evidence(model, pk, field, damaged)
            else:
                model.objects.filter(pk=pk).update(**{field: damaged})
        try:
            response = boss.get(url)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual((response.data['data']['consumed_amount'], response.data['data']['refunded_amount']),
                             expected)
        finally:
            with store_context(self.store):
                if json_evidence:
                    self.write_json_evidence(model, pk, field, original)
                else:
                    model.objects.filter(pk=pk).update(**{field: original})

    @contextmanager
    def paused_card_wallet_book(self):
        from wallet.models import WalletBookWriteGate

        alias = self.store.database_alias
        with store_context(self.store):
            WalletBookWriteGate.objects.update_or_create(pk=1,
                defaults={'paused': True, 'pause_request_id': 'card37-test-pause'})
        try:
            # SQLite exercises the real admission decision using a simulated gate lock.
            lock = (nullcontext() if connections[alias].vendor == 'mysql'
                    else patch('wallet.book_write_gate.lock_wallet_book_gate', return_value=(True, 'card37-test-pause')))
            with override_settings(WALLET_BOOK_WRITE_GATE_ENABLED=True), lock:
                yield
        finally:
            with store_context(self.store):
                WalletBookWriteGate.objects.filter(pk=1).update(paused=False)

    def assert_card_paused_replay(self, staff, url, request, expected):
        from django.test.utils import CaptureQueriesContext

        other_staff = self.staff_http(['order:view', 'order:refund'])
        with self.paused_card_wallet_book():
            self.assertEqual(staff.get(url, request).data['data'], expected)
            with CaptureQueriesContext(connections[self.store.database_alias]) as queries:
                replay = staff.post(url, request, format='json')
            self.assertEqual(replay.status_code, 200, replay.data)
            self.assertEqual(replay.data['data'], expected)
            self.assertFalse(any(query['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE '))
                                 for query in queries.captured_queries))
            changed = staff.post(url, request | {'client_request_id': 'changed-card37'}, format='json')
            self.assertEqual(changed.status_code, 400, changed.data)
            denied = other_staff.post(url, request, format='json')
            self.assertEqual(denied.status_code, 400, denied.data)

    @override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True)
    def test_completed_card_service_posts_original_provider_and_shop_amounts(self):
        from engagement.confirmation import aftersale_deadline, process_order

        change_feature(self.token, tier='BASIC', feature='VIP_GROWTH', mode='FULL')
        order = self.card_paid_order()
        neighbor = self.open_neighbor_card()
        with store_context(self.store):
            self.service.commission_rate = 55
            self.service.save(update_fields=['commission_rate'])
            ClubOperationConfig.objects.filter(pk=1).update(points_enabled=True)
        self.complete_and_approve(order)
        with store_context(self.store):
            order.refresh_from_db()
            deadline = max(aftersale_deadline(order), order.consumption_ready_at)
            self.assertIsNone(order.settled_at)
            with settlement_time(deadline - timedelta(seconds=1)):
                self.assertFalse(process_order(order.pk))
            self.assertFalse(order.transactions.exists())
            request_id = order.store_card_payment.request_id
            fund_result = IdempotencyKey.objects.get(pk=request_id).response
            IdempotencyKey.objects.filter(pk=request_id).update(response=None)
            with settlement_time(deadline), self.assertRaisesRegex(SettlementError, '实扣凭证不一致'):
                process_order(order.pk)
            self.assertFalse(order.transactions.exists())
            IdempotencyKey.objects.filter(pk=request_id).update(response=fund_result)
            with settlement_time(deadline):
                process_order(order.pk)
                self.assertFalse(process_order(order.pk))
            order.refresh_from_db()
            self.assertEqual(order.settled_at, deadline)
            self.assertEqual(order.consumption_confirmed_at, deadline)
            self.assertEqual(ConsumptionConfirmation.objects.get(order=order).amount, order.amount)
            self.assertEqual(LicenseRefundVipDecision.objects.get(order=order).outcome, 'ALLOW')
            self.assertFalse(PointLedger.objects.filter(account=self.account).exists())
            self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'PAID'))
            self.assertEqual(get_wallet(account=self.provider).balance, 800)
            self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').wallet_id, get_platform_wallet().pk)
            self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'),
                                  [('INCOME', 800), ('SHOP_INCOME', 200)])
            self.card.refresh_from_db()
            neighbor.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 - 10_000)
            self.assertEqual(neighbor.principal_hundredths, OPENING_FEN * 10)
            self.assert_wallet_unchanged()

    @override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True)
    def test_vip_disabled_at_payment_does_not_award_after_store_enables_it(self):
        from engagement.confirmation import aftersale_deadline, process_order
        change_feature(self.token, tier='BASIC', feature='VIP_GROWTH', mode='FULL')
        with store_context(self.store):
            ClubOperationConfig.objects.filter(pk=1).update(vip_enabled=False)
        order = self.card_paid_order()
        self.complete_and_approve(order)
        with store_context(self.store):
            ClubOperationConfig.objects.filter(pk=1).update(vip_enabled=True, points_enabled=True)
            order.refresh_from_db()
            deadline = max(aftersale_deadline(order), order.consumption_ready_at)
            with settlement_time(deadline):
                self.assertFalse(process_order(order.pk))
            order.refresh_from_db()
            self.assertEqual(order.funding_benefits_resolved_at, deadline)
            self.assertEqual(order.settled_at, deadline)
            self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
            self.assertFalse(LicenseRefundVipDecision.objects.filter(order=order).exists())
            self.assertFalse(PointLedger.objects.filter(account=self.account).exists())
            self.assert_wallet_unchanged()

    @override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True)
    def test_unknown_growth_keeps_payout_and_review_uses_original_card_receipt(self):
        from engagement.confirmation import aftersale_deadline, process_order
        from engagement.models import LicenseRefundVipReview
        change_feature(self.token, tier='BASIC', feature='VIP_GROWTH', mode='FULL')
        order = self.card_paid_order()
        self.complete_and_approve(order)
        with store_context(self.store):
            order.refresh_from_db()
            deadline = max(aftersale_deadline(order), order.consumption_ready_at)
            with settlement_time(deadline), patch('stores.license_snapshot.business_status',
                    side_effect=OperationalError('isolated License read unavailable')):
                process_order(order.pk)
            decision = LicenseRefundVipDecision.objects.get(order=order, outcome='UNKNOWN')
            self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
            original_credits = list(order.transactions.order_by('pk').values())
            self.assertCountEqual([row['amount'] for row in original_credits], [800, 200])
            payment = StoreCardOrderPayment.objects.get(order=order)
            original_response = payment.request.response
            damaged = {**original_response, 'data': {**original_response['data'],
                'card_benefits': {'vip_enabled': False, 'points_enabled': False}}}
            IdempotencyKey.objects.filter(pk=payment.request_id).update(response=damaged)
        url = f'/api/admin/platform/store-management/{self.store.pk}/license-vip-review/{decision.pk}/resolve'
        body = {'request_id': str(uuid4()), 'outcome': 'ALLOW', 'reason': '按本店原卡扣款与已入账分账核对'}
        platform = self.platform_client()
        denied = platform.post(url, body, format='json')
        self.assertEqual(denied.status_code, 409, denied.data)
        with store_context(self.store):
            self.assertFalse(LicenseRefundVipReview.objects.filter(decision=decision).exists())
            IdempotencyKey.objects.filter(pk=payment.request_id).update(response=original_response)
        accepted = platform.post(url, body, format='json')
        self.assertEqual((accepted.status_code, accepted.data['code']), (200, 0), accepted.data)
        with store_context(self.store):
            self.assertTrue(LicenseRefundVipReview.objects.get(decision=decision).vip_applied)
            self.assertEqual(list(order.transactions.order_by('pk').values()), original_credits)
            self.assertFalse(PointLedger.objects.filter(account=self.account).exists())
            self.assert_wallet_unchanged()


    @override_settings(PRESTART_HANDOFF_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                       REQUIRE_ORDER_EVIDENCE_IMAGES=True)
    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_original_price_card_pays_only_confirmed_replacement_in_each_store(self):
        original_store = self.store
        for store in (original_store, self.make_store('xinan', 'store_b')):
            with self.subTest(store=store.slug), patch.object(self, 'store', store):
                if store != original_store:
                    self.prepare_card_order_owner()
                returning = store != original_store
                with self.settings(PROVIDER_LIFECYCLE_INTEGRATION_ENABLED=returning,
                                   PRESTART_HANDOFF_NOTICE_RECOVERY_ENABLED=returning):
                    self.assert_original_card_handoff_settlement(original_store, returning=returning)

    def assert_original_card_handoff_settlement(self, original_store, *, returning):
        from engagement.confirmation import aftersale_deadline, process_order

        change_feature(self.token, tier='BASIC', feature='VIP_GROWTH', mode='FULL')
        with store_context(self.store):
            ClubOperationConfig.objects.filter(pk=1).update(vip_enabled=True)
        order = self.card_paid_order()
        with store_context(self.store):
            debit = order.store_card_payment
            initial_result = debit.request.response
            self.assertTrue(initial_result['data']['card_benefits']['vip_enabled'])
            initial_confirmation = order.funding_confirmation
            first_assignment = order.providers.get()
            replacement = make_provider(deposit_mode='CASH', deposit_paid=40000)
            alternate = get_or_create_account_for_legacy_user(replacement)
            replacement.escort_profile.account = alternate
            replacement.escort_profile.save(update_fields=['account'])
            candidates = [self.provider, alternate, self.provider] if returning else [self.provider, alternate]
            target = candidates[-1]
            previous_http = self.boss_http(bearer='Bearer ' + issue_account_tokens(candidates[-2])[0])
            replacement_bearer = 'Bearer ' + issue_account_tokens(target)[0]
            replacement_http = self.boss_http(bearer=replacement_bearer)
            self.service.commission_rate = 30
            self.service.save(update_fields=['commission_rate'])

        staff = self.staff_http(['report:view', 'report:audit', 'order:view', 'order:dispatch', 'order:settle'])
        edges = [(old.pk, new.pk) for old, new in zip(candidates, candidates[1:])]
        for index, (old_id, new_id) in enumerate(edges):
            if index:
                with store_context(self.store):
                    self.service.commission_rate = 40
                    self.service.save(update_fields=['commission_rate'])
            transfer = staff.post(f'/api/admin/orders/{order.pk}/transfer/', {
                'reason': '原价卡单开工前改派', 'transfers': [{'old_provider_id': old_id, 'new_provider_id': new_id}],
            }, format='json')
            self.assertEqual(transfer.data['code'], 0, transfer.data)
        blocked = previous_http.post(f'/api/orders/orders/{order.pk}/start/',
            {'entry_image': screenshot(), 'client_request_id': 'former-provider-start'}, format='multipart')
        self.assertNotEqual(blocked.data['code'], 0, blocked.data)
        if self.store != original_store:
            wrong_store = self.boss_http(store=original_store, bearer=replacement_bearer)
            denied = wrong_store.post(f'/api/orders/orders/{order.pk}/start/',
                {'entry_image': screenshot(), 'client_request_id': 'neighbor-provider-start'}, format='multipart')
            self.assertIn(denied.status_code, (401, 403), denied.data)
        replay = self.pay()
        self.assertEqual(replay.data.get('fundResult'), initial_result, replay.data)
        with store_context(self.store):
            self.service.commission_rate = 55
            self.service.save(update_fields=['commission_rate'])
            ClubOperationConfig.objects.filter(pk=1).update(vip_enabled=False)
        self.approve_fulfilled_order(order, replacement_http, staff)
        with store_context(self.store):
            order.refresh_from_db()
            handoffs = order.prestart_handoffs.order_by('pk')
            inactive = order.providers.get(provider_account=candidates[-2])
            active = order.providers.get(provider_account=target)
            payout = 600 if returning else 700
            self.assertEqual(list(handoffs.values_list('old_provider_id', 'new_provider_id')), edges)
            self.assertIsNotNone(inactive.released_at)
            self.assertEqual((inactive.settlement_base, inactive.provider_income, active.provider_income),
                             (0, 0, payout))
            if returning:
                self.assertEqual((active.pk, active.provider_business_cycle),
                                 (first_assignment.pk, first_assignment.provider_business_cycle))
            self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'PAID'))
            self.assertIsNone(order.settled_at)
            self.assertFalse(order.transactions.exists())
            print(self.store.slug, order.order_no, debit.request.request_id, 'COMPLETED/PAID', 'unsettled',
                  f'handoffs={edges}', flush=True)
            deadline = max(aftersale_deadline(order), order.consumption_ready_at)
            event = order.transfer_limit_seats.get().events.order_by('sequence').first()
            with settlement_time(deadline):
                old_account_id = event.old_account_id
                event.old_account_id = self.account.pk
                event.save(update_fields=['old_account'])
                with self.assertRaisesRegex(SettlementError, '服务前改派原分账待核对'):
                    process_order(order.pk)
                self.assertFalse(order.transactions.exists())
                event.old_account_id = old_account_id
                event.save(update_fields=['old_account'])
                if returning:
                    first, second = list(handoffs)
                    original_snapshot = second.old_snapshot
                    self.assertEqual(first.new_snapshot['provider_business_cycle'], inactive.provider_business_cycle)
                    self.assertEqual(original_snapshot['provider_business_cycle'], inactive.provider_business_cycle)
                    second.old_snapshot = original_snapshot | {'provider_business_cycle': inactive.provider_business_cycle + 1}
                    second.save(update_fields=['old_snapshot'])
                    self.assertEqual(second.new_snapshot['provider_business_cycle'], active.provider_business_cycle)
                    with self.assertRaisesRegex(SettlementError, '服务前改派原分账待核对'):
                        process_order(order.pk)
                    self.assertFalse(order.transactions.exists())
                    second.old_snapshot = original_snapshot
                    second.save(update_fields=['old_snapshot'])
                process_order(order.pk)
                self.assertFalse(process_order(order.pk))
            order.refresh_from_db()
            self.card.refresh_from_db()
            debit.request.refresh_from_db()
            self.assertEqual(order.settled_at, deadline)
            self.assertEqual(order.funding_benefits_resolved_at, deadline)
            self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
            self.assertFalse(LicenseRefundVipDecision.objects.filter(order=order).exists())
            self.assert_card_fee(order, 10000, 10000, 100)
            self.assertEqual(order.funding_confirmation, initial_confirmation)
            self.assertEqual(debit.request.response, initial_result)
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 - 10_000)
            self.assertFalse(order.transactions.filter(wallet__account=candidates[-2]).exists())
            self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'),
                                  [('INCOME', payout), ('SHOP_INCOME', 1000 - payout)])
            self.assertEqual(order.transactions.get(tx_type='INCOME').wallet.account_id, target.pk)
            self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').wallet_id, get_platform_wallet().pk)
            self.assert_wallet_unchanged()
            print(self.store.slug, self.sale.proof.trade_no, f'card={self.card.pk}', order.order_no,
                  debit.request.request_id, f'debit={debit.pk}', f'handoffs={edges}', 'settled',
                  f'exited={candidates[-2].pk}:0', f'active={target.pk}:{payout}',
                  f'shop={1000 - payout} tenths', 'vip_off_no_consumption', flush=True)

    @override_settings(PRESTART_HANDOFF_ENABLED=True)
    def test_original_price_card_rejects_fixed_handoff_before_any_seat_write(self):
        from orders.transfer_limit import record_locked

        order = self.card_paid_order()
        with store_context(self.store):
            replacement = make_provider(deposit_mode='CASH', deposit_paid=40000)
            target = get_or_create_account_for_legacy_user(replacement)
            replacement.escort_profile.account = target
            replacement.escort_profile.save(update_fields=['account'])
            self.service.commission_type = 'FIXED'
            self.service.commission_fixed = 250
            self.service.save(update_fields=['commission_type', 'commission_fixed'])
            order_before = Order.objects.filter(pk=order.pk).values().get()
            assignments_before = list(order.providers.order_by('pk').values())
            logs_before = list(order.status_logs.order_by('pk').values())
            debit_before = StoreCardOrderPayment.objects.filter(order=order).values().get()
            receipt_before = IdempotencyKey.objects.filter(pk=debit_before['request_id']).values().get()
            card_before = self.card.order_payments.get().principal_after_hundredths

        staff = self.staff_http(['order:view', 'order:dispatch'])
        with patch('orders.transfer_limit.record_locked', wraps=record_locked) as record_seat:
            response = staff.post(f'/api/admin/orders/{order.pk}/transfer/', {
                'reason': '接替规则已改为固定抽成', 'transfers': [{'old_provider_id': self.provider.pk,
                                                               'new_provider_id': target.pk}],
            }, format='json')
        print(self.store.slug, order.order_no, self.payload()['client_request_id'], response.status_code,
              response.data['code'], response.data.get('msg'), f'seat_writes={record_seat.call_count}', flush=True)
        self.assertIn('原价店存卡服务前改派只支持比例抽成', response.data['msg'])
        record_seat.assert_not_called()
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(Order.objects.filter(pk=order.pk).values().get(), order_before)
            self.assertEqual(list(order.providers.order_by('pk').values()), assignments_before)
            self.assertEqual(list(order.status_logs.order_by('pk').values()), logs_before)
            self.assertFalse(order.prestart_handoffs.exists())
            self.assertFalse(order.transfer_limit_seats.exists())
            self.assertFalse(order.transactions.exists())
            self.assertEqual(StoreCardOrderPayment.objects.filter(order=order).values().get(), debit_before)
            self.assertEqual(IdempotencyKey.objects.filter(pk=debit_before['request_id']).values().get(), receipt_before)
            self.assertEqual(self.card.principal_hundredths, card_before)
            self.assert_wallet_unchanged()
        replay = self.pay()
        self.assertEqual(replay.data.get('fundResult'), receipt_before['response'], replay.data)

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL')
    def test_staff_prestart_full_refund_restores_only_the_paid_card_once(self):
        from orders.models import OrderStatusLog

        order = self.card_paid_order()
        neighbor = self.open_neighbor_card()
        staff = self.staff_http(['order:view', 'order:refund'])
        url = f'/api/admin/orders/{order.pk}/refund/'
        data = {'reason': '隔离验收开工前全退', 'client_request_id': 'pilot-card-service-prestart-refund'}
        denied = self.staff_http(['order:view']).post(url, data, format='json')
        self.assertIn(denied.status_code, (401, 403), denied.data)
        boss = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=self.bearer)
        denied = boss.post(f'/api/orders/orders/{order.pk}/cancel/', {'client_request_id': 'card-boss-cannot-cancel'},
                           format='json')
        self.assertNotEqual(denied.data['code'], 0, denied.data)
        quote = staff.get(f'/api/admin/orders/{order.pk}/refund-preview/')
        self.assertEqual(quote.data['code'], 0, quote.data)
        self.assertTrue(quote.data['data']['eligible'])
        self.assertEqual(quote.data['data']['refund_amount'], 1000)
        data['plan_token'] = quote.data['data']['plan_token']
        partial = staff.post(url, data | {'refund_amount': 500}, format='json')
        self.assertEqual(partial.data['errorCode'], 'REFUND_PARTIAL_UNSETTLED', partial.data)
        first = staff.post(url, data, format='json')
        self.assertEqual((first.status_code, first.data['code']), (200, 0), first.data)
        with store_context(self.store):
            self.assert_card_fee(order, 10000, 0, 0)
            reversal = self.record_reversal(self.sale, 'PILOT-CARD-SERVICE-REFUNDED-THEN-BANK-REVERSED')
            verify_store_card_bank_reversal(self.sale.clerk, **self.confirm_fields(reversal))
            self.sale.proof.refresh_from_db()
            self.assertEqual(self.sale.proof.status, 'REVERSED')
        replay = staff.post(url, data, format='json')
        self.assertEqual((replay.status_code, replay.data['code']), (200, 0), replay.data)
        def pre_negotiation_schema(execute, sql, params, many, context):
            self.assertNotIn('STORE_CARD_RETURN_ID', sql.upper())
            return execute(sql, params, many, context)

        history_url = f'/api/wallet/store-cards/{self.card.pk}/'
        with connections[self.store.database_alias].execute_wrapper(pre_negotiation_schema):
            history = boss.get(history_url)
            self.assertEqual(history.status_code, 200, history.data)
            self.assertEqual((history.data['data']['consumed_amount'], history.data['data']['refunded_amount']),
                             (10_000, 10_000))
            with store_context(self.store):
                order.refresh_from_db()
                log = order.status_logs.get(action=OrderStatusLog.Action.REFUND)
            self.assert_bad_card_history(boss, history_url, Order, order.pk, 'refunded_at',
                                         order.refunded_at, None, (10_000, None))
            self.assert_bad_card_history(boss, history_url, OrderStatusLog, log.pk, 'reason',
                                         log.reason, '不匹配的退款经办日志', (10_000, None))
        changed = staff.post(url, data | {'reason': '同号改了退款意图'}, format='json')
        self.assertEqual(changed.data['errorCode'], 'REFUND_REQUEST_CONFLICT', changed.data)
        with store_context(self.store):
            self.card.refresh_from_db()
            neighbor.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10)
            self.assertEqual(neighbor.principal_hundredths, OPENING_FEN * 10)
            order.refresh_from_db()
            refund = order.refund_records.get()
            self.assertEqual((order.status, order.payment_status, refund.amount), ('CANCELLED', 'REFUNDED', 1000))
            self.assertEqual(refund.client_request_id, data['client_request_id'])
            self.assertIsNone(refund.customer_transaction_id)
            returned = StoreCardOrderReturn.objects.get(refund=refund)
            self.assertEqual((returned.payment_id, returned.payment.card_id), (order.store_card_payment.pk, self.card.pk))
            self.assertEqual((returned.principal_before_hundredths, returned.returned_hundredths,
                              returned.principal_after_hundredths), (OPENING_FEN * 10 - 10_000, 10_000, OPENING_FEN * 10))
            self.assertFalse(order.transactions.exists())
            self.assert_wallet_unchanged()

    @skipUnless(connections['default'].vendor == 'mysql', 'requires independent MySQL reader and writer')
    def test_owner_card_history_snapshot_survives_adjacent_refund_commit(self):
        from wallet.store_card_owner_read import _card_snapshot

        order = self.card_paid_order()
        staff = self.staff_http(['order:view', 'order:refund'])
        refund_url = f'/api/admin/orders/{order.pk}/refund/'
        quote = staff.get(f'/api/admin/orders/{order.pk}/refund-preview/')
        self.assertEqual(quote.data['code'], 0, quote.data)
        fields = {'reason': '读取卡历史期间并发全退', 'client_request_id': 'card-history-adjacent-return',
                  'plan_token': quote.data['data']['plan_token']}
        detail_url = f'/api/wallet/store-cards/{self.card.pk}/'
        boss = self.boss_http()

        def post_refund():
            return self.on_bank_connection(lambda: staff.post(refund_url, fields, format='json'))

        with ThreadPoolExecutor(max_workers=1) as pool:
            def refund_after_card_selected(card):
                result = pool.submit(post_refund).result(timeout=8)
                self.assertEqual((result.status_code, result.data['code']), (200, 0), result.data)
                return _card_snapshot(card)

            with patch('wallet.store_card_owner_read._card_snapshot', side_effect=refund_after_card_selected) as read:
                before = boss.get(detail_url)
            read.assert_called_once()
        after = boss.get(detail_url)
        self.assertEqual((before.status_code, after.status_code), (200, 200))
        observed = [(item.data['data']['balance'], item.data['data']['consumed_amount'],
                     item.data['data']['refunded_amount']) for item in (before, after)]
        self.assertEqual(observed, [(OPENING_FEN * 10 - 10_000, 10_000, None),
                                    (OPENING_FEN * 10, 10_000, 10_000)])

    def test_new_refund_with_reversed_opening_waits_for_finance_and_keeps_history(self):
        order = self.card_paid_order()
        with store_context(self.store):
            self.record_reversal(self.sale, 'PILOT-CARD-SERVICE-HOLD-BEFORE-REFUND', paid_fen=100)
        staff = self.staff_http(['order:view', 'order:refund'])
        denied = staff.post(f'/api/admin/orders/{order.pk}/refund/', {
            'reason': '隔离验收冲正后返款待核', 'client_request_id': 'pilot-card-service-held-refund',
        }, format='json')
        self.assertEqual((denied.status_code, denied.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'), denied.data)
        self.assertIn('银行冲正待财务核对', denied.data['msg'])
        original = self.pay()
        self.assertEqual(original.data['errorCode'], 'FUND_ALREADY_PROCESSED')
        self.assertEqual(original.data['fundResult']['data']['id'], order.pk)
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 - 10_000)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(StoreCardOrderReturn.objects.exists())
            self.assertFalse(order.transactions.exists())
            self.assert_wallet_unchanged()

    def test_refund_preview_binds_store_even_with_identical_original_order_card_and_amount(self):
        original_store = self.store
        other_store = self.make_store('xinan', 'store_b')
        facts = []
        for store in (original_store, other_store):
            with patch.object(self, 'store', store):
                if store.pk != original_store.pk:
                    self.prepare_card_order_owner()
                with patch('orders.models.uuid') as order_uuid:
                    order_uuid.uuid4.return_value = UUID('00000000-0000-4000-8000-000000000001')
                    order = self.card_paid_order()
                staff = self.staff_http(['order:view', 'order:refund'])
                url = f'/api/admin/orders/{order.pk}/refund'
                quote = staff.get(url + '-preview/')
                self.assertEqual((quote.status_code, quote.data['code']), (200, 0), quote.data)
                with store_context(store):
                    payment = StoreCardOrderPayment.objects.get(order=order)
                facts.append((store, order, payment, staff, url + '/', quote.data['data']['plan_token']))
        a, b = facts
        self.assertEqual((a[1].pk, a[1].order_no, a[2].pk, a[2].card_id, a[2].debited_hundredths),
                         (b[1].pk, b[1].order_no, b[2].pk, b[2].card_id, b[2].debited_hundredths))
        data = {'reason': '核对本店原卡', 'client_request_id': 'same-store-refund-preview'}
        wrong = a[3].post(a[4], data | {'plan_token': b[5]}, format='json')
        self.assertEqual((wrong.status_code, wrong.data['errorCode']), (409, 'REFUND_PLAN_CHANGED'), wrong.data)
        for store, order, payment, *_ in facts:
            with store_context(store):
                order.refresh_from_db()
                self.assertEqual((order.status, order.payment_status), ('GRABBED', 'PAID'))
                self.assertEqual(payment.card.principal_hundredths, OPENING_FEN * 10 - 10_000)
                self.assertEqual(StoreCardOrderPayment.objects.count(), 1)
                self.assertFalse(StoreCardOrderReturn.objects.exists())
                self.assertFalse(OrderRefund.objects.exists())
        for _ in range(2):
            ok = a[3].post(a[4], data | {'plan_token': a[5]}, format='json')
            self.assertEqual((ok.status_code, ok.data['code']), (200, 0), ok.data)
        for store, order, payment, *_ in facts:
            with store_context(store):
                payment.card.refresh_from_db()
                self.assertEqual(payment.card.principal_hundredths, OPENING_FEN * 10 - (0 if store == a[0] else 10_000))
                self.assertEqual(StoreCardOrderReturn.objects.filter(payment=payment).count(), int(store == a[0]))
                self.assertFalse(order.transactions.exists())

    def test_prestart_refund_failure_after_posting_rolls_back_both_ledgers(self):
        order = self.card_paid_order()
        staff = self.staff_http(['order:view', 'order:refund'])
        url = f'/api/admin/orders/{order.pk}/refund/'
        data = {'reason': '隔离验收返款回滚', 'client_request_id': 'pilot-card-service-refund-rollback'}
        with patch('orders.refunds.schedule_refund_notices', side_effect=RuntimeError('isolated refund failure')):
            with self.assertRaisesRegex(RuntimeError, 'isolated refund failure'):
                staff.post(url, data, format='json')
        with store_context(self.store):
            order.refresh_from_db()
            self.card.refresh_from_db()
            self.assertEqual((order.status, order.payment_status), ('GRABBED', 'PAID'))
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 - 10_000)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(StoreCardOrderReturn.objects.exists())
        retried = staff.post(url, data, format='json')
        self.assertEqual(retried.data['code'], 0, retried.data)
        next_sale = self.pay(client_request_id='pilot-card-service-use-returned-principal')
        self.assertEqual(next_sale.data['code'], 0, next_sale.data)
        with store_context(self.store):
            self.assertEqual((StoreCardOrderPayment.objects.count(), StoreCardOrderReturn.objects.count()), (2, 1))
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 - 10_000)
            self.assert_wallet_unchanged()

    def test_missing_original_fund_result_is_reported_for_card_refund(self):
        order = self.card_paid_order()
        with store_context(self.store):
            IdempotencyKey.objects.filter(pk=order.store_card_payment.request_id).update(response=None)
        staff = self.staff_http(['order:view', 'order:refund'])
        denied = staff.post(f'/api/admin/orders/{order.pk}/refund/', {
            'reason': '隔离验收原扣凭证不完整', 'client_request_id': 'pilot-card-service-unverified-refund',
        }, format='json')
        self.assertEqual((denied.status_code, denied.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'), denied.data)
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 - 10_000)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(StoreCardOrderReturn.objects.exists())
            self.assert_wallet_unchanged()

    @skipUnless(connections['default'].vendor == 'mysql', 'requires physical tenant bank row locks')
    def test_committed_opening_and_renewal_replay_while_refund_holds_original_rows(self):
        from wallet.store_card_payment import lock_existing_order_card
        order = self.card_paid_order()
        staff = self.staff_http(['order:view', 'order:refund'])
        opening_key = self.opening.request.request_id
        renewal_key = 'pilot-card-renewal-replay-during-refund'
        with store_context(self.store):
            renewal = self.seed_renewal(self.sale, self.card, 'PILOT-CARD-REPLAY-RENEWAL', 5000)
            renewed = self.credit(renewal, renewal_key)
            calls = [(self.credit_request(sale, key), credit.pk, credit.receipt_id)
                     for sale, key, credit in ((self.sale, opening_key, self.opening), (renewal, renewal_key, renewed))]
        held, release = Event(), Event()

        def pause_after_original_locks(*args):
            locked = lock_existing_order_card(*args)
            held.set()
            if not release.wait(12):
                raise AssertionError('original credit receipt read blocked on refund')
            return locked

        def refund():
            return staff.post(f'/api/admin/orders/{order.pk}/refund/', {
                'reason': '核对同号入账与原卡全退', 'client_request_id': 'pilot-card-refund-during-read',
            }, format='json')

        with patch('wallet.store_card_payment.lock_existing_order_card', side_effect=pause_after_original_locks):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.on_bank_connection, refund)
                try:
                    self.assertTrue(held.wait(5))
                    for call, credit_id, receipt_id in calls:
                        response = call()
                        self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
                        self.assertEqual((response.data['data']['id'], response.data['data']['receipt_id']),
                                         (credit_id, receipt_id))
                    self.assertFalse(pending.done())
                finally:
                    release.set()
                self.assertEqual(pending.result(timeout=10).data['code'], 0)
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 + 50_000)
            self.assertEqual((StoreReceiptClaim.objects.count(), StoreCardOrderPayment.objects.count(),
                              StoreCardOrderReturn.objects.count(), OrderRefund.objects.count()), (2, 1, 1, 1))
            self.assert_wallet_unchanged()

    @skipUnless(connections['default'].vendor == 'mysql', 'requires real independent directory and tenant row locks')
    def test_uncommitted_renewal_serializes_duplicate_and_original_card_refund(self):
        self.assert_uncommitted_credit_serializes_with_refund(renewal=True)

    @skipUnless(connections['default'].vendor == 'mysql', 'requires real independent directory and tenant row locks')
    def test_uncommitted_opening_serializes_duplicate_and_refund_of_already_paid_card(self):
        self.assert_uncommitted_credit_serializes_with_refund(renewal=False)

    def assert_uncommitted_credit_serializes_with_refund(self, *, renewal):
        from wallet.store_card_funding import _write_credit, StoreCardCredit
        order = self.card_paid_order()
        with store_context(self.store):
            if renewal:
                sale = self.seed_renewal(self.sale, self.card, 'PILOT-CARD-UNCOMMITTED-RENEWAL', 5000)
            else:
                sale = self.seed_bank_payment(self.sale.clerk, self.sale.registrar, self.account, self.sale.tier,
                                              'PILOT-CARD-UNCOMMITTED-OPENING', OPENING_FEN)
        bank_calls = [self.credit_request(sale, 'pilot-card-new-credit-race') for _ in range(2)]
        staff = self.staff_http(['order:view', 'order:refund'])
        posted, release, directory_wait, money_wait = Event(), Event(), Event(), Event()

        def pause_after_credit(*args, **kwargs):
            credit = _write_credit(*args, **kwargs)
            posted.set()
            if not release.wait(12):
                raise AssertionError('uncommitted credit was never released')
            return credit

        def reached(table, event):
            def observe(execute, sql, params, many, context):
                if f'`{table}`' in sql and 'FOR UPDATE' in sql:
                    event.set()
                return execute(sql, params, many, context)
            return observe

        def refund():
            return staff.post(f'/api/admin/orders/{order.pk}/refund/', {
                'reason': '核对续充期间的原卡全退', 'client_request_id': 'pilot-card-original-after-renewal',
            }, format='json')

        with patch('wallet.store_card_funding._write_credit', side_effect=pause_after_credit):
            with ThreadPoolExecutor(max_workers=3) as pool:
                first = pool.submit(self.on_bank_connection, bank_calls[0])
                try:
                    self.assertTrue(posted.wait(5))
                    duplicate = pool.submit(self.on_bank_connection, bank_calls[1], observe_alias='default',
                                            observer=reached('stores_store', directory_wait))
                    waiting_refund = pool.submit(self.on_bank_connection, refund, observe_alias=self.store.database_alias,
                                                 observer=reached('orders_orderfinanciallock', money_wait))
                    self.assertTrue(directory_wait.wait(5))
                    self.assertTrue(money_wait.wait(5))
                    for waiting in (duplicate, waiting_refund):
                        with self.assertRaises(FutureTimeoutError):
                            waiting.result(timeout=0.1)
                    with store_context(self.store):
                        self.assertFalse(StoreCardCredit.objects.filter(cash_proof=sale.proof).exists())
                        self.assertFalse(StoreCardOrderReturn.objects.exists())
                finally:
                    release.set()
                a, b, returned = (future.result(timeout=10) for future in (first, duplicate, waiting_refund))
        for response in (a, b, returned):
            self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
        self.assertEqual(a.data['data'], b.data['data'])
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 + (50_000 if renewal else 0))
            if not renewal:
                new_card = StoreCardCredit.objects.get(cash_proof=sale.proof).receipt.card
                self.assertNotEqual(new_card.pk, self.card.pk)
                self.assertEqual(new_card.principal_hundredths, OPENING_FEN * 10)
            self.assertEqual((StoreCardCredit.objects.count(), StoreReceiptClaim.objects.count(),
                              StoreCardOrderPayment.objects.count(), StoreCardOrderReturn.objects.count()), (2, 2, 1, 1))
            self.assert_wallet_unchanged()

    @skipUnless(connections['default'].vendor == 'mysql', 'requires physical tenant bank row locks')
    def test_waiting_refund_rechecks_posted_renewal_reversal_under_original_bank_lock(self):
        with store_context(self.store):
            renewal = self.seed_renewal(self.sale, self.card, 'PILOT-CARD-SERVICE-REFUND-RACE-RENEWAL', 5000)
            self.credit(renewal, 'pilot-card-service-refund-race-renewal')
        order = self.card_paid_order()
        staff = self.staff_http(['order:view', 'order:refund'])
        waiting_on_original = Event()

        def watch_bank_lock(execute, sql, params, many, context):
            if 'wallet_storecardbankentry' in sql and 'FOR UPDATE' in sql:
                waiting_on_original.set()
            return execute(sql, params, many, context)

        def competing_refund():
            try:
                with connections[self.store.database_alias].execute_wrapper(watch_bank_lock):
                    return staff.post(f'/api/admin/orders/{order.pk}/refund/', {
                        'reason': '隔离验收等锁后冲正', 'client_request_id': 'pilot-card-service-refund-bank-race',
                    }, format='json')
            finally:
                connections['default'].close()
                connections[self.store.database_alias].close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with store_context(self.store), lock_store_card_directory(), transaction.atomic():
                StoreCardBankEntry.objects.select_for_update().get(pk=renewal.entry.pk)
                waiting = pool.submit(competing_refund)
                self.assertTrue(waiting_on_original.wait(5))
                with self.assertRaises(FutureTimeoutError):
                    waiting.result(timeout=0.1)
                self.record_reversal(renewal, 'PILOT-CARD-SERVICE-REFUND-RACE-REVERSAL', paid_fen=100)
            denied = waiting.result(timeout=10)
        self.assertEqual((denied.status_code, denied.data['errorCode']), (409, 'REFUND_RECEIPT_REVIEW'), denied.data)
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 + 50_000 - 10_000)
            self.assertFalse(order.refund_records.exists())
            self.assertFalse(StoreCardOrderReturn.objects.exists())
            self.assertFalse(order.transactions.exists())

    def test_paid_order_links_one_card_debit_and_recovers_original_on_retry(self):
        buyer = self.boss_http()
        detail_url = f'/api/wallet/store-cards/{self.card.pk}/'
        before = buyer.get(detail_url).data['data']
        self.assertEqual((before['card_id'], before['balance'], before['coin_units_per_coin']),
                         (self.card.pk, OPENING_FEN * 10, 100))
        response = self.pay(card_id=before['card_id'])
        self.assertEqual((response.status_code, response.data['code']), (200, 0), response.data)
        result = response.data['data']
        self.assertEqual(result['card_benefits'], {'vip_enabled': True, 'points_enabled': False})
        self.assertEqual(buyer.get(detail_url).data['data']['balance'], before['balance'] - 10_000)
        self.assertEqual(result['payment'], {'source': 'CARD_PRINCIPAL', 'card_id': self.card.pk,
                                             'amount': 10_000, 'coin_units_per_coin': 100,
                                             'receipt_id': result['payment']['receipt_id']})
        with store_context(self.store):
            self.record_reversal(self.sale, 'PILOT-CARD-SERVICE-AFTER-PAYMENT', paid_fen=100)
        with self.settings(PREPAID_CARD_ENABLED=False):
            duplicate = self.pay()
        self.assertEqual(duplicate.data['errorCode'], 'FUND_ALREADY_PROCESSED')
        self.assertEqual(duplicate.data['fundResult'], response.data)
        changed = self.pay(card_id=self.card.pk + 1)
        self.assertEqual(changed.data['errorCode'], 'REQUEST_ID_CONFLICT')
        public = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=self.bearer)
        wrong_path = public.post(ORDER_PATH, self.payload(), format='json')
        self.assertEqual(wrong_path.data['errorCode'], 'REQUEST_ID_CONFLICT')
        normal_resolve = public.post(ORDER_PATH + 'resolve/', {
            'client_request_id': self.payload()['client_request_id'], 'payload': self.payload(),
        }, format='json')
        self.assertEqual((normal_resolve.status_code, normal_resolve.data['errorCode']), (409, 'REQUEST_ID_CONFLICT'))
        after = buyer.get(detail_url).data['data']
        self.assertEqual(after['balance'], before['balance'] - 10_000)
        self.assertEqual(after['opening_terms'], before['opening_terms'])
        with store_context(self.store):
            debit = StoreCardOrderPayment.objects.get(pk=result['payment']['receipt_id'])
            order = Order.objects.get(pk=result['id'])
            self.assertEqual(order.order_no, result['order_no'])
            self.assertEqual((order.status, order.payment_status, order.amount, order.provider_income),
                             ('GRABBED', 'PAID', 1000, 800))
            self.assertEqual((debit.order_id, debit.card_id, debit.opening_credit_id),
                             (order.pk, self.card.pk, self.opening.pk))
            self.assertEqual((debit.request.request_id, debit.request.scope, debit.opening_credit.receipt.trade_no),
                             (self.payload()['client_request_id'], 'order.create', self.sale.entry.trade_no))
            self.assertEqual(debit.request.request_fingerprint, fingerprint_for(CARD_PATH, self.payload()))
            self.assertNotEqual(debit.request.request_fingerprint, fingerprint_for(ORDER_PATH, self.payload()))
            self.assertEqual((debit.principal_before_hundredths, debit.debited_hundredths,
                              debit.principal_after_hundredths),
                             (OPENING_FEN * 10, 10_000, OPENING_FEN * 10 - 10_000))
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, debit.principal_after_hundredths)
            self.assertEqual((StoreCardOrderPayment.objects.count(), Order.objects.count(),
                              StoreReceiptClaim.objects.count()), (1, 1, 1))
            self.assertFalse(order.transactions.exists())
            self.assert_wallet_unchanged()
            with self.assertRaisesRegex(RefundError, '按原扣款退回原卡'), transaction.atomic():
                refund_to_customer(Order.objects.select_for_update().get(pk=order.pk), '隔离退款')
            self.assertFalse(OrderRefund.objects.filter(order=order).exists())
            self.assert_wallet_unchanged()

    def test_pending_reversal_of_posted_renewal_blocks_only_original_card(self):
        with store_context(self.store):
            renewal = self.seed_renewal(self.sale, self.card, 'PILOT-CARD-SERVICE-RENEWAL', 5000)
            self.credit(renewal, 'pilot-card-service-renewal')
            neighbor = self.seed_bank_payment(self.sale.clerk, self.sale.registrar, self.account, self.sale.tier,
                                              'PILOT-CARD-SERVICE-NEIGHBOR', OPENING_FEN)
            other_card = self.credit(neighbor, 'pilot-card-service-other-opening').receipt.card
            reversal = self.record_reversal(renewal, 'PILOT-CARD-SERVICE-REVERSAL', paid_fen=100)
        self.assertEqual(reversal.version, 1)
        denied = self.pay()
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('银行冲正待财务核对', denied.data['msg'])
        with store_context(self.store):
            self.assertFalse(Order.objects.exists())
            self.assertFalse(StoreCardOrderPayment.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=self.payload()['client_request_id']).exists())
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 + 50_000)
            self.assert_wallet_unchanged()
        allowed = self.pay(card_id=other_card.pk)
        self.assertEqual((allowed.status_code, allowed.data['code']), (200, 0), allowed.data)
        with store_context(self.store):
            self.assertEqual(StoreCardOrderPayment.objects.get().card_id, other_card.pk)

    def test_fault_before_success_rolls_back_order_card_debit_and_request(self):
        with patch('orders.views.fund_success', side_effect=RuntimeError('isolated failure before receipt')):
            with self.assertRaisesRegex(RuntimeError, 'isolated failure'):
                self.pay()
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10)
            self.assertFalse(Order.objects.exists())
            self.assertFalse(StoreCardOrderPayment.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=self.payload()['client_request_id']).exists())
            self.assert_wallet_unchanged()
        result = self.pay()
        self.assertEqual((result.status_code, result.data['code']), (200, 0), result.data)

    def test_existing_checkout_rejects_candidate_field_and_other_buyers_cannot_use_card(self):
        wrong_store = self.make_store('xinan', 'store_b')
        response = self.pay(store=wrong_store)
        self.assertEqual(response.status_code, 401, response.data)
        with store_context(self.store):
            other_buyer = get_or_create_account_for_legacy_user(make_user())
            other_bearer = 'Bearer ' + issue_account_tokens(other_buyer)[0]
        denied = self.pay(bearer=other_bearer)
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('本店本人可用', denied.data['msg'])
        public = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=self.bearer)
        refused = public.post(ORDER_PATH, self.payload(), format='json')
        self.assertEqual(refused.status_code, 400, refused.data)
        with store_context(self.store):
            self.assertFalse(Order.objects.exists())
            self.assertFalse(StoreCardOrderPayment.objects.exists())
            self.assert_wallet_unchanged()

    def test_strict_card_request_does_not_change_ordinary_checkout_or_resolve(self):
        for changes, status in (
            ({'provider_ids': [self.provider.pk]}, 409),
            ({'user_coupon_id': None}, 409),
            ({'discount_selection_token': 'ordinary-selection'}, 409),
            ({'compensation_balance_amount': 0}, 409),
            ({'dispatch_mode': 'AUTO_GRAB'}, 400),
            ({'expected_amount': None}, 400),
            ({'coin_units_per_coin': 100}, 409),
            ({'client_request_id': 'auto:reserved-key'}, 400),
            ({'client_request_id': 'a' * 65}, 400),
        ):
            with self.subTest(changes=changes):
                result = self.pay(**changes)
                self.assertEqual(result.status_code, status, result.data)
        with self.settings(PREPAID_CARD_ENABLED=False):
            self.assertEqual(self.pay().status_code, 403)
        with store_context(self.store):
            self.assertFalse(Order.objects.exists())
            self.assertFalse(StoreCardOrderPayment.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(scope='order.create').exists())
            self.assert_wallet_unchanged()
        payload = self.payload()
        del payload['card_id']
        ordinary = self.boss_http().post(ORDER_PATH, payload, format='json')
        self.assertEqual((ordinary.status_code, ordinary.data['code']), (200, 0), ordinary.data)
        resolved = self.boss_http().post(ORDER_PATH + 'resolve/', {
            'client_request_id': payload['client_request_id'], 'payload': payload,
        }, format='json')
        self.assertEqual(resolved.data['data'], {'status': 'COMMITTED', 'fundResult': ordinary.data})
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10)
            self.assertFalse(StoreCardOrderPayment.objects.exists())
            self.assertEqual(Transaction.objects.get(order_id=ordinary.data['data']['id'], tx_type='PAY').amount, -1000)

    def test_card_entry_uses_owned_opening_terms_after_current_sales_are_disabled(self):
        with store_context(self.store):
            new_service = make_service(price=1000, service_type='COMPANION', provider_kind='COMPANION')
            draft = save_store_card_draft(self.sale.clerk, product=self.sale.tier, expected_version=1, configuration={
                'name': self.sale.tier.name, 'opening_fen': OPENING_FEN, 'minimum_renewal_fen': 100,
                'principal_ceiling_fen': 900_000, 'price_rate': 95, 'eligible_service_ids': [new_service.pk],
            })
            self.assertEqual((draft.version, draft.review), (2, 'PENDING'))
        self.set_feature_mode('OFF')
        with store_context(self.store):
            self.assertEqual(check_new_benefits(LICENSE_FEATURE)[0], 'DENY')
        buyer = self.boss_http()
        card_detail = buyer.get(f'/api/wallet/store-cards/{self.card.pk}/').data['data']
        self.assertEqual((card_detail['opening_terms']['tier_version'], card_detail['opening_terms']['eligible_service_ids']),
                         (1, [self.service.pk]))
        self.assertEqual(self.pay(service_id=new_service.pk).status_code, 409)
        paid = self.pay(card_id=card_detail['card_id'])
        self.assertEqual((paid.status_code, paid.data['code']), (200, 0), paid.data)
        with store_context(self.store):
            self.assertEqual(StoreCardOrderPayment.objects.get().opening_credit_id, self.opening.pk)
            self.assert_wallet_unchanged()

    @override_settings(DISCOUNT_COMBINATIONS_PAYMENT_ENABLED=True)
    def test_explicit_original_price_card_selection_needs_no_ordinary_discount_token(self):
        body = self.payload()
        del body['card_id']
        ordinary = self.boss_http().post(ORDER_PATH, body, format='json')
        self.assertEqual(ordinary.data['code'], 400, ordinary.data)
        self.assertIn('请先读取并确认优惠组合', ordinary.data['msg'])
        card_order = self.card_paid_order()
        with store_context(self.store):
            self.assertEqual(StoreCardOrderPayment.objects.get(order=card_order).debited_hundredths, 10_000)
            self.assert_wallet_unchanged()

    def test_balance_without_card_ledger_and_altered_success_receipt_fail_closed(self):
        with store_context(self.store):
            self.card.principal_hundredths += 1000
            self.card.save(update_fields=['principal_hundredths'])
        denied = self.pay()
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('本金流水与余额不一致', denied.data['msg'])
        with store_context(self.store):
            self.assertFalse(Order.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(scope='order.create').exists())
            self.card.principal_hundredths -= 1000
            self.card.save(update_fields=['principal_hundredths'])
        order = self.card_paid_order()
        with store_context(self.store):
            key = order.store_card_payment.request
            body = key.response
            body['data']['payment']['amount'] += 100
            IdempotencyKey.objects.filter(pk=key.pk).update(response=body)
        denied = self.pay()
        self.assertEqual((denied.status_code, denied.data['errorCode']), (409, 'FUND_RESULT_UNAVAILABLE'), denied.data)
        self.assertNotIn('fundResult', denied.data)
        reconciled = self.boss_http().post(
            CARD_PATH.rstrip('/') + '/resolve/',
            {'client_request_id': 'pilot-card-service-order-a', 'payload': self.payload()},
            format='json',
        )
        self.assertEqual((reconciled.status_code, reconciled.data['errorCode']), (409, 'FUND_RESULT_UNAVAILABLE'), reconciled.data)
        self.assertNotIn('fundResult', reconciled.data)
        second = self.pay(client_request_id='pilot-card-unmatched-earlier-debit')
        self.assertEqual(second.status_code, 409, second.data)
        self.assertIn('本金流水与余额不一致', second.data['msg'])
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 - 10_000)
            self.assertEqual(StoreCardOrderPayment.objects.count(), 1)
            self.assert_wallet_unchanged()

    def test_renewal_with_missing_success_result_cannot_fund_new_checkout(self):
        with store_context(self.store):
            renewal = self.seed_renewal(self.sale, self.card, 'PILOT-CARD-UNVERIFIED-RENEWAL-RECEIPT', 5000)
            credit = self.credit(renewal, 'pilot-card-review-renewal-result')
            IdempotencyKey.objects.filter(pk=credit.request_id).update(response=None)
        result = self.pay()
        self.assertEqual(result.status_code, 409, result.data)
        self.assertIn('入账依据待核对', result.data['msg'])
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10 + 50_000)
            self.assertFalse(Order.objects.exists())
            self.assertFalse(StoreCardOrderPayment.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(scope='order.create').exists())
            self.assert_wallet_unchanged()

    def test_unsupported_rate_price_or_service_produces_no_debit(self):
        with store_context(self.store):
            other_service = make_service(price=1000, service_type='COMPANION', provider_kind='COMPANION')
            draft = save_store_card_draft(self.sale.clerk, configuration={
                'name': '原档有折扣的店存卡', 'opening_fen': OPENING_FEN, 'minimum_renewal_fen': 100,
                'principal_ceiling_fen': 900_000, 'price_rate': 95, 'eligible_service_ids': [self.service.pk],
            })
            approved = review_store_card_tier(self.token, store_slug=self.store.slug, tier_id=draft.pk,
                                              expected_version=draft.version, decision='APPROVED', reason='隔离验收')
            tier = set_store_card_tier_enabled(self.sale.clerk, approved, expected_version=approved.version, enabled=True)
            discounted = self.seed_bank_payment(self.sale.clerk, self.sale.registrar, self.account, tier,
                                                 'PILOT-CARD-SERVICE-DISCOUNTED', OPENING_FEN)
            other_card = self.credit(discounted, 'pilot-card-service-unavailable').receipt.card
            self.service.allows_discount_coupons = True
            self.service.save(update_fields=['allows_discount_coupons'])
            coupon = Coupon.objects.create(name='隔离普通付款优惠券', discount_type='DIRECT', amount=10)
            owned_coupon = UserCoupon.objects.create(account=self.account, coupon=coupon)
        self.assertEqual(self.pay(service_id=other_service.pk).status_code, 409)
        self.assertEqual(self.pay(expected_amount=999).data['errorCode'], 'PRICE_CHANGED')
        self.assertEqual(self.pay(card_id=other_card.pk).status_code, 409)
        with self.settings(BOSS_FUNDING_SELECTION_ENABLED=True):
            self.assertEqual(self.pay(gift_balance_amount=10).status_code, 409)
        coupon_denied = self.pay(user_coupon_id=owned_coupon.pk)
        self.assertEqual(coupon_denied.status_code, 409, coupon_denied.data)
        with store_context(self.store):
            owned_coupon.refresh_from_db()
            self.assertEqual(owned_coupon.status, UserCoupon.Status.UNUSED)
            # The wallet could cover the one coin shortfall, so this must still fail.
            self.service.price = OPENING_FEN + 10
            self.service.save(update_fields=['price'])
        insufficient = self.pay(expected_amount=self.service.price)
        self.assertEqual(insufficient.status_code, 409, insufficient.data)
        self.assertIn('本金不足', insufficient.data['msg'])
        with store_context(self.store):
            self.assertFalse(Order.objects.exists())
            self.assertFalse(StoreCardOrderPayment.objects.exists())
            self.assert_wallet_unchanged()

    @override_settings(POINTS_REDEMPTION_PREVIEW_ENABLED=True, POINTS_USAGE_SWITCHES_ENABLED=True,
                       SERVICE_ORDER_POINTS_RECEIPT_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
                       SERVICE_POINTS_MYSQL_ENABLED=True, SERVICE_POINTS_CHECKOUT_TESTING=False,
                       ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True)
    def test_valid_points_checkout_token_is_rejected_before_any_order_funds(self):
        from console.points_redemption_config import save_points_terms
        from orders.points_business_access import checkout
        from orders.points_checkout import verify_checkout_quote

        with store_context(self.store):
            ClubOperationConfig.objects.filter(pk=1).update(points_enabled=True)
            profile, _ = MemberProfile.objects.update_or_create(account=self.account, defaults={'points_balance': 15000})
            save_points_terms(group_point_hundredths=10000, group_coin_units=30,
                              max_ratio_basis_points=5000, version=0, audit=lambda *_: None)
        ordinary = self.payload()
        del ordinary['card_id']
        buyer = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=self.bearer)
        # Use the real signer and verifier on both engines. SQLite only substitutes the MySQL prerequisite.
        engine = (nullcontext() if connections['default'].vendor == 'mysql'
                  else patch('orders.points_business_access.configured', return_value=True))
        with engine:
            quoted = buyer.post('/api/orders/quote/', ordinary | {'preview_points_hundredths': 10000}, format='json')
            self.assertEqual(quoted.data['code'], 0, quoted.data)
            preview = quoted.data['data']['points_preview']
            self.assertTrue(preview['payment_available'], preview)
            token = preview['checkout_test_token']
            with store_context(self.store), transaction.atomic(), checkout(account=self.account, service=self.service):
                serializer = CreateOrderSerializer(data=ordinary | {'points_checkout_test_token': token},
                    context={'request': SimpleNamespace(account=self.account, legacy_user=self.buyer)})
                serializer.is_valid(raise_exception=True)
                verified, _ = verify_checkout_quote(self.account, serializer.validated_data, token)
                self.assertEqual(verified['calculation']['payable_units'], 970)
            denied = self.pay(points_checkout_test_token=token)
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('店存卡付款暂不支持积分抵扣', denied.data['msg'])
        with store_context(self.store):
            profile.refresh_from_db()
            self.card.refresh_from_db()
            self.assertEqual((profile.points_balance, self.card.principal_hundredths), (15000, OPENING_FEN * 10))
            self.assertFalse(PointLedger.objects.filter(account=self.account).exists())
            self.assertFalse(OrderPointsRedemption.objects.exists())
            self.assertFalse(Order.objects.exists())
            self.assertFalse(StoreCardOrderPayment.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=ordinary['client_request_id']).exists())
            self.assert_wallet_unchanged()

    @contextmanager
    def waiting_payment(self, **overrides):
        mysql_row_lock = connections['default'].vendor == 'mysql'
        reached_directory_lock = Event()
        continue_directory_select = Event()

        def observe_directory_lock(execute, sql, params, many, context):
            lock_clause = 'FOR UPDATE' if mysql_row_lock else '"stores_store"."database_alias" ='
            if 'stores_store' in sql and lock_clause in sql:
                reached_directory_lock.set()
                if not mysql_row_lock and not continue_directory_select.wait(10):
                    raise AssertionError('directory SELECT was never released')
            return execute(sql, params, many, context)

        def competing_payment():
            try:
                with connections['default'].execute_wrapper(observe_directory_lock):
                    return self.pay(**overrides)
            finally:
                connections['default'].close()
                connections[self.store.database_alias].close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                with store_context(self.store), lock_store_card_directory():
                    waiting = pool.submit(competing_payment)
                    self.assertTrue(reached_directory_lock.wait(5))
                    with self.assertRaises(FutureTimeoutError):
                        waiting.result(timeout=0.1)
                    yield waiting
            finally:
                continue_directory_select.set()

    def test_waiting_same_request_recovers_before_repricing_and_balance_checks(self):
        change_feature(self.token, tier='BASIC', feature='PROMOTIONS', mode='FULL')
        with store_context(self.store):
            self.service.price = OPENING_FEN
            self.service.save(update_fields=['price'])
        with patch('orders.views.CreateOrderSerializer', wraps=CreateOrderSerializer) as price_requests:
            with self.waiting_payment(expected_amount=OPENING_FEN) as waiting:
                request_id = self.payload()['client_request_id']
                self.assertFalse(IdempotencyKey.objects.filter(request_id=request_id).exists())
                first = self.pay(expected_amount=OPENING_FEN)
                self.assertEqual((first.status_code, first.data['code']), (200, 0), first.data)
                self.card.refresh_from_db()
                self.assertEqual(self.card.principal_hundredths, 0)
                make_promotion(discount_rate=90, scope='ITEMS', items=[self.service])
                self.assertEqual(price_requests.call_count, 1)
            second = waiting.result(timeout=10)
            self.assertEqual(second.data['errorCode'], 'FUND_ALREADY_PROCESSED', second.data)
            self.assertEqual(second.data['fundResult'], first.data)
            self.assertEqual(price_requests.call_count, 1)
        denied = self.pay(expected_amount=OPENING_FEN, client_request_id='pilot-card-new-price-after-wait')
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('无其他优惠并指定一名陪玩', denied.data['msg'])
        with store_context(self.store):
            self.assertEqual(StoreCardOrderPayment.objects.get().debited_hundredths, OPENING_FEN * 10)
            self.assertEqual(Order.objects.count(), 1)
            self.assertFalse(IdempotencyKey.objects.filter(request_id='pilot-card-new-price-after-wait').exists())
            self.assert_wallet_unchanged()

    def test_waiting_payment_rechecks_reversal_after_directory_lock_releases(self):
        with self.waiting_payment() as waiting:
            self.record_reversal(self.sale, 'PILOT-CARD-SERVICE-RACE-REVERSAL', paid_fen=100)
        denied = waiting.result(timeout=10)
        self.assertEqual(denied.status_code, 409, denied.data)
        self.assertIn('银行冲正待财务核对', denied.data['msg'])
        with store_context(self.store):
            self.card.refresh_from_db()
            self.assertEqual(self.card.principal_hundredths, OPENING_FEN * 10)
            self.assertFalse(Order.objects.exists())
            self.assertFalse(StoreCardOrderPayment.objects.exists())
            self.assertFalse(IdempotencyKey.objects.filter(request_id=self.payload()['client_request_id']).exists())
            self.assert_wallet_unchanged()


    def open_discounted_card(self):
        with store_context(self.store):
            draft = save_store_card_draft(self.sale.clerk, configuration={
                'name': '开卡价九五折', 'opening_fen': OPENING_FEN, 'minimum_renewal_fen': 100,
                'principal_ceiling_fen': 900_000, 'price_rate': 95, 'eligible_service_ids': [self.service.pk],
            })
            approved = review_store_card_tier(self.token, store_slug=self.store.slug, tier_id=draft.pk,
                                             expected_version=draft.version, decision='APPROVED', reason='隔离验收')
            tier = set_store_card_tier_enabled(self.sale.clerk, approved, expected_version=approved.version, enabled=True)
            sale = self.seed_bank_payment(self.sale.clerk, self.sale.registrar, self.account, tier,
                                          'PILOT-CARD-SNAPSHOT-OPENING', OPENING_FEN)
            return sale, self.credit(sale, 'pilot-card-snapshot-credit').receipt.card

    def test_snapshot_price_survives_tier_edit_refund_and_bank_hold_in_both_stores(self):
        original_store = self.store
        for store in (original_store, self.make_store('xinan', 'store_b')):
            with self.subTest(store=store.slug), patch.object(self, 'store', store):
                if store != original_store:
                    self.prepare_card_order_owner()
                sale, card = self.open_discounted_card()
                with store_context(store):
                    self.service.price = 1100
                    self.service.save(update_fields=['price'])
                staff = self.staff_http(['order:view', 'order:refund'])
                first_result = None
                for request_id in ('card37-before-edit', 'card37-after-edit'):
                    request = {'card_id': card.pk, 'expected_amount': 1050, 'client_request_id': request_id}
                    stale = self.pay(**(request | {'expected_amount': 1045}))
                    self.assertEqual((stale.data['code'], stale.data['errorCode']), (409, 'PRICE_CHANGED'), stale.data)
                    paid = self.pay(**request)
                    self.assertEqual(paid.status_code, 200, paid.data)
                    result = paid.data['data']
                    same_paid = self.pay(**request)
                    self.assertEqual(same_paid.data['errorCode'], 'FUND_ALREADY_PROCESSED', same_paid.data)
                    self.assertEqual(same_paid.data['fundResult'], paid.data)
                    self.assertEqual(result['payment']['amount'], 10500)
                    with store_context(store):
                        order = Order.objects.get(pk=result['id'])
                        card.refresh_from_db()
                        debit = order.store_card_payment
                        self.assertEqual((order.status, order.payment_status, order.original_amount, order.amount,
                                          order.provider_income, order.shop_income), ('GRABBED', 'PAID', 1100, 1050, 880, 170))
                        self.assertEqual((debit.request.request_id, debit.principal_before_hundredths,
                                          card.principal_hundredths),
                                         (request_id, OPENING_FEN * 10, OPENING_FEN * 10 - 10500))
                        self.assert_wallet_unchanged()
                    url = f'/api/admin/orders/{order.pk}/refund'
                    preview = staff.get(url + '-preview/')
                    self.assertEqual(preview.data['data']['refund_amount'], 1050, preview.data)
                    refund_request = {'reason': '开工前退原卡', 'client_request_id': request_id + '-refund',
                                      'plan_token': preview.data['data']['plan_token']}
                    partial = staff.post(url + '/', refund_request | {'refund_amount': 500}, format='json')
                    self.assertEqual(partial.data['errorCode'], 'REFUND_PARTIAL_UNSETTLED', partial.data)
                    for _ in range(2):
                        refund = staff.post(url + '/', refund_request, format='json')
                        self.assertEqual((refund.status_code, refund.data['code']), (200, 0), refund.data)
                    with store_context(store):
                        card.refresh_from_db()
                        order.refresh_from_db()
                        returned = StoreCardOrderReturn.objects.get(payment=debit)
                        self.assertEqual((order.status, order.payment_status, card.principal_hundredths,
                                          returned.returned_hundredths),
                                         ('CANCELLED', 'REFUNDED', OPENING_FEN * 10, 10500))
                        self.assertFalse(order.transactions.exists())
                        print(store.slug, store.database_alias, sale.proof.trade_no, f'card={card.pk}',
                              request_id, order.order_no, 'GRABBED/PAID->CANCELLED/REFUNDED',
                              f'principal={debit.principal_before_hundredths}->{debit.principal_after_hundredths}'
                              f'->{returned.principal_after_hundredths}', f'return={returned.pk}', flush=True)
                        if first_result is None:
                            first_result = paid.data
                            draft = save_store_card_draft(self.sale.clerk, product=sale.tier,
                                expected_version=sale.tier.version, configuration={
                                    'name': '改为九折并替换范围', 'opening_fen': OPENING_FEN, 'minimum_renewal_fen': 100,
                                    'principal_ceiling_fen': 900_000, 'price_rate': 90,
                                    'eligible_service_ids': [make_service(price=1000).pk],
                                })
                            approved = review_store_card_tier(self.token, store_slug=store.slug, tier_id=draft.pk,
                                expected_version=draft.version, decision='APPROVED', reason='隔离验收改档')
                            set_store_card_tier_enabled(self.sale.clerk, approved,
                                                       expected_version=approved.version, enabled=True)
                with store_context(store):
                    reversal = self.record_reversal(sale, 'PILOT-CARD-SNAPSHOT-REVERSAL')
                denied = self.pay(card_id=card.pk, expected_amount=1050, client_request_id='card37-hold')
                self.assertEqual(denied.status_code, 409, denied.data)
                self.assertIn('银行冲正待财务核对', denied.data['msg'])
                with store_context(store):
                    verify_store_card_bank_reversal(sale.clerk, **self.confirm_fields(reversal))
                    sale.proof.refresh_from_db()
                    self.assertEqual(sale.proof.status, 'REVERSED')
                verified_hold = self.pay(card_id=card.pk, expected_amount=1050, client_request_id='card37-hold')
                self.assertEqual((verified_hold.status_code, verified_hold.data), (409, denied.data))
                replay = self.pay(card_id=card.pk, expected_amount=1050, client_request_id='card37-before-edit')
                self.assertEqual(replay.data['errorCode'], 'FUND_ALREADY_PROCESSED', replay.data)
                self.assertEqual(replay.data['fundResult'], first_result)
                refund_replay = staff.post(url + '/', refund_request, format='json')
                self.assertEqual((refund_replay.status_code, refund_replay.data['code']), (200, 0), refund_replay.data)
                with store_context(store):
                    self.assertEqual(StoreCardOrderPayment.objects.filter(card=card).count(), 2)
                    self.assertEqual(StoreCardOrderReturn.objects.filter(payment__card=card).count(), 2)
                    self.assertEqual(StoreCardOrderPayment.objects.filter(card=self.card).count(), 0)
                    opening = StoreCardOrderPayment.objects.filter(card=card).first().opening_credit
                    self.assertEqual((opening.cash_proof_id, opening.credited_hundredths), (sale.proof.pk, OPENING_FEN * 10))
                    self.assert_wallet_unchanged()
                    print(store.slug, 'card37-hold', denied.status_code, 'card37-before-edit',
                          replay.data['errorCode'], 'debits=2 returns=2', flush=True)

    @override_settings(PRESTART_HANDOFF_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                       REQUIRE_ORDER_EVIDENCE_IMAGES=True)
    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_discounted_card_pays_one_prestart_replacement_in_each_store(self):
        original_store = self.store
        for store in (original_store, self.make_store('xinan', 'store_b')):
            with self.subTest(store=store.slug), patch.object(self, 'store', store):
                if store != original_store:
                    self.prepare_card_order_owner()
                self.assert_discounted_handoff_settlement(locked=True)

    @override_settings(PRESTART_HANDOFF_ENABLED=True, ORDER_SETTLEMENT_MODE='REPORT_APPROVAL',
                       REQUIRE_ORDER_EVIDENCE_IMAGES=True)
    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_discounted_card_without_override_uses_replacement_level(self):
        self.assert_discounted_handoff_settlement(locked=False)

    def assert_discounted_handoff_settlement(self, *, locked):
        from engagement.confirmation import aftersale_deadline, process_order
        from users.models import EscortLevel

        income = 880 if locked else 770
        shop_income = 1050 - income

        _, card = self.open_discounted_card()
        with store_context(self.store):
            self.service.price = 1100
            self.service.commission_override = locked
            self.service.save(update_fields=['price', 'commission_override'])
            if not locked:
                self.provider.escort_profile.level = EscortLevel.objects.create(name='原席档位', commission_rate=20)
                self.provider.escort_profile.save(update_fields=['level'])
            level = EscortLevel.objects.create(name='接替档位', commission_rate=30)
            replacement = make_provider(deposit_mode='CASH', deposit_paid=40000, level=level)
            target = get_or_create_account_for_legacy_user(replacement)
            replacement.escort_profile.account = target
            replacement.escort_profile.save(update_fields=['account'])
            former = self.boss_http(bearer='Bearer ' + issue_account_tokens(self.provider)[0])
            incoming = self.boss_http(bearer='Bearer ' + issue_account_tokens(target)[0])
        payment_fields = {'card_id': card.pk, 'expected_amount': 1050}
        paid = self.pay(**payment_fields)
        self.assertEqual(paid.status_code, 200, paid.data)
        with store_context(self.store):
            order = Order.objects.get(pk=paid.data['data']['id'])
            confirmation = order.funding_confirmation
            debit = order.store_card_payment
            original_result = debit.request.response
            self.assertIs(original_result['data']['commission_override'], locked)
            self.assertEqual(original_result['data']['commission_rate'], 20)
            self.service.commission_override = True
            self.service.commission_rate = 30
            self.service.save(update_fields=['commission_override', 'commission_rate'])
        staff = self.staff_http(['report:view', 'report:audit', 'order:view', 'order:dispatch', 'order:settle'])
        transfer_url = f'/api/admin/orders/{order.pk}/transfer/'
        fields = {'reason': '折扣卡服务前一次合法改派', 'transfers': [
            {'old_provider_id': self.provider.pk, 'new_provider_id': target.pk},
        ]}
        if locked:
            corruptions = ({'expected_income': None}, {'commission_override': None},
                           {'expected_income': 880.0}, {'commission_fixed': False}, {'amount': 1050.0})
            for changes in corruptions:
                with self.subTest(receipt=changes):
                    damaged = dict(original_result['data'])
                    for key, value in changes.items():
                        if value is None:
                            damaged.pop(key)
                        else:
                            damaged[key] = value
                    with store_context(self.store):
                        self.write_json_evidence(IdempotencyKey, debit.request_id, 'response',
                                                 original_result | {'data': damaged})
                    try:
                        blocked = staff.post(transfer_url, fields, format='json')
                        self.assertIn('原价签证或原分账待核对', blocked.data['msg'])
                        with store_context(self.store):
                            order.refresh_from_db()
                            card.refresh_from_db()
                            self.assertEqual(order.provider_account_id, self.provider.pk)
                            self.assertFalse(order.prestart_handoffs.exists())
                            self.assertFalse(order.transfer_limit_seats.exists())
                            self.assertFalse(order.transactions.exists())
                            self.assertEqual(card.principal_hundredths, OPENING_FEN * 10 - 10500)
                    finally:
                        with store_context(self.store):
                            self.write_json_evidence(IdempotencyKey, debit.request_id, 'response',
                                                     original_result)
        else:
            with store_context(self.store):
                level.commission_rate = 4
                level.save(update_fields=['commission_rate'])
            blocked = staff.post(transfer_url, fields, format='json')
            self.assertIn('实付不足以覆盖接替陪玩原价应得', blocked.data['msg'])
            with store_context(self.store):
                self.assertFalse(order.transfer_limit_seats.exists())
                self.assertFalse(order.prestart_handoffs.exists())
                self.assertFalse(order.transactions.exists())
                level.commission_rate = 30
                level.save(update_fields=['commission_rate'])
        with store_context(self.store):
            # Neither a new active promotion nor a new catalog override is part of the purchase.
            if not locked:
                self.service.commission_rate = 4
                self.service.save(update_fields=['commission_rate'])
            make_promotion(discount_rate=80, commission_type='FIXED', commission_fixed=50)
        response = staff.post(transfer_url, fields, format='json')
        self.assertEqual(response.data['code'], 0, response.data)
        again = staff.post(transfer_url, fields | {'transfers': [
            {'old_provider_id': target.pk, 'new_provider_id': self.provider.pk},
        ]}, format='json')
        self.assertIn('仅支持服务前一次合法改派', again.data['msg'])
        self.assertEqual(self.pay(**payment_fields).data.get('fundResult'), original_result)
        if not locked:
            payload = original_result['data']
            for corrupt in ({'commission_source': 'not-a-rule'},
                            {'provider': payload['provider'] | {'id': replacement.pk}}):
                with self.subTest(original_receipt=corrupt):
                    with store_context(self.store):
                        IdempotencyKey.objects.filter(pk=debit.request_id).update(
                            response=original_result | {'data': payload | corrupt})
                    try:
                        denied = self.pay(**payment_fields)
                        self.assertEqual(denied.status_code, 409, denied.data)
                        self.assertEqual(denied.data.get('errorCode'), 'FUND_RESULT_UNAVAILABLE', denied.data)
                        self.assertNotIn('fundResult', denied.data)
                        with store_context(self.store):
                            self.assertFalse(order.transactions.exists())
                            self.assertEqual(StoreCardOrderPayment.objects.filter(card=card).count(), 1)
                            card.refresh_from_db()
                            self.assertEqual(card.principal_hundredths, OPENING_FEN * 10 - 10500)
                    finally:
                        with store_context(self.store):
                            IdempotencyKey.objects.filter(pk=debit.request_id).update(response=original_result)
            with store_context(self.store):
                handoff = order.prestart_handoffs.get()
                original_share = handoff.old_snapshot
                handoff.old_snapshot = {key: value for key, value in original_share.items() if key != 'card_payment_origin'}
                handoff.save(update_fields=['old_snapshot'])
            try:
                review = self.pay(**payment_fields)
                self.assertEqual(review.data.get('errorCode'), 'FUND_RESULT_UNAVAILABLE', review.data)
            finally:
                with store_context(self.store):
                    handoff.old_snapshot = original_share
                    handoff.save(update_fields=['old_snapshot'])
            self.assertEqual(self.pay(**payment_fields).data.get('fundResult'), original_result)
        blocked = former.post(f'/api/orders/orders/{order.pk}/start/',
            {'entry_image': screenshot(), 'client_request_id': 'former-discounted-card-start'}, format='multipart')
        self.assertNotEqual(blocked.data['code'], 0, blocked.data)
        self.approve_fulfilled_order(order, incoming, staff)
        with store_context(self.store):
            order.refresh_from_db()
            handoff = order.prestart_handoffs.get()
            self.assertEqual((handoff.old_snapshot['provider_income'], handoff.new_snapshot['provider_income']),
                             (880, income))
            self.assertEqual((order.original_amount, order.amount, order.provider_income, order.shop_income),
                             (1100, 1050, income, shop_income))
            self.assertEqual(handoff.new_snapshot['settlement_base'], 1050)
            deadline = max(aftersale_deadline(order), order.consumption_ready_at)
            with settlement_time(deadline):
                old_share = handoff.old_snapshot
                handoff.old_snapshot = old_share | {'provider_income': 840}
                handoff.save(update_fields=['old_snapshot'])
                with self.assertRaisesRegex(SettlementError, '服务前改派原分账待核对'):
                    process_order(order.pk)
                self.assertFalse(order.transactions.exists())
                handoff.old_snapshot = old_share
                handoff.save(update_fields=['old_snapshot'])
                saved = handoff.new_snapshot
                for changes in ({'provider_income': float(income)}, {'commission_fixed': False}):
                    handoff.new_snapshot = saved | changes
                    self.write_json_evidence(type(handoff), handoff.pk, 'new_snapshot',
                                             handoff.new_snapshot)
                    with self.assertRaisesRegex(SettlementError, '服务前改派原分账待核对'):
                        process_order(order.pk)
                    self.assertFalse(order.transactions.exists())
                handoff.new_snapshot = saved
                self.write_json_evidence(type(handoff), handoff.pk, 'new_snapshot', saved)
                process_order(order.pk)
                self.assertFalse(process_order(order.pk))
            order.refresh_from_db()
            card.refresh_from_db()
            self.assertEqual(order.settled_at, deadline)
            self.assert_card_fee(order, 11000, 11000, 110)
            self.assertEqual(order.funding_confirmation, confirmation)
            self.assertIsNotNone(order.providers.get(provider_account=self.provider).released_at)
            self.assertFalse(order.transactions.filter(wallet__account=self.provider).exists())
            self.assertEqual(card.principal_hundredths, OPENING_FEN * 10 - 10500)
            self.assertEqual(order.transactions.get(tx_type='INCOME').wallet.account_id, target.pk)
            self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').wallet_id, get_platform_wallet().pk)
            self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'),
                                  [('INCOME', income), ('SHOP_INCOME', shop_income)])
            self.assertEqual(StoreCardOrderPayment.objects.filter(card=card).count(), 1)
            self.assert_wallet_unchanged()
            print(self.store.slug, order.order_no, debit.request.request_id, 'card debit 10500 hundredths',
                  f'original 1100 paid 1050 former 0 replacement {income} shop {shop_income} tenths', flush=True)
        self.assertEqual(self.pay(**payment_fields).data.get('fundResult'), original_result)

    @override_settings(ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True)
    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_snapshot_price_keeps_original_provider_income_and_posts_actual_shop_remainder(self):
        original_store = self.store
        for store in (original_store, self.make_store('xinan', 'store_b')):
            with self.subTest(store=store.slug), patch.object(self, 'store', store):
                if store != original_store:
                    self.prepare_card_order_owner()
                self.assert_discounted_card_settlement()

    def assert_discounted_card_settlement(self):
        from engagement.confirmation import aftersale_deadline, process_order

        sale, card = self.open_discounted_card()
        with store_context(self.store):
            self.service.commission_rate = 4
            self.service.save(update_fields=['commission_rate'])
        insufficient = self.pay(card_id=card.pk, expected_amount=950)
        self.assertEqual(insufficient.status_code, 409, insufficient.data)
        self.assertIn('店存卡实付不足以覆盖陪玩原价应得', insufficient.data['msg'])
        print(self.store.slug, self.payload()['client_request_id'], insufficient.status_code,
              insufficient.data['msg'], 'paid=950 original_provider=960 tenths', flush=True)
        with store_context(self.store):
            self.assertFalse(Order.objects.exists())
            self.assertFalse(StoreCardOrderPayment.objects.filter(card=card).exists())
            card.refresh_from_db()
            self.assertEqual(card.principal_hundredths, OPENING_FEN * 10)
            self.service.price = 1100
            self.service.commission_rate = 20
            self.service.save(update_fields=['price', 'commission_rate'])
        with self.settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True, ORDER_SETTLEMENT_MODE='COMPLETION'):
            blocked = self.pay(card_id=card.pk, expected_amount=1050)
            self.assertEqual(blocked.status_code, 409, blocked.data)
            self.assertIn('报单审核结算', blocked.data['msg'])
        paid = self.pay(card_id=card.pk, expected_amount=1050)
        self.assertEqual(paid.status_code, 200, paid.data)
        with store_context(self.store):
            order = Order.objects.get(pk=paid.data['data']['id'])
            self.service.commission_rate = 55
            self.service.save(update_fields=['commission_rate'])
        self.complete_and_approve(order)
        with store_context(self.store):
            order.refresh_from_db()
            deadline = max(aftersale_deadline(order), order.consumption_ready_at)
            with settlement_time(deadline):
                original_confirmation = order.funding_confirmation
                Order.objects.filter(pk=order.pk).update(
                    funding_confirmation=original_confirmation | {'price_signature': 'damaged'})
                with self.assertRaisesRegex(SettlementError, '原价签证或原分账待核对'):
                    process_order(order.pk)
                self.assertFalse(order.transactions.exists())
                Order.objects.filter(pk=order.pk).update(funding_confirmation=original_confirmation)
                process_order(order.pk)
                self.assertFalse(process_order(order.pk))
            order.refresh_from_db()
            card.refresh_from_db()
            self.assert_card_fee(order, 11000, 11000, 110)
            self.assertIsNotNone(order.settled_at)
            self.assertEqual((order.status, order.payment_status), ('COMPLETED', 'PAID'))
            self.assertEqual(order.providers.get().provider_income, 880)
            self.assertEqual(order.transactions.get(tx_type='SHOP_INCOME').wallet_id, get_platform_wallet().pk)
            self.assertCountEqual(order.transactions.values_list('tx_type', 'amount'),
                                  [('INCOME', 880), ('SHOP_INCOME', 170)])
            debit = order.store_card_payment
            self.assertEqual((debit.opening_credit.cash_proof_id, debit.request.request_id),
                             (sale.proof.pk, self.payload()['client_request_id']))
            self.assertEqual(card.principal_hundredths, OPENING_FEN * 10 - 10500)
            self.assert_wallet_unchanged()
            print(self.store.slug, self.store.database_alias, sale.proof.trade_no, f'card={card.pk}',
                  debit.request.request_id, order.order_no, 'GRABBED/PAID->COMPLETED/PAID', 'debit=10500 hundredths',
                  'provider=880 shop=170 tenths', f'card_principal={card.principal_hundredths}', flush=True)

    def assert_card_fee(self, order, original, net, expected):
        from django.utils import timezone
        from orders.platform_service_fee_refunds import fee_after_refunds
        from orders.platform_service_fee_period import fee_date_range

        if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
            self.assertFalse(order.platform_service_fees.exists())
            return
        order.refresh_from_db()
        fee = order.platform_service_fees.get()
        self.assertIsNone(fee.payment_id)
        self.assertEqual(fee.card_payment_id, order.store_card_payment.pk)
        self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths), (original, net))
        self.assertEqual(fee_after_refunds(fee), (expected, None), fee.review_reason)
        day = timezone.localdate(fee.settled_at)
        self.assertEqual(fee_date_range(day, day)['net_coin_hundredths'], expected)
        staff = self.staff_http(['order:view', 'order:platform_fee_view'])
        response = staff.get(f'/api/admin/orders/{order.pk}/platform-service-fee/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['fee_coin_hundredths'], expected)
        from stores.db import transaction
        with transaction.atomic():
            if net:
                type(fee).objects.filter(pk=fee.pk).update(license_terms={})
            else:
                Order.objects.filter(pk=order.pk).update(completed_at=fee.settled_at)
            self.assertEqual(fee_date_range(day, day)['pending_accrual_order_ids'], [order.pk])
            transaction.set_rollback(True)
        if order.prestart_handoffs.exists():
            with transaction.atomic():
                provider = order.provider_account
                type(provider).objects.filter(pk=provider.pk).update(business_cycle=provider.business_cycle + 1)
                self.assertEqual(fee_date_range(day, day)['net_coin_hundredths'], expected)
                transaction.set_rollback(True)
