from datetime import datetime, time, timedelta
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITransactionTestCase

from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog
from console.points_redemption_config import save_points_terms
from engagement.confirmation import aftersale_deadline, process_order
from engagement.models import MemberProfile, PointLedger
from engagement.services import change_points, config
from orders.main_order_waiver import AUDIT_RESOURCE, SCOPE
from orders.models import Order, OrderPointsRefund, PlatformServiceFeeAccrual
from orders.platform_service_fee_points import fee_for_settled_points
from orders.points_service_refund import _plan
from orders.tests import test_main_order_waiver as waiver
from orders.tests import test_release_flow as flow
from orders.tests.test_points_recharge_closure import POINTS_RECHARGE_SETTINGS
from stores.context import store_context
from stores.db import transaction
from wallet.models import IdempotencyKey, Transaction, Wallet, WalletBookWriteGate
from common.test_pk_alignment import align_store_pks_method


POINTS_WAIVER_SETTINGS = {
    **POINTS_RECHARGE_SETTINGS, **waiver.WAIVER_SETTINGS,
    'SERVICE_POINTS_MYSQL_ENABLED': settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_CHECKOUT_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_ASSIGN_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_REPORT_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_FUNDING_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'SERVICE_POINTS_SETTLEMENT_TESTING': not settings.ISOLATED_CONTROL_PLANE,
    'WALLET_HUNDREDTHS_API_ENABLED': True, 'WALLET_BOOK_WRITE_GATE_ENABLED': settings.ISOLATED_CONTROL_PLANE,
}


