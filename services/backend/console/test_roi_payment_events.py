"""Operating revenue follows real customer payment and refund event dates."""
from datetime import datetime, time, timedelta
from unittest import skipUnless

from django.db import connection
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITransactionTestCase

from console.test_operating_workflow import seed_payroll_fixture
from orders.models import Order
from orders.tests import test_negotiation_termination as negotiation_flow
from orders.tests import test_release_flow as release_flow
from orders.tests.test_provider_aftersale_status import image
from wallet.models import Transaction


DEPOSIT_RECOVERY_SETTINGS = dict(
    REFUND_DEPOSIT_DEFICIT_ENABLED=True,
    REFUND_DEPOSIT_RECOVERY_ENFORCE_ENABLED=True,
    REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=False,
    BOSS_FUNDING_SELECTION_ENABLED=False,
)
DEPOSIT_PRIORITY_CLOCK_SETTINGS = dict(
    DEPOSIT_RECOVERY_SETTINGS,
    SETTLEMENT_DB_CLOCK_TRUSTED_FOR_TESTS_ONLY=False,
)


@override_settings(NEGOTIATION_PROPOSAL_ENABLED=True, NEGOTIATION_REFUND_EXECUTION_ENABLED=True,
                   BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                   ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                   PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                   REQUIRE_RECHARGE_PROOF=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   PAYROLL_REFUND_ACCOUNTING_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False, CELERY_TASK_ALWAYS_EAGER=False,
                   CHANNEL_LAYERS={'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}})
@skipUnless(connection.vendor == 'mysql',
            'ROI 暂估完整度依赖工资预览 can_confirm，须退款工资核算＋工资事件屏障；屏障旗标使资金写入取 MySQL 行锁，SQLite 无法承载（18-盘点工资屏障待联调）')
class RoiPaymentEventsTest(APITransactionTestCase):
    def setUp(self):
        negotiation_flow.NegotiationTerminationActualOrderTest.setUp(self)
        from console.payroll_models import PayrollEventBarrier
        from engagement.models import RechargePackage, PointFundingLot
        from wallet.models import Wallet
        PayrollEventBarrier.objects.get_or_create(pk=1)
        Wallet.objects.filter(user=self.boss).update(balance=0)
        # 复用夹具留有 PREPAID 批次；清零余额须同步清批次，再充值重建资金来源一致。
        PointFundingLot.objects.filter(account=self.accounts[self.boss.pk]).delete()
        RechargePackage.objects.create(amount=50000, gift_amount=0, active=True)
        role = self.staff.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'wallet:recharge']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        self.ok(self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.accounts[self.boss.pk].pk, 'amount': 50000, 'gift_amount': 0,
            'trade_no': 'roi-events-principal', 'client_request_id': 'roi-events-principal',
            'proof_image': image()}, format='multipart'))

    login = negotiation_flow.NegotiationTerminationActualOrderTest.login
    ok = negotiation_flow.NegotiationTerminationActualOrderTest.ok

    def refund_with_cash_deposit_deduction(self, *, refund_units=9000):
        seed_payroll_fixture()
        profile = self.register_fixture_cash_deposit()
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            'provider_id': self.accounts[self.provider.pk].pk, 'client_request_id': 'roi-deposit-order'}, format='json'))['id']
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/', {'entry_image': image()}, format='multipart'))
        execution_path, execution_request = self.accept_fixture_refund(order_id, refund_units)
        execution = self.ok(self.client.post(execution_path, execution_request, format='json'))
        profile.refresh_from_db()
        self.assertEqual(profile.deposit_paid, 40000 - (refund_units - 8000))
        return profile, order_id, execution_path, execution_request, execution

    def register_fixture_cash_deposit(self):
        profile = self.provider.escort_profile
        profile.deposit_mode = 'CASH'
        profile.deposit_paid = 0
        profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        role = self.staff.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'order:refund', 'roi:view', 'escort:deposit_topup']
        role.save(update_fields=['permissions'])
        self.login(self.staff)
        self.ok(self.client.post(f'/api/admin/escorts/{profile.pk}/deposit-topups/', {
            'amount': 40000, 'reason': '隔离测试线下押金', 'reference': 'ROI-DEP',
            'client_request_id': 'roi-deposit-topup'}, format='multipart'))
        profile.refresh_from_db()
        return profile

    def accept_fixture_refund(self, order_id, refund_units, *, units=10, finish=False, request_prefix='roi-deposit'):
        self.login(self.staff)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {'order_id': order_id,
            'affected_provider_account_ids': [self.accounts[self.provider.pk].pk], 'reason': '押金承担退款',
            'client_request_id': f'{request_prefix}-case'}, format='json'))
        if finish:
            self.login(self.provider)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/complete/',
                                     {'completion_image': image()}, format='multipart'))
            self.login(self.staff)
        proposal = self.ok(self.client.post(f"/api/admin/aftersales/{case['id']}/negotiation-proposal/", {
            'request_id': f'{request_prefix}-plan', 'expected_version': 0, 'refund_units': refund_units,
            'provider_terms': [{'account_id': self.accounts[self.provider.pk].pk, 'retained_units': 0}],
            **({'coin_units_per_coin': units} if units != 10 else {}),
            'explanation': '收益和押金承担退款'}, format='json'))
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.staff)
        execution_path = f"/api/admin/aftersales/{case['id']}/negotiation-execution/"
        execution_request = {'proposal_id': proposal['id'], 'client_request_id': f'{request_prefix}-refund'}
        return execution_path, execution_request

    @staticmethod
    def convert_fixture_wallets(buyer, recipient, store):
        from django.db.models import F
        from engagement.models import PointFundingLot
        from wallet.models import Wallet

        Wallet.objects.filter(pk__in=(buyer.pk, recipient.pk, store.pk)).update(coin_units_per_coin=100,
            balance=F('balance') * 10, frozen_amount=F('frozen_amount') * 10,
            total_recharge=F('total_recharge') * 10, total_gift=F('total_gift') * 10)
        PointFundingLot.objects.filter(account_id=buyer.account_id).update(coin_units_per_coin=100,
            remaining=F('remaining') * 10, gift_remaining=F('gift_remaining') * 10)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_refund_burden_includes_verified_cash_deposit_deduction(self):
        _, order_id, *_ = self.refund_with_cash_deposit_deduction()
        today = timezone.localdate()
        previous_day = today.replace(day=1) - timedelta(days=1)
        earlier = timezone.make_aware(datetime.combine(previous_day, time(hour=10)))
        Transaction.objects.filter(order_id=order_id, tx_type='PAY', amount__lt=0).update(created_at=earlier)
        Order.objects.filter(pk=order_id).update(created_at=earlier)
        prior = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': previous_day.isoformat(), 'end_date': previous_day.isoformat()}))['operating']
        later = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': today.isoformat(), 'end_date': today.isoformat()}))['operating']
        self.assertEqual((prior['net_consumption_fen'], prior['provider_cost_fen']), (10000, 8000))
        self.assertEqual((later['net_consumption_fen'], later['provider_cost_fen']), (-9000, -9000))

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True)
    def test_new_cash_receipts_settle_a_verified_old_refund_deposit_gap_in_hundredths(self):
        from django.db.models import F
        from stores.db import transaction
        from wallet.cash_deposits import verify_cash_deposit_balance
        from wallet.models import CashDepositTopup, RefundDepositCashRepayment, RefundDepositDeficit, Wallet, get_platform_wallet
        from wallet.services import get_wallet

        profile, order_id, execution_path, execution_request, original = self.refund_with_cash_deposit_deduction()
        deficit = RefundDepositDeficit.objects.get(refund__order_id=order_id)
        store_wallet = get_platform_wallet()
        wallet = get_wallet(account=profile.account, user_id=profile.user_id)
        old = deficit.source_store_transaction
        self.assertEqual((deficit.source_kind, deficit.amount, deficit.remaining, old.amount, old.coin_units_per_coin),
                         ('DIRECT', 1000, 1000, -1000, 10))
        Wallet.objects.filter(pk__in=(wallet.pk, store_wallet.pk)).update(coin_units_per_coin=100,
            balance=F('balance') * 10, frozen_amount=F('frozen_amount') * 10)
        wallet.refresh_from_db(); store_wallet.refresh_from_db()
        available, frozen, store_before = wallet.balance, wallet.frozen_amount, store_wallet.balance
        path = f'/api/admin/escorts/{profile.pk}/deposit-topups/'
        first = {'amount': 400, 'reason': '旧退款缺口首次现金补差', 'reference': 'roi-gap-first',
                 'client_request_id': 'roi-gap-first'}
        with transaction.atomic():
            Transaction.objects.filter(pk=old.pk).update(coin_units_per_coin=100)
            self.assertEqual(self.client.post(path, first, format='multipart').status_code, 409)
            self.assertFalse(CashDepositTopup.objects.filter(client_request_id=first['client_request_id']).exists())
            transaction.set_rollback(True)
        with transaction.atomic():
            Transaction.objects.filter(pk=old.pk).update(operator_account_id=profile.account_id)
            self.assertEqual(self.client.post(path, first, format='multipart').status_code, 409)
            self.assertFalse(CashDepositTopup.objects.filter(client_request_id=first['client_request_id']).exists())
            transaction.set_rollback(True)
        credited = self.ok(self.client.post(path, first, format='multipart'))
        self.assertEqual(self.ok(self.client.post(path, first, format='multipart')), credited)
        deficit.refresh_from_db()
        self.assertEqual((deficit.remaining, deficit.closed_at), (600, None))
        with transaction.atomic():
            RefundDepositCashRepayment.objects.filter(deficit=deficit).update(amount=399)
            self.assertEqual(self.client.post(path, first, format='multipart').status_code, 409)
            transaction.set_rollback(True)
        second = {'amount': 600, 'reason': '付清旧退款缺口', 'reference': 'roi-gap-final',
                  'client_request_id': 'roi-gap-final'}
        self.ok(self.client.post(path, second, format='multipart'))
        deficit.refresh_from_db(); profile.refresh_from_db(); wallet.refresh_from_db(); store_wallet.refresh_from_db()
        self.assertEqual((deficit.remaining, profile.deposit_paid, wallet.balance, wallet.frozen_amount, store_wallet.balance),
                         (0, 40000, available, frozen, store_before + 10000))
        self.assertIsNotNone(deficit.closed_at)
        self.assertEqual(list(deficit.cash_repayments.order_by('pk').values_list('amount', 'topup__amount',
            'topup__platform_transaction__amount', 'topup__platform_transaction__coin_units_per_coin')),
            [(400, 400, 4000, 100), (600, 600, 6000, 100)])
        self.assertEqual(self.ok(self.client.post(execution_path, execution_request, format='json')), original)
        self.assertIsNotNone(verify_cash_deposit_balance(profile, wallet, store_wallet))
        self.assertEqual(Transaction.objects.get(pk=old.pk).coin_units_per_coin, 10)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_precise_gift_income_repays_a_verified_old_deposit_gap_down_to_its_tail(self):
        from common.mysql_test_support import mysql_settlement_time
        from club_accounts.services import get_or_create_account_for_legacy_user
        from orders.tests.factories import make_provider, make_service, make_service_category
        from stores.db import transaction
        from wallet.cash_deposits import verify_cash_deposit_balance
        from wallet.income import release_due_income
        from wallet.models import IncomeHold, RefundDepositDeficit, RefundDepositIncomeApplication, SystemConfig, Wallet, get_platform_wallet
        from wallet.refund_recovery_order import eligibility_error
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        profile, order_id, execution_path, execution_request, original = self.refund_with_cash_deposit_deduction(refund_units=10000)
        gap = RefundDepositDeficit.objects.get(refund__order_id=order_id)
        old = gap.source_store_transaction
        store = get_platform_wallet()
        recipient = get_wallet(account=profile.account, user_id=profile.user_id)
        buyer_account = self.accounts[self.boss.pk]
        buyer = get_wallet(account=buyer_account, user=self.boss)
        self.assertEqual((gap.source_kind, gap.amount, gap.remaining, old.amount, old.coin_units_per_coin),
                         ('DIRECT', 2000, 2000, -2000, 10))
        self.convert_fixture_wallets(buyer, recipient, store)
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        category = make_service_category(is_gift=True)
        first = make_service(price=2007, service_category=category, commission_rate=7)
        second = make_service(price=200, service_category=category)
        other = make_provider(deposit_mode='CASH')
        other_account = get_or_create_account_for_legacy_user(other)
        other.escort_profile.account = other_account
        other.escort_profile.save(update_fields=['account'])
        other_wallet = get_wallet(user=other, account=other_account)
        Wallet.objects.filter(pk=other_wallet.pk).update(coin_units_per_coin=100)
        self.login(self.boss)

        def send(gift, request_id, target=recipient):
            path = '/api/orders/gifts/send/'
            body = {'gift_service_id': gift.pk, 'provider_id': target.account_id, 'expected_amount': gift.price * 10,
                    'quantity': 1, 'coin_units_per_coin': 100, 'client_request_id': request_id}
            result = self.ok(self.client.post(path, body, format='json'))
            self.assertEqual(self.client.post(path, body, format='json').data['fundResult']['data'], result)
            return Transaction.objects.get(wallet=target, order_id=result['id'], tx_type='GIFT')

        def check_repayment(source, expected):
            application = RefundDepositIncomeApplication.objects.get(source_transaction=source)
            repayment = application.repayments.get(deficit=gap)
            self.assertEqual((source.coin_units_per_coin, application.available_amount, application.applied_amount),
                             (100, source.amount, expected))
            self.assertEqual((repayment.amount, repayment.provider_transaction.amount, repayment.store_transaction.amount,
                              repayment.provider_transaction.coin_units_per_coin, repayment.store_transaction.coin_units_per_coin),
                             (expected, -expected, expected, 100, 100))
            return repayment

        first_repayment = check_repayment(send(first, 'roi-gap-precise-gift-first'), 18666)
        gap.refresh_from_db(); profile.refresh_from_db(); recipient.refresh_from_db()
        self.assertEqual((gap.amount, gap.remaining, gap.remaining_coin_units_per_coin, gap.closed_at,
                          profile.deposit_paid_hundredths, recipient.balance), (2000, 1334, 100, None, 398666, 0))
        self.assertEqual(eligibility_error(profile), '')
        profile.deposit_paid_tail_hundredths -= 1
        self.assertIn('非退款造成', eligibility_error(profile))
        profile.refresh_from_db()
        with transaction.atomic():
            Transaction.objects.filter(pk=first_repayment.store_transaction_id).update(coin_units_per_coin=10)
            count = Transaction.objects.count()
            rejected = self.client.post('/api/orders/gifts/send/', {
                'gift_service_id': second.pk, 'provider_id': profile.account_id, 'expected_amount': 2000,
                'quantity': 1, 'coin_units_per_coin': 100, 'client_request_id': 'roi-gap-mismatched-pair',
            }, format='json')
            self.assertEqual(rejected.status_code, 409)
            self.assertEqual(Transaction.objects.count(), count)
            transaction.set_rollback(True)
        with transaction.atomic():
            RefundDepositDeficit.objects.filter(pk=gap.pk).update(profile=other.escort_profile)
            count = Transaction.objects.count()
            rejected = self.client.post('/api/orders/gifts/send/', {
                'gift_service_id': second.pk, 'provider_id': profile.account_id, 'expected_amount': 2000,
                'quantity': 1, 'coin_units_per_coin': 100, 'client_request_id': 'roi-gap-mismatched-profile',
            }, format='json')
            self.assertEqual(rejected.data['code'], 409)
            self.assertEqual(Transaction.objects.count(), count)
            transaction.set_rollback(True)
        self.login(self.staff)
        topup_path = f'/api/admin/escorts/{profile.pk}/deposit-topups/'
        with transaction.atomic():
            cash = {'amount': 133, 'reference': 'roi-precise-gap-tail', 'client_request_id': 'roi-precise-gap-tail',
                    'reason': '按真实线下实收分补差'}
            exact_cash = self.ok(self.client.post(topup_path, cash, format='multipart'))
            self.assertEqual(self.ok(self.client.post(topup_path, cash, format='multipart')), exact_cash)
            gap.refresh_from_db(); profile.refresh_from_db()
            allocation = gap.cash_repayments.get()
            self.assertEqual((gap.remaining, gap.closed_at, allocation.amount, allocation.coin_units_per_coin,
                              profile.deposit_paid_hundredths), (4, None, 1330, 100, 399996))
            self.assertEqual(eligibility_error(profile), '')
            extra = self.client.post(topup_path, {**cash, 'amount': 1, 'reference': 'roi-precise-gap-excess',
                                                 'client_request_id': 'roi-precise-gap-excess'}, format='multipart')
            self.assertEqual(extra.status_code, 400)
            transaction.set_rollback(True)
        gap.refresh_from_db(); profile.refresh_from_db()
        self.login(self.boss)
        with transaction.atomic():
            SystemConfig.objects.filter(key=CONFIG_KEY).update(
                value='{"aftersale_hours": 0, "income_freeze_hours": 1, "version": 2}')
            earlier = IncomeHold.objects.get(income_transaction=send(second, 'roi-gap-delayed-earlier'))
            later = IncomeHold.objects.get(income_transaction=send(second, 'roi-gap-delayed-later'))
            unrelated = IncomeHold.objects.get(income_transaction=send(second, 'roi-gap-delayed-unrelated', other_wallet))
            with mysql_settlement_time(unrelated.release_at + timedelta(seconds=2)):
                Transaction.objects.filter(pk=first_repayment.store_transaction_id).update(coin_units_per_coin=10)
                self.assertEqual(release_due_income(limit=1), 1)
                earlier.refresh_from_db(); unrelated.refresh_from_db()
                self.assertIsNone(earlier.released_at)
                self.assertEqual(unrelated.release_transaction.amount, 2000)
                Transaction.objects.filter(pk=first_repayment.store_transaction_id).update(coin_units_per_coin=100)
                self.assertEqual(release_due_income(limit=1), 1)
                earlier.refresh_from_db(); later.refresh_from_db()
                check_repayment(earlier.release_transaction, 1334)
                self.assertIsNone(later.released_at)
                self.assertEqual(release_due_income(limit=1), 1)
                self.assertEqual(release_due_income(limit=1), 0)
                later.refresh_from_db()
                self.assertEqual(RefundDepositIncomeApplication.objects.get(
                    source_transaction=later.release_transaction).applied_amount, 0)
            transaction.set_rollback(True)
        gap.refresh_from_db(); profile.refresh_from_db()
        check_repayment(send(second, 'roi-gap-precise-gift-final'), 1334)
        gap.refresh_from_db(); profile.refresh_from_db(); recipient.refresh_from_db(); store.refresh_from_db()
        self.assertEqual((gap.remaining, profile.deposit_paid_hundredths, recipient.balance, recipient.frozen_amount),
                         (0, 400000, 666, 0))
        self.assertIsNotNone(gap.closed_at)
        self.assertIsNotNone(verify_cash_deposit_balance(profile, recipient, store))
        old.refresh_from_db()
        self.assertEqual((old.amount, old.coin_units_per_coin), (-2000, 10))
        self.login(self.staff)
        self.assertEqual(self.ok(self.client.post(execution_path, execution_request, format='json')), original)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True)
    def test_precise_service_income_repays_an_old_cash_gap_under_its_recovery_permit(self):
        from engagement.tasks import confirm_due_consumption
        from stores.db import transaction
        from wallet.cash_deposits import verify_cash_deposit_balance
        from wallet.models import (ProviderReport, RefundDepositDeficit, RefundDepositIncomeApplication,
                                   RefundDepositRecoveryPermit, SystemConfig, get_platform_wallet)
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        profile, prior_id, *_ = self.refund_with_cash_deposit_deduction(refund_units=8200)
        gap = RefundDepositDeficit.objects.get(refund__order_id=prior_id)
        store = get_platform_wallet()
        recipient = get_wallet(account=profile.account, user_id=profile.user_id)
        buyer = get_wallet(account=self.accounts[self.boss.pk], user=self.boss)
        self.convert_fixture_wallets(buyer, recipient, store)
        self.service.price, self.service.commission_rate = 150, 7
        self.service.save(update_fields=['price', 'commission_rate'])
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={
            'value': '{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 1}',
        })
        with override_settings(BOSS_FUNDING_SELECTION_ENABLED=False):
            for sequence, repaid, remaining, paid, available, close_reason in (
                    (1, 1395, 605, 399395, 0, 'INCOME_SETTLED'), (2, 605, 0, 400000, 790, 'GAP_PAID')):
                self.login(self.boss)
                payload = {'service_id': self.service.pk, 'provider_id': profile.account_id, 'expected_amount': 1500,
                           'coin_units_per_coin': 100, 'client_request_id': f'roi-gap-precise-service-{sequence}'}
                created = self.ok(self.client.post('/api/orders/create/', payload, format='json'))
                order = Order.objects.get(pk=created['id'])
                permit = RefundDepositRecoveryPermit.objects.get(order=order, profile=profile)
                self.assertIsNone(permit.closed_at)
                self.login(self.provider)
                for action, field in (('start', 'entry_image'), ('complete', 'completion_image')):
                    self.ok(self.client.post(f'/api/orders/orders/{order.pk}/{action}/', {field: image()}, format='multipart'))
                report = ProviderReport.objects.get(order=order, provider=self.provider)
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                         {'kind': 'RESULT', 'image': image()}, format='multipart'))
                self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
                self.login(self.staff)
                with override_settings(REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=sequence != 1,
                                       REFUND_DEPOSIT_RECOVERY_ENFORCE_ENABLED=True):
                    self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
                    confirm_due_consumption()
                    self.assertEqual(confirm_due_consumption(), 0)
                order.refresh_from_db(); permit.refresh_from_db(); gap.refresh_from_db()
                profile.refresh_from_db(); recipient.refresh_from_db(); store.refresh_from_db()
                self.assertIsNotNone(order.settled_at)
                self.assertEqual(list(order.transactions.order_by('pk').values_list('tx_type', 'amount', 'coin_units_per_coin')),
                                 [('PAY', -1500, 100), ('INCOME', 1395, 100), ('DEPOSIT', -repaid, 100),
                                  ('DEPOSIT_INCOME', repaid, 100), ('SHOP_INCOME', 105, 100)])
                app = RefundDepositIncomeApplication.objects.get(source_transaction=order.transactions.get(tx_type='INCOME'))
                self.assertEqual((app.applied_amount, app.repayments.get().deficit_id, permit.close_reason,
                                  permit.income_application_id, gap.remaining, profile.deposit_paid_hundredths,
                                  recipient.balance), (repaid, gap.pk, close_reason, app.pk, remaining, paid, available))
                self.assertIsNotNone(verify_cash_deposit_balance(profile, recipient, store))
                detail = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
                self.assertEqual((detail['settlement_status'], detail['precise_income']['provider_income']), ('SETTLED', 1395))
                with transaction.atomic():
                    Transaction.objects.filter(pk=gap.source_store_transaction_id).update(coin_units_per_coin=100)
                    damaged = self.ok(self.client.get(f'/api/admin/orders/{order.pk}/'))
                    self.assertEqual((damaged['settlement_status'], damaged['precise_income']['provider_income']),
                                     ('REVIEW', None))
                    reviewed = self.ok(self.client.get(f'/api/admin/reports/{report.pk}/'))
                    self.assertEqual((reviewed['settlement_status'], reviewed['precise_income']['posted_income']),
                                     ('REVIEW', None))
                    transaction.set_rollback(True)
                self.login(self.boss)
                self.assertEqual(self.client.post('/api/orders/create/', payload, format='json').data['fundResult']['data'], created)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_precise_full_refund_records_original_cash_debit_when_income_is_short(self):
        self.exercise_native_cash_debit(available=0)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_precise_full_refund_uses_pending_and_available_before_cash_deposit(self):
        self.exercise_native_cash_debit(available=30, finish=True)

    @override_settings(**DEPOSIT_RECOVERY_SETTINGS)
    def test_order_already_assigned_replenishes_a_later_native_cash_gap_without_a_new_permit(self):
        self.exercise_native_cash_debit(available=0, preexisting_service=True)

    @override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, REFUND_DEPOSIT_RECOVERY_GRAB_ENABLED=True,
                       BOSS_FUNDING_SELECTION_ENABLED=False)
    def test_preexisting_service_clears_a_later_orders_permit_when_it_repays_all(self):
        self.exercise_native_cash_debit(available=0, preexisting_service=True, admit_recovery=True)

    @override_settings(**DEPOSIT_RECOVERY_SETTINGS)
    def test_cash_gap_recovers_from_the_first_mature_service_instead_of_first_order_number(self):
        self.exercise_native_cash_debit(available=0, competing_services=True)

    @override_settings(**DEPOSIT_RECOVERY_SETTINGS)
    def test_cash_gap_service_priority_accounts_for_an_applicable_case_closure(self):
        self.exercise_native_cash_debit(available=0, competing_services=True, close_priority_case=True)

    @override_settings(**DEPOSIT_RECOVERY_SETTINGS)
    def test_already_mature_service_repays_the_gap_before_a_later_instant_gift(self):
        self.exercise_native_cash_debit(available=0, gift_after_maturity=timedelta(hours=1))

    @override_settings(**DEPOSIT_RECOVERY_SETTINGS)
    def test_service_and_instant_gift_at_the_same_maturity_follow_one_priority(self):
        self.exercise_native_cash_debit(available=0, gift_after_maturity=timedelta())

    @override_settings(**DEPOSIT_RECOVERY_SETTINGS)
    def test_earlier_timed_gift_repays_before_later_service_even_when_service_worker_runs_first(self):
        self.exercise_native_cash_debit(available=0, gift_after_maturity=timedelta(minutes=-90),
                                        service_worker_first=True)

    @override_settings(**DEPOSIT_PRIORITY_CLOCK_SETTINGS)
    def test_earlier_timed_gift_repays_first_only_with_its_original_debit_intact(self):
        self.exercise_native_cash_debit(available=0, gift_after_maturity=timedelta(minutes=-90))

    @override_settings(**DEPOSIT_PRIORITY_CLOCK_SETTINGS)
    def test_partially_refunded_gift_repays_before_later_service(self):
        self.exercise_native_cash_debit(available=0, gift_after_maturity=timedelta(minutes=-90),
                                        service_worker_first=True, partial_gift_case='early')

    @override_settings(**DEPOSIT_PRIORITY_CLOCK_SETTINGS)
    def test_late_gift_case_closure_yields_to_already_mature_service(self):
        self.exercise_native_cash_debit(available=0, gift_after_maturity=timedelta(minutes=-90),
                                        service_worker_first=False, partial_gift_case='late')

    @override_settings(**DEPOSIT_PRIORITY_CLOCK_SETTINGS)
    def test_overlapping_gift_and_service_maturity_does_not_reorder_by_worker_time(self):
        self.exercise_native_cash_debit(available=0, gift_after_maturity=timedelta(minutes=-90),
                                        partial_gift_case='overlap')

    @override_settings(**DEPOSIT_PRIORITY_CLOCK_SETTINGS)
    def test_reopened_partially_refunded_gift_yields_to_the_first_ready_gift(self):
        self.exercise_native_cash_debit(available=0, gift_after_maturity=timedelta(minutes=-90),
                                        partial_gift_case='reopened')

    def approve_fixture_report(self, order_id, *, complete=False):
        from wallet.models import ProviderReport

        self.login(self.provider)
        if complete:
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/complete/',
                                     {'completion_image': image()}, format='multipart'))
        report = ProviderReport.objects.get(order_id=order_id, provider=self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'RESULT', 'image': image()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.login(self.staff)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        return report

    def exercise_native_cash_debit(self, *, available, finish=False, preexisting_service=False, admit_recovery=False,
                                   competing_services=False, gift_after_maturity=None, close_priority_case=False,
                                   service_worker_first=False, partial_gift_case=None):
        from club_accounts.services import get_or_create_account_for_legacy_user
        from common.mysql_test_support import mysql_settlement_time
        from engagement.tasks import confirm_due_consumption
        from orders.models import NegotiationExecution, NegotiationProposal, OrderStatusLog
        from orders.tests.factories import make_provider, make_service, make_service_category
        from stores.db import transaction
        from wallet.cash_deposits import verify_cash_deposit_balance
        from wallet.income import release_due_income
        from wallet.models import (CashDepositTopup, IncomeHold, RefundDepositDeficit, SystemConfig,
                                   RefundDepositIncomeApplication, RefundDepositRecoveryPermit, WALLET_COIN_UNITS_KEY,
                                   Wallet, get_platform_wallet)
        from wallet.services import get_wallet
        from wallet.settlement_clocks import CONFIG_KEY

        seed_payroll_fixture()
        profile = self.register_fixture_cash_deposit()
        buyer = get_wallet(account=self.accounts[self.boss.pk], user=self.boss)
        recipient = get_wallet(account=profile.account, user_id=profile.user_id)
        store = get_platform_wallet()
        self.convert_fixture_wallets(buyer, recipient, store)
        from json import dumps
        earlier_timed_gift = gift_after_maturity is not None and gift_after_maturity < timedelta()
        freeze_hours = 2 if earlier_timed_gift else int(competing_services or gift_after_maturity is not None)
        SystemConfig.objects.update_or_create(key=CONFIG_KEY, defaults={'value': dumps({
            'aftersale_hours': 1 if close_priority_case else 0,
            'income_freeze_hours': freeze_hours,
            'version': 1,
        })})
        if available:
            role = self.staff.admin_membership.roles.first()
            role.permissions = [*role.permissions, 'wallet:adjust']
            role.save(update_fields=['permissions'])
            self.ok(self.client.post(f'/api/admin/wallets/{recipient.pk}/adjust/', {
                'amount': available, 'coin_units_per_coin': 100, 'remark': '隔离测试余额调整凭证',
                'client_request_id': 'roi-native-gap-available'}, format='json'))
        self.service.price, self.service.commission_rate = 150, 7
        self.service.save(update_fields=['price', 'commission_rate'])

        def start_service(request_id):
            self.login(self.boss)
            target = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
                'provider_id': profile.account_id, 'expected_amount': 1500, 'coin_units_per_coin': 100,
                'client_request_id': request_id}, format='json'))['id']
            self.login(self.provider)
            self.ok(self.client.post(f'/api/orders/orders/{target}/start/', {'entry_image': image()}, format='multipart'))
            return target

        order_id = start_service('roi-native-precise-gap-order')
        existing_id = (start_service('roi-native-precise-existing-order')
                       if preexisting_service or gift_after_maturity is not None else None)
        if competing_services:
            later_maturity = start_service('roi-native-gap-intake-first')
            earlier_maturity = start_service('roi-native-gap-intake-later')
        path, request = self.accept_fixture_refund(order_id, 1500, units=100, finish=finish)
        signed = NegotiationProposal.objects.get(pk=request['proposal_id'])
        recipient.refresh_from_db(); buyer.refresh_from_db(); store.refresh_from_db()
        before = (recipient.balance, buyer.balance, store.balance)
        due = 105 - available
        preview = self.ok(self.client.get(path.replace('negotiation-execution', 'negotiation-funding'),
                                          {'refund_units': 1500, 'coin_units_per_coin': 100}))
        estimate = preview['providers'][0]
        self.assertEqual((preview['coin_units_per_coin'], estimate['pending_income_units'],
                          estimate['wallet_units'], estimate['deposit_units'], estimate['shortfall_units']),
                         (100, 1395, available, due, 0))
        with transaction.atomic():
            original_topup = CashDepositTopup.objects.get(profile=profile)
            Transaction.objects.filter(pk=original_topup.platform_transaction_id).update(coin_units_per_coin=100)
            failed = self.client.post(path, request, format='json')
            self.assertNotEqual(failed.data['code'], 0, failed.data)
            self.assertFalse(Order.objects.get(pk=order_id).refund_records.exists())
            self.assertFalse(RefundDepositDeficit.objects.filter(profile=profile).exists())
            for wallet, balance in zip((recipient, buyer, store), before):
                wallet.refresh_from_db()
                self.assertEqual(wallet.balance, balance)
            transaction.set_rollback(True)
        executed = self.ok(self.client.post(path, request, format='json'))
        with override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=False):
            self.assertEqual(self.ok(self.client.post(path, request, format='json')), executed)
        current = NegotiationProposal.objects.get(pk=signed.pk)
        self.assertEqual((current.precise_basis, current.terms_hash), (signed.precise_basis, signed.terms_hash))
        execution = NegotiationExecution.objects.get(refund__order_id=order_id)
        share = execution.shares.get()
        gap = RefundDepositDeficit.objects.get(refund=execution.refund)
        debit = gap.source_store_transaction
        profile.refresh_from_db(); recipient.refresh_from_db(); buyer.refresh_from_db(); store.refresh_from_db()
        self.assertEqual((share.pending_deduction, share.wallet_deduction, share.deposit_deduction, share.coin_units_per_coin),
                         (1395, available, due, 100))
        self.assertEqual((gap.amount, gap.coin_units_per_coin, gap.remaining, gap.remaining_coin_units_per_coin,
                          debit.amount, debit.coin_units_per_coin, debit.deposit_business_cycle),
                         (due, 100, due, 100, -due, 100, profile.deposit_business_cycle))
        self.assertEqual((recipient.balance, buyer.balance, store.balance, profile.deposit_paid_hundredths),
                         (before[0] - available, before[1] + 1500, before[2] - due, 400000 - due))
        self.assertIsNotNone(verify_cash_deposit_balance(profile, recipient, store))
        if finish:
            self.approve_fixture_report(order_id)
            confirm_due_consumption()
            self.assertEqual(confirm_due_consumption(), 0)
            execution.refresh_from_db()
            self.assertIsNotNone(execution.finalized_at)
            self.assertEqual((execution.shop_transaction.amount, execution.shop_transaction.coin_units_per_coin), (105, 100))
            with override_settings(WALLET_HUNDREDTHS_API_ENABLED=True):
                SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
                detail = self.ok(self.client.get(f'/api/admin/orders/{order_id}/'))
                returned = detail['refund_summary']['records'][0]
                self.assertEqual((detail['settlement_status'], returned['wallet_deduction'],
                                  returned['deposit_deduction'], returned['recovered_amount'],
                                  returned['recovered_coin_units_per_coin']), ('SETTLED', available, due, 105, 100))
                self.login(self.provider)
                summary = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))['refund_summary']
                self.assertEqual((summary['wallet_deduction'], summary['deposit_deduction'], summary['recovered_amount'],
                                  summary['net_income'], summary['income_coin_units_per_coin']),
                                 (available, due, 105, -available, 100))
                self.assertNotIn('wallet_credit', summary['records'][0])
                self.login(self.boss)
                summary = self.ok(self.client.get(f'/api/orders/orders/{order_id}/'))['refund_summary']
                self.assertEqual((summary['amount'], summary['coin_units_per_coin'],
                                  summary['records'][0]['wallet_credit']['amount']), (1500, 100, 1500))
                self.assertNotIn('wallet_deduction', summary['records'][0])
                self.assertNotIn('deposit_deduction', summary['records'][0])
            self.login(self.staff)
        with transaction.atomic():
            Transaction.objects.filter(pk=debit.pk).update(coin_units_per_coin=10)
            self.assertNotEqual(self.client.post(path, request, format='json').data['code'], 0)
            transaction.set_rollback(True)
        if preexisting_service:
            later_id = start_service('roi-native-gap-later-permitted') if admit_recovery else None
            permit = RefundDepositRecoveryPermit.objects.get(order_id=later_id) if later_id else None
            self.approve_fixture_report(existing_id, complete=True)
            confirm_due_consumption()
            self.assertEqual(confirm_due_consumption(), 0)
            existing = Order.objects.get(pk=existing_id)
            self.assertIsNotNone(existing.settled_at)
            assignment = existing.providers.get()
            self.assertLess(assignment.created_at, gap.created_at)
            application = RefundDepositIncomeApplication.objects.get(source_transaction__order=existing)
            self.assertFalse(RefundDepositRecoveryPermit.objects.filter(order=existing).exists())
            if permit:
                permit.refresh_from_db()
                self.assertEqual((permit.close_reason, permit.income_application_id), ('GAP_PAID', application.pk))
            gap.refresh_from_db(); recipient.refresh_from_db(); profile.refresh_from_db()
            self.assertEqual((gap.remaining, application.repayments.get().amount, recipient.balance,
                              profile.deposit_paid_hundredths), (0, 105, 1290, 400000))
            self.assertEqual(self.ok(self.client.get(f'/api/admin/orders/{existing_id}/'))['settlement_status'], 'SETTLED')
            with transaction.atomic():
                type(assignment).objects.filter(pk=assignment.pk).update(created_at=gap.created_at)
                self.assertEqual(self.ok(self.client.get(f'/api/admin/orders/{existing_id}/'))['settlement_status'], 'REVIEW')
                transaction.set_rollback(True)
        if competing_services:
            for target in (earlier_maturity, later_maturity):
                self.approve_fixture_report(target, complete=True)
                if close_priority_case and target == earlier_maturity:
                    self.login(self.boss)
                    case = self.ok(self.client.post(f'/api/orders/orders/{target}/aftersale/',
                                                   {'reason': '核对较早报单的售后问题'}, format='json'))
            self.assertFalse(RefundDepositIncomeApplication.objects.filter(
                source_transaction__order_id__in=(earlier_maturity, later_maturity)).exists())
            with mysql_settlement_time(timezone.now() + timedelta(hours=2)):
                if close_priority_case:
                    from orders.models import AfterSale
                    from wallet.models import IncomeAfterSaleClosureEvidence

                    self.login(self.staff)
                    self.ok(self.client.post(f"/api/admin/aftersales/{case['id']}/resolve/",
                                             {'resolution': '售后处理完成'}, format='json'))
                    self.assertFalse(IncomeHold.objects.filter(income_transaction__order_id=earlier_maturity).exists())
                    closed = AfterSale.objects.get(pk=case['id'])
                    evidence = IncomeAfterSaleClosureEvidence.objects.get(case=closed, case_opened_at=closed.created_at)
                    self.assertIsNotNone(evidence.upper_at)
                    missing_id = {key: value for key, value in closed.history[-1].items()
                                  if key != 'income_priority_closure_id'}
                    different_scope = {**closed.history[-1], 'affected_provider_account_ids': [closed.account_id]}
                    for last_entry in (missing_id, different_scope):
                        with transaction.atomic():
                            AfterSale.objects.filter(pk=closed.pk).update(history=[*closed.history[:-1], last_entry])
                            confirm_due_consumption()
                            self.assertFalse(RefundDepositIncomeApplication.objects.filter(
                                source_transaction__order_id__in=(earlier_maturity, later_maturity)).exists())
                            transaction.set_rollback(True)
                    IncomeAfterSaleClosureEvidence.objects.filter(pk=evidence.pk).update(
                        upper_at=None, clock_evidence={'lower': evidence.clock_evidence['lower']})
                else:
                    with transaction.atomic():
                        OrderStatusLog.objects.filter(order_id=earlier_maturity, action=OrderStatusLog.Action.ASSIGN).update(
                            reason='待核对的派单记录')
                        confirm_due_consumption()
                        self.assertFalse(RefundDepositIncomeApplication.objects.filter(
                            source_transaction__order_id__in=(earlier_maturity, later_maturity)).exists())
                        gap.refresh_from_db()
                        self.assertEqual(gap.remaining, 105)
                        transaction.set_rollback(True)
                confirm_due_consumption()
                confirm_due_consumption()
                self.assertEqual(confirm_due_consumption(), 0)
                if close_priority_case:
                    evidence.refresh_from_db()
                    self.assertIsNotNone(evidence.upper_at)
            credited = dict(RefundDepositIncomeApplication.objects.filter(
                source_transaction__order_id__in=(earlier_maturity, later_maturity)).values_list(
                    'source_transaction__order_id', 'applied_amount'))
            self.assertEqual(credited, {earlier_maturity: 0 if close_priority_case else 105,
                                       later_maturity: 105 if close_priority_case else 0})
        if gift_after_maturity is not None:
            report = self.approve_fixture_report(existing_id, complete=True)
            report.refresh_from_db()
            maturity = report.submitted_at + timedelta(hours=freeze_hours)
            if earlier_timed_gift:
                self.exercise_earlier_timed_gift(profile, recipient, gap, existing_id, maturity,
                                                maturity + gift_after_maturity, service_worker_first,
                                                partial_gift_case=partial_gift_case)
                return
            other = make_provider(deposit_mode='CASH')
            other_account = get_or_create_account_for_legacy_user(other)
            other.escort_profile.account = other_account
            other.escort_profile.save(update_fields=['account'])
            other_wallet = get_wallet(user=other, account=other_account)
            Wallet.objects.filter(pk=other_wallet.pk).update(coin_units_per_coin=100)
            SystemConfig.objects.filter(key=CONFIG_KEY).update(
                value='{"aftersale_hours": 0, "income_freeze_hours": 0, "version": 2}')
            gift = make_service(price=200, service_category=make_service_category(is_gift=True))

            def gift_hold(account_id, request_id):
                self.login(self.boss)
                paid = self.ok(self.client.post('/api/orders/gifts/send/', {
                    'gift_service_id': gift.pk, 'provider_id': account_id, 'expected_amount': 2000,
                    'quantity': 1, 'coin_units_per_coin': 100, 'client_request_id': request_id,
                }, format='json'))
                return IncomeHold.objects.get(income_transaction__order_id=paid['id'])

            later_at = maturity + gift_after_maturity
            with mysql_settlement_time(later_at):
                hold = gift_hold(profile.account_id, 'roi-gap-later-instant-gift')
                self.assertEqual(hold.release_at, later_at)
                SystemConfig.objects.filter(key=CONFIG_KEY).update(
                    value='{"aftersale_hours": 0, "income_freeze_hours": 1, "version": 3}')
                other_hold = gift_hold(other_account.pk, 'roi-gap-later-unrelated-gift')
            with mysql_settlement_time(other_hold.release_at + timedelta(seconds=1)):
                self.assertLess(hold.release_at, other_hold.release_at)
                self.assertEqual(release_due_income(limit=1), 1)
                other_hold.refresh_from_db(); hold.refresh_from_db()
                self.assertEqual(other_hold.release_transaction.amount, 2000)
                self.assertIsNone(hold.released_at)
                self.assertEqual(release_due_income(), 0)
                with transaction.atomic():
                    from django.db.models import F
                    Transaction.objects.filter(order_id=hold.income_transaction.order_id, tx_type='GIFT', amount__lt=0).update(
                        amount=-1999, balance_after=F('balance_before') - 1999)
                    self.assertEqual(release_due_income(), 0)
                    gap.refresh_from_db(); hold.refresh_from_db()
                    self.assertEqual((gap.remaining, hold.released_at), (105, None))
                    transaction.set_rollback(True)
                confirm_due_consumption()
                application = RefundDepositIncomeApplication.objects.get(source_transaction__order_id=existing_id)
                self.assertEqual(application.applied_amount, 105)
                self.assertEqual(release_due_income(), 1)
                self.assertEqual(release_due_income(), 0)
                hold.refresh_from_db(); recipient.refresh_from_db()
                self.assertEqual((hold.release_transaction.amount, recipient.balance), (2000, 3290))

    def exercise_earlier_timed_gift(self, profile, recipient, gap, service_id, maturity, paid_at, service_worker_first, *,
                                    partial_gift_case=None):
        from contextlib import nullcontext
        from django.db.models import F, Q
        from unittest.mock import patch
        from common.mysql_test_support import mysql_settlement_time
        from engagement.tasks import confirm_due_consumption
        from orders.tests.factories import make_service, make_service_category
        from stores.db import transaction
        from wallet.income import release_due_income
        from wallet.models import IncomeAfterSaleClosureEvidence, IncomeHold, RefundDepositIncomeApplication, SystemConfig
        from wallet.settlement_clocks import CONFIG_KEY

        from json import dumps

        SystemConfig.objects.filter(key=CONFIG_KEY).update(value=dumps({
            'aftersale_hours': int(bool(partial_gift_case)), 'income_freeze_hours': 1, 'version': 2,
        }))
        gift = make_service(price=200, service_category=make_service_category(is_gift=True))
        unrelated_hold = None
        with mysql_settlement_time(paid_at):
            self.login(self.boss)
            order_id = self.ok(self.client.post('/api/orders/gifts/send/', {
                'gift_service_id': gift.pk, 'provider_id': profile.account_id, 'expected_amount': 2000,
                'quantity': 1, 'coin_units_per_coin': 100, 'client_request_id': 'roi-earlier-timed-gift',
            }, format='json'))['id']
            if not service_worker_first and not partial_gift_case:
                SystemConfig.objects.filter(key=CONFIG_KEY).update(
                    value='{"aftersale_hours": 0, "income_freeze_hours": 3, "version": 3}')
                additional = make_service(price=2000, commission_rate=0, service_category=gift.service_category)
                additional_order = self.ok(self.client.post('/api/orders/gifts/send/', {
                    'gift_service_id': additional.pk, 'provider_id': profile.account_id, 'expected_amount': 20000,
                    'quantity': 1, 'coin_units_per_coin': 100, 'client_request_id': 'roi-later-frozen-gift',
                }, format='json'))['id']
                unrelated_hold = IncomeHold.objects.get(income_transaction__order_id=additional_order)
        hold = IncomeHold.objects.get(income_transaction__order_id=order_id)
        remaining = 1500 if partial_gift_case else 2000
        second_hold = None
        other_wallet_hold = None
        case_status = 'PARTIALLY_REFUNDED'
        if partial_gift_case:
            with mysql_settlement_time(paid_at + timedelta(minutes=1)):
                self.login(self.boss)
                case = self.ok(self.client.post(f'/api/orders/orders/{order_id}/aftersale/', {
                    'reason': '核对原赠礼实付', 'client_request_id': 'roi-priority-gift-case',
                }, format='json'))
            closure_at = paid_at + timedelta(minutes=2)
            if partial_gift_case == 'late':
                closure_at = maturity + timedelta(seconds=30)
            elif partial_gift_case == 'overlap':
                closure_at = maturity - timedelta(seconds=30)
            from orders.models import OrderRefund

            closure_at = closure_at.replace(microsecond=0)
            observer = (patch('wallet.income_priority_evidence._observe') if partial_gift_case == 'overlap'
                        else nullcontext())
            with (mysql_settlement_time(closure_at),
                  patch.object(OrderRefund._meta.get_field('created_at'), '_get_default', return_value=closure_at), observer):
                self.login(self.staff)
                quote = self.ok(self.client.get(f'/api/admin/orders/{order_id}/refund-preview/', {
                    'refund_amount': 500, 'coin_units_per_coin': 100,
                }))
                self.assertTrue(quote['eligible'], quote)
                case_path = f"/api/admin/aftersales/{case['id']}/refund/"
                refund = {'refund_amount': 500, 'coin_units_per_coin': 100, 'plan_token': quote['plan_token'],
                          'resolution': '退回五店币赠礼本金', 'client_request_id': 'roi-priority-gift-refund'}
                self.assertEqual(self.ok(self.client.post(case_path, refund, format='json'))['status'], 'PARTIALLY_REFUNDED')
            from orders.financial_lock import lock_order_money
            from wallet.income_priority_evidence import recover_pending

            # A test clock held at one instant may invalidate the post-commit
            # elapsed-time proof. Observe the commit before either worker runs.
            observe_at = maturity + timedelta(seconds=30) if partial_gift_case == 'overlap' else closure_at + timedelta(seconds=1)
            with mysql_settlement_time(observe_at), transaction.atomic():
                lock_order_money()
                recover_pending([hold.pk], [order_id])
            hold.refresh_from_db()
            self.assertEqual((hold.amount, hold.recovered_amount), (2000, 500))
            if partial_gift_case == 'reopened':
                from club_accounts.services import get_or_create_account_for_legacy_user
                from orders.tests.factories import make_provider
                from wallet.models import Wallet
                from wallet.services import get_wallet

                other = make_provider(deposit_mode='CASH')
                other_account = get_or_create_account_for_legacy_user(other)
                other.escort_profile.account = other_account
                other.escort_profile.save(update_fields=['account'])
                other_wallet = get_wallet(user=other, account=other_account)
                Wallet.objects.filter(pk=other_wallet.pk).update(coin_units_per_coin=100)
                with mysql_settlement_time(paid_at + timedelta(minutes=15)):
                    self.login(self.boss)
                    reopened = self.ok(self.client.post(f'/api/orders/orders/{order_id}/aftersale/', {
                        'reason': '再次核对赠礼金额', 'client_request_id': 'roi-priority-gift-reopened',
                    }, format='json'))
                    self.assertEqual(reopened['id'], case['id'])
                    second_id = self.ok(self.client.post('/api/orders/gifts/send/', {
                        'gift_service_id': gift.pk, 'provider_id': profile.account_id, 'expected_amount': 2000,
                        'quantity': 1, 'coin_units_per_coin': 100, 'client_request_id': 'roi-second-priority-gift',
                    }, format='json'))['id']
                    other_id = self.ok(self.client.post('/api/orders/gifts/send/', {
                        'gift_service_id': gift.pk, 'provider_id': other_account.pk, 'expected_amount': 2000,
                        'quantity': 1, 'coin_units_per_coin': 100, 'client_request_id': 'roi-other-wallet-gift',
                    }, format='json'))['id']
                second_hold = IncomeHold.objects.get(income_transaction__order_id=second_id)
                other_wallet_hold = IncomeHold.objects.get(income_transaction__order_id=other_id)
                closure_at = maturity + timedelta(seconds=30)
                with mysql_settlement_time(closure_at):
                    self.login(self.staff)
                    self.ok(self.client.post(f"/api/admin/aftersales/{case['id']}/resolve/", {
                        'resolution': '核对原回执后结案',
                    }, format='json'))
                with mysql_settlement_time(closure_at + timedelta(seconds=1)), transaction.atomic():
                    lock_order_money()
                    recover_pending([hold.pk, second_hold.pk], [order_id])
                case_status = 'RESOLVED'
        self.assertLess(hold.release_at, maturity)
        if unrelated_hold:
            self.assertEqual(unrelated_hold.amount, 20000)
            self.assertGreater(unrelated_hold.release_at, maturity + timedelta(minutes=1))
        with mysql_settlement_time(maturity + timedelta(minutes=1)):
            if partial_gift_case == 'overlap':
                confirm_due_consumption()
                self.assertEqual(release_due_income(), 0)
                hold.refresh_from_db(); gap.refresh_from_db(); recipient.refresh_from_db()
                self.assertEqual((hold.released_at, gap.remaining, recipient.balance, recipient.frozen_amount),
                                 (None, 105, 0, 1500))
                self.assertFalse(Transaction.objects.filter(order_id=service_id, tx_type='INCOME').exists())
                return
            if service_worker_first:
                confirm_due_consumption()
                gap.refresh_from_db(); recipient.refresh_from_db()
                self.assertEqual((gap.remaining, recipient.balance, recipient.frozen_amount), (105, 0, remaining + 1395))
                service_hold = IncomeHold.objects.get(income_transaction__order_id=service_id)
                self.assertIsNone(service_hold.released_at)
                self.assertFalse(RefundDepositIncomeApplication.objects.filter(source_transaction__order_id=service_id).exists())
            elif partial_gift_case == 'late':
                self.assertEqual(release_due_income(), 0)
                gap.refresh_from_db()
                self.assertEqual(gap.remaining, 105)
                confirm_due_consumption()
            elif second_hold:
                self.assertLess(hold.release_at, second_hold.release_at)
                self.assertLess(second_hold.release_at, maturity)
                from orders.models import AfterSale

                with transaction.atomic():
                    row = AfterSale.objects.get(pk=case['id'])
                    row.history[-1]['income_priority_closure_id'] = 0
                    row.save(update_fields=['history'])
                    self.assertEqual(release_due_income(limit=1), 1)
                    hold.refresh_from_db(); second_hold.refresh_from_db(); other_wallet_hold.refresh_from_db(); gap.refresh_from_db()
                    self.assertIsNotNone(other_wallet_hold.released_at)
                    self.assertEqual((hold.released_at, second_hold.released_at, gap.remaining), (None, None, 105))
                    transaction.set_rollback(True)
                self.assertEqual(release_due_income(limit=1), 1)
                hold.refresh_from_db(); second_hold.refresh_from_db(); gap.refresh_from_db()
                self.assertIsNone(hold.released_at)
                self.assertEqual(gap.remaining, 0)
                application = RefundDepositIncomeApplication.objects.get(source_transaction=second_hold.release_transaction)
                self.assertEqual((application.applied_amount, application.repayments.get().deficit_id), (105, gap.pk))
            else:
                with transaction.atomic():
                    Transaction.objects.filter(order_id=order_id, tx_type='GIFT', amount__lt=0).update(
                        amount=-1999, balance_after=F('balance_before') - 1999)
                    self.assertEqual(release_due_income(), 0)
                    gap.refresh_from_db(); hold.refresh_from_db()
                    self.assertEqual((gap.remaining, hold.released_at), (105, None))
                    transaction.set_rollback(True)
                with transaction.atomic():
                    Transaction.objects.filter(pk__in=(hold.income_transaction_id, hold.freeze_transaction_id)).update(
                        coin_units_per_coin=10)
                    with patch('wallet.income._can_schedule_exact_gift_hold', return_value=True):
                        self.assertEqual(release_due_income(), 0)
                    gap.refresh_from_db(); hold.refresh_from_db(); recipient.refresh_from_db()
                    self.assertEqual((gap.remaining, hold.released_at, recipient.frozen_amount), (105, None, 22000))
                    transaction.set_rollback(True)
            released = release_due_income()
            if not released:
                self.fail(list(IncomeAfterSaleClosureEvidence.objects.filter(
                    Q(hold__wallet=recipient) | Q(case__order_id=order_id)
                ).values('pk', 'hold_id', 'case_id', 'lower_at', 'upper_at', 'clock_evidence')))
            hold.refresh_from_db(); gap.refresh_from_db()
            self.assertEqual((hold.release_transaction.amount, gap.remaining), (remaining, 0))
            gift_application = RefundDepositIncomeApplication.objects.get(source_transaction=hold.release_transaction)
            if partial_gift_case == 'late' or second_hold:
                self.assertEqual(gift_application.applied_amount, 0)
            else:
                self.assertEqual((gift_application.applied_amount, gift_application.repayments.get().deficit_id), (105, gap.pk))
            if partial_gift_case:
                self.login(self.staff)
                self.assertEqual(self.ok(self.client.post(case_path, refund, format='json'))['status'], case_status)
                if gift_application.applied_amount:
                    from orders.precise_gift_refunds import posted_gift_refund

                    gift_order = Order.objects.get(pk=order_id)
                    original = gift_order.refund_records.get(client_request_id=refund['client_request_id'])
                    self.assertIsNotNone(posted_gift_refund(gift_order, original))
                    with transaction.atomic():
                        bad_id = gift_application.repayments.get().provider_transaction_id
                        Transaction.objects.filter(pk=bad_id).update(amount=-104, balance_after=F('balance_before') - 104)
                        self.assertIsNone(posted_gift_refund(gift_order, original))
                        transaction.set_rollback(True)
            confirm_due_consumption()
            release_due_income()
            self.assertEqual((confirm_due_consumption(), release_due_income()), (0, 0))
        service_application = RefundDepositIncomeApplication.objects.get(source_transaction__order_id=service_id)
        recipient.refresh_from_db(); profile.refresh_from_db()
        if unrelated_hold:
            unrelated_hold.refresh_from_db()
            self.assertIsNone(unrelated_hold.released_at)
        self.assertEqual((service_application.applied_amount, recipient.balance, recipient.frozen_amount,
                          profile.deposit_paid_hundredths),
                         (105 if partial_gift_case == 'late' else 0, remaining + 1290 + (2000 if second_hold else 0),
                          20000 if unrelated_hold else 0, 400000))

    def test_payment_and_negotiated_refund_are_reported_in_their_own_months(self):
        from club_accounts.services import get_or_create_account_for_legacy_user
        from orders.tests.factories import make_user
        seed_payroll_fixture()
        boss_account = self.accounts[self.boss.pk]
        boss_account.inviter = get_or_create_account_for_legacy_user(make_user())
        boss_account.inviter_commission_rate = 10
        boss_account.save(update_fields=['inviter', 'inviter_commission_rate'])
        role = self.staff.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'support:edit', 'order:refund', 'roi:view']
        role.save(update_fields=['permissions'])
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {'service_id': self.service.pk,
            'provider_id': self.accounts[self.provider.pk].pk, 'client_request_id': 'roi-event-order'}, format='json'))['id']
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/', {'entry_image': image()}, format='multipart'))
        self.login(self.staff)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {'order_id': order_id,
            'affected_provider_account_ids': [self.accounts[self.provider.pk].pk], 'reason': '核对退款月份',
            'client_request_id': 'roi-event-case'}, format='json'))
        proposal = self.ok(self.client.post(f"/api/admin/aftersales/{case['id']}/negotiation-proposal/", {
            'request_id': 'roi-event-proposal', 'expected_version': 0, 'refund_units': 2500,
            'provider_terms': [{'account_id': self.accounts[self.provider.pk].pk, 'retained_units': 5500}],
            'explanation': '退款由陪玩承担'}, format='json'))
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.staff)
        self.ok(self.client.post(f"/api/admin/aftersales/{case['id']}/negotiation-execution/", {
            'proposal_id': proposal['id'], 'client_request_id': 'roi-event-refund'}, format='json'))

        today = timezone.localdate()
        previous_day = today.replace(day=1) - timedelta(days=1)
        earlier = timezone.make_aware(datetime.combine(previous_day, time(hour=10)))
        Transaction.objects.filter(order_id=order_id, tx_type='PAY', amount__lt=0).update(created_at=earlier)
        Order.objects.filter(pk=order_id).update(created_at=earlier)
        previous = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': previous_day.isoformat(), 'end_date': previous_day.isoformat()}))
        current = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': today.isoformat(), 'end_date': today.isoformat()}))
        self.assertEqual(previous['roas']['net_consumption_fen'], 10000)
        self.assertEqual(current['roas']['net_consumption_fen'], -2500)
        self.assertEqual(previous['operating']['net_consumption_fen'], 10000)
        self.assertEqual(current['operating']['net_consumption_fen'], -2500)
        self.assertEqual((previous['operating']['paid_consumption_fen'], previous['operating']['refunded_consumption_fen']), (10000, 0))
        self.assertEqual((current['operating']['paid_consumption_fen'], current['operating']['refunded_consumption_fen']), (0, 2500))
        self.assertEqual(previous['operating']['provider_cost_fen'], 8000, previous)
        self.assertEqual(current['operating']['provider_cost_fen'], -2500, current)
        self.assertEqual(previous['operating']['referral_cost_fen'], 200, previous)
        self.assertEqual(current['operating']['referral_cost_fen'], 0, current)
        self.assertFalse(previous['operating']['complete'])
        self.assertFalse(current['operating']['complete'])
        self.assertIsNone(previous['operating']['profit_fen'])
        self.assertIsNone(current['operating']['profit_fen'])
        from orders.models import OrderRefund
        refund = OrderRefund.objects.get(order_id=order_id)
        original_effects = refund.benefit_effects
        refund.benefit_effects = {**original_effects, 'negotiation_execution_version': 99}
        refund.save(update_fields=['benefit_effects'])
        disputed = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': today.isoformat(), 'end_date': today.isoformat()}))['operating']
        self.assertEqual(disputed['net_consumption_fen'], -2500)
        self.assertIsNone(disputed['provider_cost_fen'])
        self.assertIn(order_id, disputed['unknown_cost_order_ids'])
        refund.benefit_effects = original_effects
        refund.save(update_fields=['benefit_effects'])
        from console.models import BusinessDictionaryItem, SalaryPlan
        role.permissions = [*role.permissions, 'salary:edit', 'cost:edit']
        role.save(update_fields=['permissions'])
        plan = SalaryPlan.objects.create(position=BusinessDictionaryItem.objects.get(type='SALARY_POSITION', code='OPERATIONS'),
                                         name='跨月核算零薪资')
        category = BusinessDictionaryItem.objects.get(type='COST_CATEGORY', code='AD_SPEND')
        channel = BusinessDictionaryItem.objects.get(type='AD_CHANNEL', code='UNKNOWN')
        for day in (previous_day, today):
            assigned = self.client.post('/api/admin/salary-assignments/', {
                'month': day.strftime('%Y-%m'), 'account': self.accounts[self.staff.pk].pk, 'plan': plan.pk}, format='json')
            self.assertEqual((assigned.status_code, assigned.data['code']), (201, 0), assigned.data)
            ad = self.client.post('/api/admin/operating-costs/', {
                'day': day.isoformat(), 'category': category.pk, 'channel': channel.pk, 'amount_fen': 0,
                'note': '隔离测试：未投流', 'client_request_id': f'roi-zero-ad-{day}'}, format='json')
            self.assertIn(ad.status_code, (200, 201), ad.data)
            self.assertEqual(ad.data['code'], 0, ad.data)
        prior_estimate = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': previous_day.isoformat(), 'end_date': previous_day.isoformat()}))['provisional']
        refund_estimate = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': today.isoformat(), 'end_date': today.isoformat()}))['provisional']
        self.assertTrue(prior_estimate['complete'], prior_estimate)
        self.assertTrue(refund_estimate['complete'], refund_estimate)
        self.assertEqual((prior_estimate['total_cost_fen'], prior_estimate['profit_fen']), (8200, 1800))
        self.assertEqual((refund_estimate['total_cost_fen'], refund_estimate['profit_fen']), (-2500, 0))
        # Once the original service is actually settled, the same historical
        # event periods and the unrecovered net referral liability stay stable.
        from unittest.mock import patch
        from engagement.confirmation import process_order
        from wallet.models import ProviderReport
        report = ProviderReport.objects.get(order_id=order_id, provider=self.provider)
        self.login(self.provider)
        for kind in ('COMPLETION', 'RESULT'):
            self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                {'kind': kind, 'image': image()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.login(self.staff)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        report.refresh_from_db()
        from stores.context import current_store, resolve_store, store_context
        with store_context(current_store() or resolve_store()), patch('django.utils.timezone.now', return_value=report.submitted_at + timedelta(hours=73)):
            self.assertTrue(process_order(order_id))
        prior_after_settlement = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': previous_day.isoformat(), 'end_date': previous_day.isoformat()}))
        refund_after_settlement = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': today.isoformat(), 'end_date': today.isoformat()}))
        self.assertEqual((prior_after_settlement['operating']['provider_cost_fen'],
                          prior_after_settlement['operating']['referral_cost_fen']), (8000, 200))
        self.assertEqual((refund_after_settlement['operating']['provider_cost_fen'],
                          refund_after_settlement['operating']['referral_cost_fen']), (-2500, 0))


@override_settings(BOSS_FUNDING_SELECTION_ENABLED=True, ORDINARY_SERVICE_FUNDING_ENABLED=True,
                   ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                   PLATFORM_IDENTITY_ENABLED=True, PLATFORM_PASS_REPAYMENT_ENABLED=True,
                   NEGOTIATION_PROPOSAL_ENABLED=True,
                   NEGOTIATION_REFUND_EXECUTION_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   ORDER_SETTLEMENT_MODE='REPORT_APPROVAL', REQUIRE_ORDER_EVIDENCE_IMAGES=True,
                   REQUIRE_RECHARGE_PROOF=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   PAYROLL_REFUND_ACCOUNTING_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True)
@skipUnless(connection.vendor == 'mysql',
            'ROI 暂估完整度依赖工资预览 can_confirm，须退款工资核算＋工资事件屏障；屏障旗标使资金写入取 MySQL 行锁，SQLite 无法承载（18-盘点工资屏障待联调）')
class RoiFundingSourcesTest(APITransactionTestCase):
    def setUp(self):
        from console.payroll_models import PayrollEventBarrier

        release_flow.ReleaseFlowTest.setUp(self)
        PayrollEventBarrier.objects.get_or_create(pk=1)

    login = release_flow.ReleaseFlowTest.login
    ok = release_flow.ReleaseFlowTest.ok
    recharge = release_flow.ReleaseFlowTest.recharge
    finish = release_flow.ReleaseFlowTest.finish

    def test_used_gift_balance_is_a_separate_operating_cost(self):
        from console.models import BusinessDictionaryItem, SalaryPlan
        seed_payroll_fixture()
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'roi:view', 'salary:edit', 'cost:edit']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        today = timezone.localdate()
        position = BusinessDictionaryItem.objects.get(type='SALARY_POSITION', code='OPERATIONS')
        plan = SalaryPlan.objects.create(position=position, name='隔离验证零薪资')
        assigned = self.client.post('/api/admin/salary-assignments/', {
            'month': today.strftime('%Y-%m'), 'account': self.accounts[self.admin.pk].pk, 'plan': plan.pk}, format='json')
        self.assertEqual((assigned.status_code, assigned.data['code']), (201, 0), assigned.data)
        cost = self.client.post('/api/admin/operating-costs/', {
            'day': today.isoformat(), 'category': BusinessDictionaryItem.objects.get(type='COST_CATEGORY', code='AD_SPEND').pk,
            'channel': BusinessDictionaryItem.objects.get(type='AD_CHANNEL', code='UNKNOWN').pk,
            'amount_fen': 0, 'note': '隔离测试：当日未投流', 'client_request_id': 'roi-gift-ad-zero'}, format='json')
        self.assertIn(cost.status_code, (200, 201), cost.data)
        self.assertEqual(cost.data['code'], 0, cost.data)
        self.ok(self.recharge())
        self.login(self.boss)
        data = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'roi-gift-source',
            'gift_balance_amount': 1000, 'compensation_balance_amount': 0}, format='json'))
        self.login(self.admin)
        day = timezone.localdate().isoformat()
        result = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))
        operating = result['operating']
        self.assertEqual((operating['net_consumption_fen'], operating['provider_cost_fen'],
                          operating['gift_compensation_cost_fen']), (10000, 8000, 1000), result)
        self.assertTrue(result['provisional']['complete'], result)
        self.assertEqual((result['provisional']['total_cost_fen'], result['provisional']['profit_fen']), (9000, 1000))
        report = self.finish(Order.objects.get(pk=data['id']))
        self.login(self.admin)
        result = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))
        self.assertEqual(result['operating']['provider_cost_fen'], 8000, result)
        self.login(self.provider)
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/images/',
                                 {'kind': 'RESULT', 'image': image()}, format='multipart'))
        self.ok(self.client.post(f'/api/wallet/reports/{report.pk}/submit/', {}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(f'/api/admin/reports/{report.pk}/approve/', {}, format='json'))
        report.refresh_from_db()
        from common.mysql_test_support import mysql_settlement_time
        from engagement.confirmation import process_order
        from stores.context import resolve_store, store_context
        with store_context(resolve_store()), mysql_settlement_time(report.submitted_at + timedelta(hours=73)):
            self.assertTrue(process_order(data['id']))
        result = self.ok(self.client.get('/api/admin/operating-roi/', {'start_date': day, 'end_date': day}))
        self.assertEqual((result['operating']['provider_cost_fen'], result['operating']['gift_compensation_cost_fen']),
                         (8000, 1000), result)
        self.assertEqual(result['provisional']['profit_fen'], 1000, result)

    def test_cross_month_refund_reverses_gift_cost_only_when_gift_is_returned(self):
        from engagement.models import RechargePackage
        seed_payroll_fixture()
        RechargePackage.objects.filter(amount=20000).update(gift_amount=4000)
        role = self.admin.admin_membership.roles.first()
        role.permissions = [*role.permissions, 'roi:view', 'support:edit', 'order:refund']
        role.save(update_fields=['permissions'])
        self.login(self.admin)
        self.ok(self.client.post('/api/admin/wallets/recharge/', {
            'account_id': self.accounts[self.boss.pk].pk, 'amount': 20000, 'gift_amount': 4000,
            'trade_no': 'roi-gift-receipt', 'client_request_id': 'roi-gift-receipt',
            'proof_image': release_flow.screenshot()}, format='multipart'))
        self.login(self.boss)
        order_id = self.ok(self.client.post('/api/orders/create/', {
            'service_id': self.service.pk, 'provider_id': self.accounts[self.provider.pk].pk,
            'support_contact_id': self.card.pk, 'client_request_id': 'roi-gift-refund-order',
            'gift_balance_amount': 4000, 'compensation_balance_amount': 0}, format='json'))['id']
        self.login(self.provider)
        self.ok(self.client.post(f'/api/orders/orders/{order_id}/start/', {'entry_image': image()}, format='multipart'))
        self.login(self.admin)
        case = self.ok(self.client.post('/api/admin/aftersales/open-negotiation/', {'order_id': order_id,
            'affected_provider_account_ids': [self.accounts[self.provider.pk].pk], 'reason': '核对赠送余额退款',
            'client_request_id': 'roi-gift-refund-case'}, format='json'))
        proposal = self.ok(self.client.post(f"/api/admin/aftersales/{case['id']}/negotiation-proposal/", {
            'request_id': 'roi-gift-refund-plan', 'expected_version': 0, 'refund_units': 7000,
            'provider_terms': [{'account_id': self.accounts[self.provider.pk].pk, 'retained_units': 1000}],
            'explanation': '退回本金和部分赠送余额'}, format='json'))
        for user in (self.boss, self.provider):
            self.login(user)
            self.ok(self.client.post(f'/api/orders/orders/{order_id}/negotiation-proposal/',
                {'proposal_id': proposal['id'], 'accepted': True}, format='json'))
        self.login(self.admin)
        self.ok(self.client.post(f"/api/admin/aftersales/{case['id']}/negotiation-execution/", {
            'proposal_id': proposal['id'], 'client_request_id': 'roi-gift-refund-post'}, format='json'))
        today = timezone.localdate()
        previous_day = today.replace(day=1) - timedelta(days=1)
        earlier = timezone.make_aware(datetime.combine(previous_day, time(hour=10)))
        Transaction.objects.filter(order_id=order_id, tx_type='PAY', amount__lt=0).update(created_at=earlier)
        Order.objects.filter(pk=order_id).update(created_at=earlier)
        prior = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': previous_day.isoformat(), 'end_date': previous_day.isoformat()}))['operating']
        later = self.ok(self.client.get('/api/admin/operating-roi/', {
            'start_date': today.isoformat(), 'end_date': today.isoformat()}))['operating']
        self.assertEqual((prior['net_consumption_fen'], prior['provider_cost_fen'], prior['gift_compensation_cost_fen']),
                         (10000, 8000, 4000))
        self.assertEqual((later['net_consumption_fen'], later['provider_cost_fen'], later['gift_compensation_cost_fen']),
                         (-7000, -7000, -1000))