@override_settings(**POINTS_WAIVER_SETTINGS)
class PointsMainOrderWaiverTest(waiver.WaiverFixture, APITransactionTestCase):
    reset_sequences = True

    def paid_order(self, host, *, commission=30, available=6, current_book=True, prepaid_lots=(500,), price=100,
                   points_paid=20000):
        if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
            WalletBookWriteGate.objects.get_or_create(pk=1)
        self.prepare_store(host)
        if current_book and settings.ISOLATED_CONTROL_PLANE:
            waiver.MainOrderWaiverTest.use_hundredth_wallets(self)
        unit = self.provider_wallet.coin_units_per_coin
        self.service.commission_override = True
        self.service.commission_rate = commission
        self.service.price = price * 10
        self.service.save(update_fields=['commission_override', 'commission_rate', 'price'])
        if available:
            self.fund_provider(available * 10, 't236-provider-funds')
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/escorts/{self.profile.pk}/deposit-topups/', {
            'amount': 100, 'reason': '隔离现金押金收据', 'reference': 'T236-DEP',
            'client_request_id': 't236-deposit',
        }, format='json'))
        for number, amount in enumerate(prepaid_lots, 1):
            suffix = '' if number == 1 else f'-{number}'
            self.ok(self.client.post('/api/admin/wallets/recharge/', {
                'account_id': self.buyer.pk, 'amount': amount * unit, 'gift_amount': 0, 'coin_units_per_coin': unit,
                'trade_no': f'T236-PREPAID{suffix}', 'proof_image': flow.screenshot(),
                'client_request_id': f't236-recharge{suffix}',
            }, format='multipart'))
        member, _ = MemberProfile.objects.get_or_create(account=self.buyer)
        change_points(member, points_paid, 't236-award', 'TEST_AWARD', '隔离测试积分')
        config()
        save_points_terms(group_point_hundredths=10000, group_coin_units=2_000_000 // points_paid, max_ratio_basis_points=5000,
                          version=0, audit=lambda *_: None)
        self.login(self.boss)
        options = self.ok(self.client.post('/api/orders/discount-options-preview/',
                                           {'service_id': self.service.pk}, format='json'))
        body = {'service_id': self.service.pk, 'discount_selection_token': options['options'][0]['selection_token'],
                'provider_ids': [self.escort.pk], 'dispatch_mode': 'BOSS_SELECT', 'dispatch_route': 'PUBLIC',
                'support_contact_id': self.card.pk, 'coin_units_per_coin': unit, 'client_request_id': 't236-buy'}
        quote = self.ok(self.client.post('/api/orders/quote/', {**body, 'preview_points_hundredths': points_paid},
                                         format='json'))
        preview = quote['points_preview']
        self.assertEqual((preview['discount_units'], preview['estimated_payable_units']), (20 * unit, (price - 20) * unit))
        body['points_checkout_test_token'] = preview['checkout_test_token']
        if unit == 100:
            body['expected_amount'] = quote['amount']
        order = Order.objects.get(pk=self.ok(self.client.post('/api/orders/create/', body, format='json'))['id'])
        flow.ReleaseFlowTest.finish(self, order)
        order.refresh_from_db()
        self.assertEqual((order.status, order.payment_status, order.settled_at), ('COMPLETED', 'PAID', None))
        self.login(self.admin)
        return order, unit

    def request_body(self, order, unit):
        return self.payload(order, refund_amount=80 * unit, full_waiver_equivalent_amount=100 * unit,
                            coin_units_per_coin=unit, client_request_id='t236-original-waiver')

    def read(self, body):
        return self.client.get(self.route, {'order_id': body['order_id'], 'client_request_id': body['client_request_id']})

    def books(self, order):
        return (list(Wallet.objects.order_by('pk').values_list('pk', 'balance')),
                MemberProfile.objects.get(account=self.buyer).points_balance,
                list(order.funding_allocations.order_by('pk').values_list('lot_id', 'refunded_amount', 'lot__remaining')),
                list(order.transactions.order_by('pk').values_list('pk', 'tx_type', 'amount')),
                list(PointLedger.objects.filter(order=order).order_by('pk').values_list('kind', 'amount')),
                list(order.refund_records.values_list('pk', 'amount')),
                list(OrderPointsRefund.objects.filter(redemption__order=order).values_list('pk', 'coin_units')),
                list(order.aftersales.values_list('pk', 'status')),
                list(AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE).values_list('pk', flat=True)),
                list(IdempotencyKey.objects.filter(scope=SCOPE).values_list('request_id', flat=True)))

    @skipUnless(settings.ISOLATED_CONTROL_PLANE and connections['default'].vendor == 'mysql',
                'Requires registered native MySQL wallets in two isolated stores')
    def test_t236_first_partial_waiver_both_stores(self):
        from orders.points_refunded_funding import plan_refunded_order

        foreign = None
        identities = []
        for slug, host, alias, equivalent, coins, points in (
                ('shenglang', 'sl.esports.club', waiver.STORE_ALIAS, 1, 0, 200),
                ('xinan', 'xa.esports.club', 'store_b', 3, 2, 600)):
            with store_context(waiver.waiver_store(slug, alias)):
                order, unit = self.paid_order(host)
                payment = order.points_redemption
                self.assertEqual((payment.payment.amount, payment.ledger.amount), (-80 * unit, -20000))
                body = self.payload(order, refund_amount=coins * unit, coin_units_per_coin=unit,
                                    partial_waiver_equivalent_amount=equivalent * unit,
                                    reason='门店批准积分主单部分免单',
                                    client_request_id='t236-partial-original')
                before = self.books(order)
                if foreign:
                    self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + foreign)
                    self.assertEqual(self.client.post(self.route, body, format='json').status_code, 401)
                    self.login(self.admin)
                for invalid in ({**body, 'refund_amount': (coins + 1) * unit},
                                {**body, 'partial_waiver_equivalent_amount': 100 * unit}):
                    self.assertEqual(self.client.post(self.route, invalid, format='json').status_code, 400)
                self.assertEqual(self.books(order), before)
                posted = self.ok(self.client.post(self.route, body, format='json'))
                assets = order.refund_records.get().points_refund
                self.assertEqual((assets.redemption_id, assets.equivalent_units, assets.coin_units,
                                  assets.points_ledger.amount, assets.prepaid_units, assets.is_final),
                                 (payment.pk, equivalent * 10, coins * 10, points, coins * 10, False))
                self.assertEqual(assets.coin_transaction.amount if assets.coin_transaction else None,
                                 coins * unit if coins else None)
                self.assertEqual((posted['pending_deduction'], posted['wallet_deduction'],
                                  posted['deposit_deduction'], posted['rounding_to_store']), (coins * unit, 0, 0, 0))
                self.assertEqual(Wallet.objects.get(account=self.buyer).balance, (420 + coins) * unit)
                self.assertEqual(Wallet.objects.get(pk=self.provider_wallet.pk).balance, 6 * unit)
                self.profile.refresh_from_db()
                self.assertEqual(self.profile.deposit_paid_hundredths, 1000)
                self.assertEqual(order.funding_allocations.get().refunded_amount, coins * unit)
                self.assertEqual(MemberProfile.objects.get(account=self.buyer).points_balance, points)
                case = order.aftersales.get()
                approval = AdminAuditLog.objects.get(pk=posted['approval_id'])
                self.assertEqual((approval.request_body['approved_amount'],
                                  approval.request_body['partial_waiver_equivalent_amount'],
                                  approval.operator_account_id, case.status, case.resolved_at),
                                 (coins * unit, equivalent * unit, self.accounts[self.admin.pk].pk,
                                  'PARTIALLY_REFUNDED', assets.created_at))
                order.refresh_from_db()
                self.assertEqual((order.status, order.payment_status, order.settled_at),
                                 ('COMPLETED', 'PARTIALLY_REFUNDED', None))
                with transaction.atomic():
                    cash = plan_refunded_order(order.pk)
                    self.assertEqual((cash.net_principal_units, cash.provider_income_units,
                                      cash.store_income_units, cash.remaining_units),
                                     ((80 - coins) * 10, (70 - coins) * 10, 100, 0))
                after = self.books(order)
                self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
                for field in ('refund_amount', 'partial_waiver_equivalent_amount'):
                    self.assertEqual(self.client.post(self.route, {**body, field: body[field] + unit},
                                                      format='json').status_code, 409)
                self.assertEqual(self.client.post(self.route, {**body, 'client_request_id': 't236-second-waiver'},
                                                  format='json').status_code, 400)
                read = self.ok(self.read(body))
                self.assertEqual((read['refund_amount'], read['partial_waiver_equivalent_amount'],
                                  read['returned_points_hundredths'], read['refund_id']),
                                 (coins * unit, equivalent * unit, points, assets.refund_id))
                self.assertEqual(self.books(order), after)
                self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                                 [('PAY', -80 * unit)] + ([('REFUND', coins * unit)] if coins else []))
                foreign = issue_account_tokens(self.accounts[self.admin.pk])[0]
                identities.append((order.pk, payment.pk, payment.payment_id, assets.refund_id))
                day = timezone.localdate(assets.created_at).isoformat()
                roi = self.operating_roi(day, day)
                self.assertEqual((roi['paid_consumption_fen'], roi['refunded_consumption_fen'],
                                  roi['net_consumption_fen'], roi['refunded_points_hundredths'],
                                  roi['refunded_points_value_fen'], roi['provider_cost_fen'],
                                  roi['realized_shop_income_fen']),
                                 (800, coins * 10, 800 - coins * 10, points, points // 100,
                                  700 - coins * 10, 0))
                self.login(self.boss)
                rows = self.ok(self.client.get('/api/orders/orders/'))
                self.assertFalse(next(row for row in rows if row['id'] == order.pk)['fully_waived'])
                self.login(self.provider)
                self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 1)
                self.login(self.admin)
                PointLedger.objects.filter(pk=assets.points_ledger_id).update(amount=points - 1)
                damaged = self.books(order)
                self.assertEqual(self.read(body).status_code, 409)
                self.assertEqual(self.client.post(self.route, body, format='json').status_code, 409)
                self.assertEqual(self.books(order), damaged)
                print(f'T236 partial {slug} {order.order_no} payment={payment.payment_id} refund={assets.refund_id} '
                      f'request={body["client_request_id"]} units={unit} equivalent={equivalent * unit} '
                      f'coin_credit={assets.coin_transaction_id} points_credit={assets.points_ledger_id} '
                      f'points_hundredths={points} approval={approval.pk} case={case.pk}', flush=True)
        self.assertEqual(identities[0], identities[1])

    @skipUnless(settings.ISOLATED_CONTROL_PLANE and connections['default'].vendor == 'mysql',
                'Requires registered native MySQL wallets in two isolated stores')
    def test_t236_two_coin_waiver_matures_and_replays_in_both_stores(self):
        from engagement.models import ConsumptionConfirmation
        from engagement.tasks import confirm_due_consumption
        from orders.models import OrderPointsFundingAllocation, PointsNegotiationPosting
        from orders.points_main_order_waiver import POINTS_PROOF
        from wallet.settlement_display import precise_report_income
        from orders.points_settlement import verified_order_settlement_display

        for slug, host, alias in (
                ('shenglang', 'sl.esports.club', waiver.STORE_ALIAS),
                ('xinan', 'xa.esports.club', 'store_b')):
            with self.subTest(store=slug), store_context(waiver.waiver_store(slug, alias)):
                order, units = self.paid_order(host, prepaid_lots=(79, 421))
                self.assertEqual(units, 100)
                body = self.payload(order, refund_amount=200, coin_units_per_coin=units,
                                    partial_waiver_equivalent_amount=300, reason='核对实际退币后的原收益',
                                    client_request_id='t236-partial-original')
                posted = self.ok(self.client.post(self.route, body, format='json'))
                assets = order.refund_records.get().points_refund
                original = self.ok(self.read(body))
                self.assertEqual((original['refund_amount'], original['returned_points_hundredths'],
                                  original['partial_waiver_equivalent_amount']), (200, 600, 300))
                payment = assets.redemption.payment
                first, second = order.funding_allocations.select_related('lot').order_by('pk')
                self.assertEqual((payment.amount, assets.redemption.ledger.amount, assets.coin_transaction.amount,
                                  assets.points_ledger.amount, first.refunded_amount, second.refunded_amount,
                                  first.lot.remaining, second.lot.remaining),
                                 (-8000, -20000, 200, 600, 200, 0, 200, 42000))
                self.assertEqual((posted['pending_before'], posted['pending_deduction'], posted['pending_remaining']),
                                 (7000, 200, 6800))
                report = order.provider_reports.get()
                self.login(self.provider)
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                          {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {'commission_rate': 0}))
                self.login(self.admin)
                from console.serializers_wallet import pending_report_order_block_q
                pending = order.provider_reports.filter(pk=report.pk, status='PENDING')
                self.assertTrue(pending.exists())
                self.assertFalse(pending.filter(pending_report_order_block_q(pending)).exists())
                self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
                before = self.books(order)
                with flow.settlement_time(aftersale_deadline(order) - timedelta(seconds=1)):
                    process_order(order.pk)
                    self.assertEqual(self.books(order), before)
                maturity = aftersale_deadline(order) + timedelta(days=1)
                with flow.settlement_time(maturity):
                    redeemed = assets.redemption.ledger
                    for invalid, values in (
                            ('pay', {'amount': -7999}),
                            ('coin', {'balance_before': assets.coin_transaction.balance_before + 1,
                                      'balance_after': assets.coin_transaction.balance_after + 1}),
                            ('redemption', {'balance_after': redeemed.balance_after + 1}),
                            ('points', {'balance_after': assets.points_ledger.balance_after + 1}),
                            ('principal', {'refunded_amount': 100})):
                        rows = {'pay': order.transactions.filter(pk=payment.pk),
                                'coin': order.transactions.filter(pk=assets.coin_transaction_id),
                                'redemption': PointLedger.objects.filter(pk=redeemed.pk),
                                'points': PointLedger.objects.filter(pk=assets.points_ledger_id),
                                'principal': order.funding_allocations.filter(pk=first.pk)}[invalid]
                        with self.subTest(evidence=invalid), transaction.atomic():
                            rows.update(**values)
                            if invalid == 'redemption':
                                PointLedger.objects.filter(pk=assets.points_ledger_id).update(
                                    balance_after=assets.points_ledger.balance_after + 1)
                            if invalid == 'principal':
                                order.funding_allocations.filter(pk=second.pk).update(refunded_amount=100)
                            damaged = self.books(order)
                            self.assertEqual(self.client.post(self.route, body, format='json').status_code, 409)
                            with self.assertRaises(ValidationError):
                                process_order(order.pk)
                            self.assertEqual(self.books(order), damaged)
                            transaction.set_rollback(True)
                    self.assertEqual(self.books(order), before)
                    confirm_due_consumption()
                    order.refresh_from_db()
                    settled = order.points_settlement
                    person = settled.persons.get()
                    self.assertEqual((settled.paid_units, settled.principal_units, settled.provider_units,
                                      settled.store_units, settled.funding_units, settled.recovery_units),
                                     (780, 780, 680, 100, 0, 0))
                    self.assertEqual((person.income_transaction.amount, settled.store_transaction.amount,
                                      person.income_transaction.created_at, settled.store_transaction.created_at),
                                     (6800, 1000, person.settled_at, order.settled_at))
                    self.assertLess(assets.created_at, order.settled_at)
                    self.assertEqual(verified_order_settlement_display(order), 'SETTLED')
                    self.assertEqual(precise_report_income(order.provider_reports.get()),
                                     {'coin_units_per_coin': 100, 'expected_income': 6800,
                                      'posted_income': 6800, 'posted_at': person.settled_at})
                    self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                                     [('PAY', -8000), ('REFUND', 200), ('INCOME', 6800), ('SHOP_INCOME', 1000)])
                    self.assertEqual((Wallet.objects.get(account=self.buyer).balance,
                                      Wallet.objects.get(pk=self.provider_wallet.pk).balance,
                                      MemberProfile.objects.get(account=self.buyer).points_balance),
                                     (42200, 7400, 600))
                    settled_books = self.books(order)
                    confirm_due_consumption()
                    process_order(order.pk)
                    self.assertEqual(self.books(order), settled_books)
                    self.assertFalse(ConsumptionConfirmation.objects.filter(order=order).exists())
                    self.assertFalse(OrderPointsFundingAllocation.objects.filter(redemption=assets.redemption).exists())
                    self.assertFalse(PointsNegotiationPosting.objects.filter(points_refund=assets).exists())
                    self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
                    self.assertEqual(self.ok(self.read(body)), original)
                    day = timezone.localdate(order.settled_at).isoformat()
                    roi = self.operating_roi(day, day)
                    self.assertEqual(roi['realized_shop_income_fen'], 100)
                    period = self.operating_roi(timezone.localdate(payment.created_at).isoformat(), day)
                    self.assertEqual((period['paid_consumption_fen'], period['refunded_consumption_fen'],
                                      period['net_consumption_fen'], period['refunded_points_hundredths'],
                                      period['refunded_points_value_fen'], period['provider_cost_fen'],
                                      period['realized_shop_income_fen']), (800, 20, 780, 600, 6, 680, 100))
                    refund = assets.refund
                    proof = refund.benefit_effects
                    try:
                        refund.benefit_effects = {key: value for key, value in proof.items() if key != POINTS_PROOF}
                        refund.save(update_fields=['benefit_effects'])
                        self.assertEqual(self.read(body).status_code, 409)
                        self.assertNotEqual(verified_order_settlement_display(order), 'SETTLED')
                        damaged_roi = self.operating_roi(day, day)
                        self.assertIn(order.pk, damaged_roi['unknown_cost_order_ids'])
                        self.assertIsNone(damaged_roi['realized_shop_income_fen'])
                    finally:
                        refund.benefit_effects = proof
                        refund.save(update_fields=['benefit_effects'])
                    print(f'T236 positive {slug} {order.order_no} payment={payment.pk} refund={assets.refund_id} '
                          f'approval={posted["approval_id"]} coin_credit={assets.coin_transaction_id} '
                          f'points_debit={redeemed.pk} points_credit={assets.points_ledger_id} allocations={first.pk},{second.pk} '
                          f'income={person.income_transaction_id} shop={settled.store_transaction_id} '
                          f'arrival={order.settled_at.isoformat()}', flush=True)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE and connections['default'].vendor == 'mysql',
                'Requires registered native MySQL wallets in two isolated stores')
    def test_t236_other_partial_amounts_use_original_payment_in_both_stores(self):
        from engagement.tasks import confirm_due_consumption
        from orders.points_settlement import verified_order_settlement_display

        for slug, host, alias, equivalent, returned_coins, points_paid, returned_points in (
                ('shenglang', 'sl.esports.club', waiver.STORE_ALIAS, 11, 8, 20000, 2178),
                ('xinan', 'xa.esports.club', 'store_b', 17, 13, 10000, 1683)):
            with self.subTest(store=slug), store_context(waiver.waiver_store(slug, alias)):
                order, units = self.paid_order(host, price=101, commission=31, points_paid=points_paid)
                save_points_terms(group_point_hundredths=10000, group_coin_units=300, max_ratio_basis_points=5000,
                                  version=order.points_redemption.config_version, audit=lambda *_: None)
                body = self.payload(order, refund_amount=returned_coins * units, coin_units_per_coin=units,
                                    partial_waiver_equivalent_amount=equivalent * units,
                                    reason='核对不同的首次部分免单金额', client_request_id='t236-other-partial')
                before = self.books(order)
                wrong_amount = {**body, 'refund_amount': body['refund_amount'] + units}
                self.assertEqual(self.client.post(self.route, wrong_amount, format='json').status_code, 400)
                self.assertEqual(self.books(order), before)
                posted = self.ok(self.client.post(self.route, body, format='json'))
                assets = order.refund_records.get().points_refund
                credit = assets.coin_transaction
                self.assertEqual((assets.redemption.payment.amount, assets.redemption.ledger.amount, credit.amount,
                                  assets.points_hundredths, posted['pending_before'], posted['pending_deduction']),
                                 (-8100, -points_paid, returned_coins * units, returned_points, 6969, returned_coins * units))
                if returned_points:
                    self.assertEqual(assets.points_ledger.amount, returned_points)
                else:
                    self.assertIsNone(assets.points_ledger_id)
                report = order.provider_reports.get()
                self.login(self.provider)
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                          {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {'commission_rate': 0}))
                self.login(self.admin)
                self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
                with flow.settlement_time(aftersale_deadline(order) + timedelta(days=1)):
                    with transaction.atomic():
                        order.transactions.filter(pk=credit.pk).update(amount=credit.amount + units,
                                                                    balance_after=credit.balance_after + units)
                        damaged = self.books(order)
                        self.assertEqual(self.client.post(self.route, body, format='json').status_code, 409)
                        with self.assertRaises(ValidationError):
                            process_order(order.pk)
                        self.assertEqual(self.books(order), damaged)
                        transaction.set_rollback(True)
                    confirm_due_consumption()
                    order.refresh_from_db()
                    settled = order.points_settlement
                    person = settled.persons.get()
                    self.assertEqual((settled.paid_units, settled.principal_units, settled.provider_units,
                                      settled.store_units, person.income_transaction.amount, settled.store_transaction.amount),
                                     ((81 - returned_coins) * 10, (81 - returned_coins) * 10, 697 - returned_coins * 10,
                                      113, 6969 - returned_coins * units, 1131))
                    self.assertEqual(verified_order_settlement_display(order), 'SETTLED')
                    self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
                    self.assertEqual(self.ok(self.read(body))['returned_points_hundredths'], returned_points)
                    print(f'T236 variable {slug} {order.order_no} payment={assets.redemption.payment_id} '
                          f'approval={posted["approval_id"]} refund={assets.refund_id} equivalent={equivalent * units} '
                          f'returned_coin={credit.amount} returned_points={assets.points_hundredths} '
                          f'provider_income={person.income_transaction.amount} store_income={settled.store_transaction.amount}',
                          flush=True)

    def approve_waiver_fixture_report(self, order):
        report = order.provider_reports.get()
        self.login(self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                  {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {'commission_rate': 0}))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
        return report

    @skipUnless(settings.ISOLATED_CONTROL_PLANE and connections['default'].vendor == 'mysql',
                'Requires registered native MySQL wallets in two isolated stores')
    def test_t236_zero_net_waiver_settles_without_a_provider_credit(self):
        from engagement.tasks import confirm_due_consumption
        from wallet.settlement_display import precise_report_income

        for slug, host, alias in (
                ('shenglang', 'sl.esports.club', waiver.STORE_ALIAS),
                ('xinan', 'xa.esports.club', 'store_b')):
            with self.subTest(store=slug), store_context(waiver.waiver_store(slug, alias)):
                order, units = self.paid_order(host)
                body = self.payload(order, refund_amount=70 * units, coin_units_per_coin=units,
                                    partial_waiver_equivalent_amount=88 * units, reason='核对零净收益',
                                    client_request_id='t236-zero-net-waiver')
                posted = self.ok(self.client.post(self.route, body, format='json'))
                self.assertEqual((posted['pending_deduction'], posted['pending_remaining'],
                                  posted['wallet_deduction'], posted['returned_points_hundredths']),
                                 (7000, 0, 0, 17600))
                original = self.ok(self.read(body))
                report = self.approve_waiver_fixture_report(order)
                with flow.settlement_time(aftersale_deadline(order) + timedelta(days=1)):
                    confirm_due_consumption()
                    order.refresh_from_db()
                    settled = order.points_settlement
                    person = settled.persons.get()
                    self.assertIsNotNone(order.settled_at)
                    self.assertIsNotNone(person.settled_at)
                    self.assertIsNone(person.income_transaction_id)
                    self.assertEqual((person.amount, settled.principal_units, settled.provider_units,
                                      settled.store_units, settled.store_transaction.amount), (0, 100, 0, 100, 1000))
                    self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                                     [('PAY', -8000), ('REFUND', 7000), ('SHOP_INCOME', 1000)])
                    self.assertEqual(Wallet.objects.get(pk=self.provider_wallet.pk).balance, 600)
                    self.assertEqual(MemberProfile.objects.get(account=self.buyer).points_balance, 17600)
                    settled_books = self.books(order)
                    confirm_due_consumption()
                    process_order(order.pk)
                    self.assertEqual(self.books(order), settled_books)
                    self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
                    self.assertEqual(self.ok(self.read(body)), original)
                    end = timezone.localdate(settled.store_transaction.created_at).isoformat()
                    start = timezone.localdate(order.points_redemption.payment.created_at).isoformat()
                    roi = self.operating_roi(start, end)
                    self.assertEqual((roi['net_consumption_fen'], roi['provider_cost_fen'], roi['realized_shop_income_fen']),
                                     (100, 0, 100))
                    self.login(self.provider)
                    detail = self.ok(self.client.get(f'/api/orders/orders/{order.pk}/'))
                    self.assertEqual(detail['settlement_status'], 'SETTLED')
                    amounts = {'coin_units_per_coin': 100, 'expected_income': 0, 'posted_income': 0, 'posted_at': None}
                    self.assertEqual(detail['precise_income'], amounts)
                    self.assertEqual(precise_report_income(report), amounts)
                    print(f'T236 zero net {slug} {order.order_no} payment={order.points_redemption.payment_id} '
                          f'approval={posted["approval_id"]} refund={posted["refund_id"]} '
                          f'settled={order.settled_at.isoformat()} store_credit={settled.store_transaction_id}',
                          flush=True)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE and connections['default'].vendor == 'mysql',
                'Requires registered native MySQL wallets in two isolated stores')
    def test_t236_new_zero_net_waiver_rejected_after_actual_income(self):
        from engagement.tasks import confirm_due_consumption

        for slug, host, alias in (
                ('shenglang', 'sl.esports.club', waiver.STORE_ALIAS),
                ('xinan', 'xa.esports.club', 'store_b')):
            with self.subTest(store=slug), store_context(waiver.waiver_store(slug, alias)):
                order, units = self.paid_order(host)
                self.approve_waiver_fixture_report(order)
                with flow.settlement_time(aftersale_deadline(order) + timedelta(days=1)):
                    confirm_due_consumption()
                    order.refresh_from_db()
                    income = order.points_settlement.persons.get().income_transaction
                    self.assertEqual(income.amount, 7000)
                    before = self.books(order)
                    body = self.payload(order, refund_amount=70 * units, coin_units_per_coin=units,
                                        partial_waiver_equivalent_amount=88 * units, reason='核对已到账拒绝免单',
                                        client_request_id='t236-zero-net-after-income')
                    denied = self.client.post(self.route, body, format='json')
                    self.assertEqual(denied.status_code, 400, denied.data)
                    self.assertIn('未结算', str(denied.data))
                    self.assertEqual(self.read(body).status_code, 404)
                    self.assertEqual(self.books(order), before)
                    self.assertFalse(order.refund_records.exists())
                    self.assertEqual(Wallet.objects.get(pk=self.provider_wallet.pk).balance, 7600)
                    print(f'T236 after income {slug} {order.order_no} income={income.pk} '
                          f'amount={income.amount} rejected={denied.status_code}', flush=True)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE and connections['default'].vendor == 'mysql',
                'Requires a registered native MySQL wallet')
    def test_t236_wallet_burden_does_not_enter_pending_only_maturity(self):
        with store_context(waiver.waiver_store('shenglang', waiver.STORE_ALIAS)):
            order, units = self.paid_order('sl.esports.club')
            body = self.payload(order, refund_amount=72 * units, coin_units_per_coin=units,
                                partial_waiver_equivalent_amount=90 * units, reason='核对有陪玩钱包承担的免单',
                                client_request_id='t236-wallet-burden')
            posted = self.ok(self.client.post(self.route, body, format='json'))
            self.assertEqual((posted['pending_deduction'], posted['wallet_deduction'], posted['deposit_deduction']),
                             (70 * units, 2 * units, 0))
            before = self.books(order)
            self.assertEqual(self.ok(self.read(body))['refund_id'], posted['refund_id'])
            with flow.settlement_time(aftersale_deadline(order) + timedelta(days=1)):
                with self.assertRaises(ValidationError):
                    process_order(order.pk)
            order.refresh_from_db()
            self.assertIsNone(order.settled_at)
            self.assertEqual(self.books(order), before)
            self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)

    @skipUnless(settings.ISOLATED_CONTROL_PLANE and connections['default'].vendor == 'mysql',
                'Requires registered native MySQL wallets in two isolated stores')
    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    def test_t236_points_only_waiver_matures_and_replays_in_both_stores(self):
        from console.payroll_refund_performance import monthly_payment_refund_events
        from engagement.models import ConsumptionConfirmation
        from engagement.services import locked_profile
        from engagement.tasks import confirm_due_consumption
        from orders.points_main_order_waiver import POINTS_PROOF
        from orders.points_settlement import verified_order_settlement_display
        from orders.services import _credit_wallet
        from stores.db import connection
        from wallet.settlement_display import precise_report_income

        for slug, host, alias in (
                ('shenglang', 'sl.esports.club', waiver.STORE_ALIAS),
                ('xinan', 'xa.esports.club', 'store_b')):
            with store_context(waiver.waiver_store(slug, alias)):
                order, units = self.paid_order(host)
                prior_points = 125 if slug == 'xinan' else 0
                if prior_points:
                    with transaction.atomic():
                        change_points(locked_profile(self.buyer), prior_points, 't236-other-points',
                                      'TEST_AWARD', '退款前独立积分事件')
                body = self.payload(order, refund_amount=0, coin_units_per_coin=units,
                                    partial_waiver_equivalent_amount=units, reason='核对仅返还积分的免单',
                                    client_request_id='t236-points-only-maturity')
                posted = self.ok(self.client.post(self.route, body, format='json'))
                assets = order.refund_records.get().points_refund
                before = self.books(order)
                with flow.settlement_time(aftersale_deadline(order) - timedelta(seconds=1)):
                    process_order(order.pk)
                self.assertEqual(before, self.books(order))
                self.assertFalse(PlatformServiceFeeAccrual.objects.filter(order=order).exists())
                with flow.settlement_time(aftersale_deadline(order) + timedelta(seconds=1)):
                    process_order(order.pk)
                self.assertFalse(hasattr(Order.objects.get(pk=order.pk), 'points_settlement'))
                self.assertEqual(before, self.books(order))
                report = order.provider_reports.get()
                self.login(self.provider)
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                          {'kind': 'RESULT', 'image': flow.screenshot()}, format='multipart'))
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {'commission_rate': 0}))
                self.login(self.admin)
                self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/'))
                maturity_day = timezone.localdate(aftersale_deadline(order) + timedelta(days=1))
                maturity = timezone.make_aware(datetime.combine(maturity_day, time(23, 59, 59)))
                provider_at, shop_at = maturity + timedelta(seconds=2), maturity + timedelta(seconds=3)

                def post_across_midnight(**kwargs):
                    credit = _credit_wallet(**kwargs)
                    instant = shop_at if kwargs.get('platform') else provider_at
                    timestamp = int(instant.timestamp())
                    with connection.cursor() as cursor:
                        cursor.execute('SET SESSION timestamp = %s', [timestamp])
                    return credit

                with flow.settlement_time(maturity):
                    with transaction.atomic():
                        PointLedger.objects.filter(pk=assets.points_ledger_id).update(amount=199)
                        with self.assertRaises(ValidationError):
                            process_order(order.pk)
                        transaction.set_rollback(True)
                    self.assertEqual(before, self.books(order))
                    for anomaly in ('balance', 'consumption_points', 'consumption_receipt'):
                        with self.subTest(store=slug, anomaly=anomaly), transaction.atomic():
                            if anomaly == 'balance':
                                PointLedger.objects.filter(pk=assets.points_ledger_id).update(balance_after=prior_points + 201)
                            elif anomaly == 'consumption_points':
                                change_points(locked_profile(self.buyer), 100, f'{body["client_request_id"]}:stray',
                                              'CONSUMPTION', '孤立实销积分测试', order=order)
                            else:
                                ConsumptionConfirmation.objects.create(order=order, account=self.buyer,
                                    business_cycle=order.business_cycle, amount=order.amount)
                            disputed_books = self.books(order)
                            self.assertEqual(self.client.post(self.route, body, format='json').status_code, 409)
                            with self.assertRaises(ValidationError):
                                process_order(order.pk)
                            self.assertEqual(disputed_books, self.books(order))
                            transaction.set_rollback(True)
                    self.assertEqual(before, self.books(order))
                    with patch('orders.services._credit_wallet', side_effect=post_across_midnight):
                        confirm_due_consumption()
                    after = self.books(order)
                    process_order(order.pk)
                    self.assertEqual(after, self.books(order))
                    order.refresh_from_db()
                    settlement = order.points_settlement
                    income = settlement.persons.get().income_transaction
                    shop = settlement.store_transaction
                    self.assertEqual((order.status, order.payment_status, order.refunded_at, order.settled_at),
                                     ('COMPLETED', 'PARTIALLY_REFUNDED', assets.created_at, shop_at))
                    self.assertEqual((income.amount, shop.amount, income.created_at, shop.created_at),
                                     (7000, 1000, provider_at, shop_at))
                    self.assertEqual(Wallet.objects.get(pk=self.provider_wallet.pk).balance, 7600)
                    self.assertEqual(Wallet.objects.get(account=self.buyer).balance, 42000)
                    self.assertEqual(MemberProfile.objects.get(account=self.buyer).points_balance, prior_points + 200)
                    self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount')),
                                     [('PAY', -8000), ('INCOME', 7000), ('SHOP_INCOME', 1000)])
                    self.assertEqual(verified_order_settlement_display(order), 'SETTLED')
                    self.assertEqual(precise_report_income(order.provider_reports.get()),
                                     {'coin_units_per_coin': 100, 'expected_income': 7000,
                                      'posted_income': 7000, 'posted_at': provider_at})
                    fee = order.platform_service_fees.get()
                    self.assertEqual((fee.original_coin_hundredths, fee.net_original_coin_hundredths), (10000, 9980))
                    self.assertEqual(fee_for_settled_points(fee), (None, 'LICENSE_UNCONFIRMED'))
                    self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)
                    read = self.ok(self.read(body))
                    self.assertEqual((read['refund_amount'], read['partial_waiver_equivalent_amount'],
                                      read['returned_points_hundredths'], read['refund_id']), (0, 100, 200, assets.refund_id))
                    day, end = (timezone.localdate(at).isoformat() for at in (assets.created_at, shop_at))
                    original_period = self.operating_roi(day, day)
                    full_period = self.operating_roi(day, end)
                    self.assertEqual(original_period['realized_shop_income_fen'], 0)
                    self.assertEqual(self.operating_roi(maturity_day.isoformat(), maturity_day.isoformat())[
                        'realized_shop_income_fen'], 0)
                    self.assertEqual(self.operating_roi(end, end)['realized_shop_income_fen'], 100)
                    self.assertEqual((full_period['paid_consumption_fen'], full_period['refunded_consumption_fen'],
                                      full_period['net_consumption_fen'], full_period['refunded_points_hundredths'],
                                      full_period['refunded_points_value_fen'], full_period['provider_cost_fen'],
                                      full_period['realized_shop_income_fen']), (800, 0, 800, 200, 2, 700, 100))
                    pay_month = timezone.localdate(assets.redemption.payment.created_at).replace(day=1)
                    salary_events = monthly_payment_refund_events(pay_month)
                    self.assertEqual([(event['kind'], event['amount_fen']) for event in salary_events
                                      if event['order_id'] == order.pk], [('PAYMENT', 800)])
                    self.assertEqual(after, self.books(order))
                    print(f'T236 settled store={slug} order={order.order_no} request={body["client_request_id"]} '
                          f'payment={assets.redemption.payment_id} approval={posted["approval_id"]} '
                          f'refund={assets.refund_id} points_credit={assets.points_ledger_id} '
                          f'income={income.pk} shop={shop.pk} refund_at={assets.created_at} settled_at={order.settled_at}',
                          flush=True)
                    for credit in (income, shop):
                        moved = credit.created_at + timedelta(days=1)
                        moved_day = timezone.localdate(moved).isoformat()
                        with self.subTest(store=slug, moved_credit=credit.tx_type):
                            Transaction.objects.filter(pk=credit.pk).update(created_at=moved)
                            try:
                                self.assertEqual(self.read(body).status_code, 409)
                                self.assertEqual(self.client.post(self.route, body, format='json').status_code, 409)
                                self.assertEqual(verified_order_settlement_display(order), 'REVIEW')
                                for payout_day in (end, moved_day):
                                    disputed_day = self.operating_roi(payout_day, payout_day)
                                    self.assertIsNone(disputed_day['realized_shop_income_fen'])
                                    self.assertIn(order.pk, disputed_day['unknown_cost_order_ids'])
                            finally:
                                Transaction.objects.filter(pk=credit.pk).update(created_at=credit.created_at)
                    original_effects = assets.refund.benefit_effects
                    missing_proof = {key: value for key, value in original_effects.items() if key != POINTS_PROOF}
                    with self.subTest(store=slug, missing_proof=True):
                        order.refund_records.filter(pk=assets.refund_id).update(benefit_effects=missing_proof)
                        try:
                            self.assertEqual(self.read(body).status_code, 409)
                            self.assertEqual(self.client.post(self.route, body, format='json').status_code, 409)
                            self.assertEqual(verified_order_settlement_display(order), 'REVIEW')
                            payout_day = self.operating_roi(end, end)
                            self.assertIsNone(payout_day['realized_shop_income_fen'])
                            self.assertIn(order.pk, payout_day['unknown_cost_order_ids'])
                        finally:
                            order.refund_records.filter(pk=assets.refund_id).update(benefit_effects=original_effects)
                    self.assertEqual(after, self.books(order))
                    self.assertEqual(self.operating_roi(end, end)['realized_shop_income_fen'], 100)
                    Transaction.objects.filter(pk=shop.pk).update(amount=999)
                    damaged = self.books(order)
                    self.assertEqual(self.read(body).status_code, 409)
                    self.assertEqual(self.client.post(self.route, body, format='json').status_code, 409)
                    self.assertEqual(verified_order_settlement_display(order), 'REVIEW')
                    disputed = self.operating_roi(day, end)
                    for field in ('net_consumption_fen', 'refunded_points_value_fen', 'provider_cost_fen',
                                  'realized_shop_income_fen'):
                        self.assertIsNone(disputed[field])
                    payout_day = self.operating_roi(end, end)
                    self.assertIsNone(payout_day['realized_shop_income_fen'])
                    self.assertEqual(payout_day['net_consumption_fen'], 0)
                    self.assertEqual(payout_day['known_provider_cost_fen'], 0)
                    self.assertIn(order.pk, payout_day['unknown_cost_order_ids'])
                    self.assertEqual(damaged, self.books(order))

    @override_settings(ORDER_PLATFORM_SERVICE_FEE_ENABLED=True)
    @align_store_pks_method
    def test_t236_first_full_waiver_and_original_number_in_both_stores(self):
        identities = []
        foreign = None
        for slug, host, alias, rate in (('shenglang', 'sl.esports.club', waiver.STORE_ALIAS, 30),
                                        ('xinan', 'xa.esports.club', 'store_b', 20)):
            store = waiver.waiver_store(slug, alias)
            with store_context(store):
                order, unit = self.paid_order(host, commission=rate)
                completed_at = order.completed_at
                request = self.request_body(order, unit)
                payment = order.points_redemption
                self.assertEqual((payment.deal_units, payment.paid_units, payment.discount_units,
                                  payment.ledger.amount, payment.payment.amount), (1000, 800, 200, -20000, -80 * unit))
                before = self.books(order)
                if foreign:
                    self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + foreign)
                    self.assertEqual(self.read(request).status_code, 401)
                    self.login(self.admin)
                for invalid in ({key: val for key, val in request.items() if key != 'full_waiver_equivalent_amount'},
                                {**request, 'full_waiver_equivalent_amount': 80 * unit},
                                {**request, 'refund_amount': 100 * unit}):
                    self.assertEqual(self.client.post(self.route, invalid, format='json').status_code, 400)
                self.assertEqual(self.books(order), before)
                if settings.ISOLATED_CONTROL_PLANE:
                    command = (self.route, request)
                    first, replay = waiver.MainOrderWaiverMySQLRaceTest.post_in_order(self, store, host, order, command, command)
                    posted = self.ok(first)
                    self.assertEqual(self.ok(replay), posted)
                else:
                    posted = self.ok(self.client.post(self.route, request, format='json'))
                self.assertEqual(posted['status'], 'POSTED')
                self.assertNotIn('points_basis', posted)
                self.assertNotIn('points_refund_id', posted)
                refund = order.refund_records.get()
                assets = refund.points_refund
                source = order.funding_allocations.get()
                self.assertEqual((refund.pk, assets.redemption_id, assets.equivalent_units, assets.coin_units,
                                  assets.points_hundredths, assets.prepaid_units, assets.is_final),
                                 (posted['refund_id'], payment.pk, 1000, 800, 20000, 800, True))
                self.assertEqual((assets.coin_transaction_id, assets.coin_transaction.amount, assets.points_ledger.amount,
                                  source.kind, source.refunded_amount, source.lot.remaining),
                                 (refund.customer_transaction_id, 80 * unit, 20000, 'PREPAID', 80 * unit, 500 * unit))
                credit = assets.coin_transaction
                self.assertEqual((credit.created_at, credit.fund_entry.occurred_at, assets.points_ledger.created_at),
                                 (assets.created_at, assets.created_at, assets.created_at))
                self.assertEqual((Wallet.objects.get(account=self.buyer).balance,
                                  MemberProfile.objects.get(account=self.buyer).points_balance), (500 * unit, 20000))
                expected = (70, 6, 4) if rate == 30 else (80, 0, 0)
                self.assertEqual(tuple(posted[key] for key in ('pending_deduction', 'wallet_deduction', 'deposit_deduction')),
                                 tuple(amount * unit for amount in expected))
                self.assertEqual(Wallet.objects.get(pk=self.provider_wallet.pk).balance, (6 - expected[1]) * unit)
                self.profile.refresh_from_db()
                self.assertEqual(self.profile.deposit_paid_hundredths, (10 - expected[2]) * 100)
                after = self.books(order)
                self.assertEqual(self.ok(self.client.post(self.route, request, format='json')), posted)
                for field in ('refund_amount', 'full_waiver_equivalent_amount'):
                    self.assertEqual(self.client.post(self.route, {**request, field: request[field] - unit},
                                                      format='json').status_code, 409)
                read = self.ok(self.read(request))
                self.assertEqual((read['refund_id'], read['refund_amount'], read['full_waiver_equivalent_amount'],
                                  read['returned_points_hundredths']), (refund.pk, 80 * unit, 100 * unit, 20000))
                self.assertEqual(self.books(order), after)
                self.assertEqual(AdminAuditLog.objects.get(pk=read['approval_id']).request_body['full_waiver_equivalent_amount'],
                                 request['full_waiver_equivalent_amount'])
                foreign = issue_account_tokens(self.accounts[self.admin.pk])[0]
                identities.append((order.pk, payment.pk, payment.payment_id, refund.pk, read['client_request_id']))
                fee = PlatformServiceFeeAccrual.objects.get(order=order, payment=payment.payment)
                self.assertEqual((fee.status, fee.original_coin_hundredths, fee.net_original_coin_hundredths,
                                  fee_for_settled_points(fee)), ('NOT_DUE', 10000, 0, (0, None)))
                order.refresh_from_db()
                self.assertEqual((order.completed_at, order.payment_status), (completed_at, 'REFUNDED'))
                self.assertTrue(order.provider_reports.get().completion_image)
                self.login(self.boss)
                rows = self.ok(self.client.get('/api/orders/orders/'))
                self.assertTrue(next(row for row in rows if row['id'] == order.pk)['fully_waived'])
                self.login(self.provider)
                self.assertEqual(self.ok(self.client.get('/api/users/provider-stats/'))['total_completed'], 0)
        self.assertEqual(identities[0], identities[1])

    def test_changed_original_and_failure_after_both_returns_leave_no_postings(self):
        with store_context(waiver.waiver_store('shenglang', waiver.STORE_ALIAS)):
            order, unit = self.paid_order('sl.esports.club')
            body = self.request_body(order, unit)
            original = order.points_redemption.ledger
            with transaction.atomic():
                PointLedger.objects.filter(pk=original.pk).update(amount=-19999)
                before = self.books(order)
                self.assertEqual(self.client.post(self.route, body, format='json').status_code, 400)
                self.assertEqual(self.books(order), before)
                transaction.set_rollback(True)
            before = self.books(order)
            with patch('orders.main_order_waiver.verify_posted_waiver', side_effect=ValueError('实退凭证待核对')):
                self.assertEqual(self.client.post(self.route, body, format='json').status_code, 400)
            self.assertEqual(self.books(order), before)
            self.assertEqual(self.read(body).status_code, 404)
            self.assertEqual(self.ok(self.client.post(self.route, body, format='json'))['status'], 'POSTED')
            refund = order.refund_records.get()
            # The receipt endpoint opens its own MySQL read-only transaction.
            PointLedger.objects.filter(pk=refund.points_refund.points_ledger_id).update(amount=19999)
            booked = self.books(order)
            self.assertEqual(self.read(body).status_code, 409)
            self.assertEqual(self.client.post(self.route, body, format='json').status_code, 409)
            self.assertEqual(self.books(order), booked)

    def test_pending_approval_keeps_both_assets_until_original_number_is_funded(self):
        with store_context(waiver.waiver_store('shenglang', waiver.STORE_ALIAS)):
            order, unit = self.paid_order('sl.esports.club', commission=40, available=9)
            body = self.request_body(order, unit)
            before = self.books(order)
            pending = self.ok(self.client.post(self.route, body, format='json'))
            self.assertEqual((pending['status'], pending['shortfall']), ('PENDING_FUNDS', unit))
            self.assertEqual(self.books(order)[:7], before[:7])
            original = self.ok(self.read(body))
            self.assertEqual(original['full_waiver_equivalent_amount'], 100 * unit)
            self.assertNotIn('returned_points_hundredths', original)
            self.assertNotIn('returned_points_hundredths', pending)
            self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), pending)
            another = {**body, 'client_request_id': 't236-other-waiver'}
            self.assertEqual(self.client.post(self.route, another, format='json').status_code, 409)
            with flow.settlement_time(aftersale_deadline(order) + timedelta(days=1)):
                self.assertFalse(process_order(order.pk))
            self.assertEqual(self.books(order)[:7], before[:7])
            self.fund_provider(10, 't236-supplement')
            posted = self.ok(self.client.post(self.route, body, format='json'))
            self.assertEqual((posted['status'], posted['approval_id'], posted['returned_points_hundredths']),
                             ('POSTED', pending['approval_id'], 20000))
            self.assertEqual(self.ok(self.client.post(self.route, body, format='json')), posted)

    @override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                       SERVICE_POINTS_NEGOTIATION_TESTING=True, SERVICE_POINTS_NEGOTIATION_AGREEMENT_TESTING=True,
                       SERVICE_POINTS_NEGOTIATION_EXECUTION_TESTING=True, SERVICE_POINTS_NEGOTIATION_POSTING_TESTING=True,
                       SERVICE_POINTS_NEGOTIATION_TERMINATION_TESTING=True)
    def test_partial_ordinary_refund_keeps_original_assets_and_limits(self):
        with store_context(waiver.waiver_store('shenglang', waiver.STORE_ALIAS)):
            order, unit = self.paid_order('sl.esports.club', current_book=False)
            with transaction.atomic():
                _, fractional, _ = _plan(order, None, 10)
                self.assertEqual((fractional.coin_units, fractional.point_hundredths, fractional.is_final),
                                 (0, 200, False))
            role = self.admin.admin_membership.roles.get()
            role.permissions += ['support:edit']
            role.save(update_fields=['permissions'])
            order_url = f'/api/orders/orders/{order.pk}/'
            self.login(self.boss)
            case = self.ok(self.client.post(order_url + 'aftersale/', {
                'reason': '按原付款处理普通售后', 'affected_provider_account_ids': [self.escort.pk],
                'client_request_id': 't236-prior-case',
            }, format='json'))
            self.login(self.admin)
            case_url = f'/api/admin/aftersales/{case["id"]}/'
            proposal = self.ok(self.client.post(case_url + 'negotiation-proposal/', {
                'request_id': 't236-prior-proposal', 'expected_version': 0, 'refund_units': 500,
                'provider_terms': [{'account_id': self.escort.pk, 'retained_units': 300}],
                'explanation': '按原付款退还店币和积分',
            }, format='json'))
            for actor in (self.boss, self.provider):
                self.login(actor)
                self.ok(self.client.post(order_url + 'negotiation-proposal/', {
                    'proposal_id': proposal['id'], 'accepted': True,
                }, format='json'))
            self.login(self.admin)
            self.ok(self.client.post(case_url + 'negotiation-execution/', {
                'proposal_id': proposal['id'], 'client_request_id': 't236-prior-refund',
            }, format='json'))
            row = order.refund_records.get().points_refund
            self.assertEqual((row.equivalent_units, row.coin_units, row.points_hundredths), (500, 400, 10000))
            with transaction.atomic():
                _, remaining, _ = _plan(order, None, 500)
                self.assertEqual((remaining.coin_units, remaining.point_hundredths, remaining.is_final), (400, 10000, True))
                with self.assertRaises(ValidationError):
                    _plan(order, None, 510)
            before = self.books(order)
            self.assertEqual(self.client.post(self.route, self.request_body(order, unit), format='json').status_code, 400)
            self.assertEqual(self.books(order), before)
