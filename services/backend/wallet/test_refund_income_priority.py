"""Real gift payments must not bypass an earlier eligible frozen income."""
from datetime import timedelta, timezone as dt_timezone
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from common import integration_gates
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.deposit_clearance import clearance_evidence
from orders.models import Order, OrderRefund
from orders.tests.factories import make_completed_order, make_console_user
from wallet.income import PRIORITY_GIFT_FREEZE_REMARK
from wallet.models import IncomeAfterSaleClosureEvidence, IncomeHold, RefundDepositIncomeApplication, Transaction, get_platform_wallet
from wallet import test_gift_income_clocks
from wallet.test_gift_income_clocks import release_due_income as _sqlite_release_due_income
from stores.context import current_store, resolve_store, store_context
from stores.db import transaction
from stores.tests_hosts import xinan_store


from contextlib import contextmanager
from dataclasses import replace


def _shifted_evidence(evidence, delta_ns):
    return {**evidence, 'before_ns': evidence['before_ns'] + delta_ns,
            'after_ns': evidence['after_ns'] + delta_ns}


class _SimulatedClockControl:
    def __init__(self, target):
        self.target = target
        self.wall_offset = None
        self.wall_offset_ns = 0

    def anchor(self, real_utc):
        if self.wall_offset is None:
            self.wall_offset = self.target - real_utc
            self.wall_offset_ns = (self.wall_offset // timedelta(microseconds=1)) * 1000

    def advance(self, delta):
        self.wall_offset += delta
        self.wall_offset_ns += (delta // timedelta(microseconds=1)) * 1000


_SIM_CLOCK_STACK = []


@contextmanager
def _simulated_db_clock(instant):
    from wallet import settlement_clocks, income_priority_evidence
    target = instant.astimezone(dt_timezone.utc)
    if _SIM_CLOCK_STACK and _SIM_CLOCK_STACK[-1].target == target:
        yield _SIM_CLOCK_STACK[-1]
        return
    orig_clock_sample = getattr(settlement_clocks, '_pilot_unpatched_sample', settlement_clocks.sample)
    orig_raw_sample = getattr(income_priority_evidence, '_pilot_unpatched_sample_raw', income_priority_evidence._sample)
    control = _SimulatedClockControl(target)

    def fake_clock_sample(*, fresh=False):
        real = orig_clock_sample(fresh=True)
        real_utc = real.at.astimezone(dt_timezone.utc)
        control.anchor(real_utc)
        return replace(real, at=real_utc + control.wall_offset,
                       evidence=_shifted_evidence(real.evidence, control.wall_offset_ns))

    def fake_raw_sample():
        real_instant, driver, evidence = orig_raw_sample()
        real_utc = real_instant.astimezone(dt_timezone.utc)
        control.anchor(real_utc)
        return real_utc + control.wall_offset, driver, _shifted_evidence(evidence, control.wall_offset_ns)

    with patch.object(settlement_clocks, 'sample', side_effect=fake_clock_sample), \
            patch('wallet.income_priority_evidence._sample', side_effect=fake_raw_sample):
        _SIM_CLOCK_STACK.append(control)
        try:
            yield control
        finally:
            _SIM_CLOCK_STACK.pop()


@contextmanager
def _clock_patch(instant):
    with _simulated_db_clock(instant) as control, patch('django.utils.timezone.now', return_value=instant):
        yield control


def release_due_income(*, now=None, limit=500):
    if connection.vendor == 'sqlite':
        return _sqlite_release_due_income(now=now, limit=limit)
    from wallet.income import release_due_income as prod_release
    from wallet import settlement_clocks
    if now is None:
        return prod_release(limit=limit)
    with _simulated_db_clock(now):
        initial = replace(settlement_clocks.sample(), at=now.astimezone(dt_timezone.utc))
        return prod_release(now=initial, limit=limit)


@skipUnless(connection.vendor == 'sqlite', 'Uses SQLite trusted_test_clock fixture via priority helper')
@override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   REQUIRE_RECHARGE_PROOF=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False)
class RefundIncomePriorityTest(TestCase):
    send = test_gift_income_clocks.GiftIncomeClocksTest.send
    configure = test_gift_income_clocks.GiftIncomeClocksTest.configure

    def setUp(self):
        test_gift_income_clocks.GiftIncomeClocksTest.setUp(self)
        store = current_store()
        host = 'xa.esports.club' if store and store.slug == 'xinan' else 'sl.esports.club'
        self.clients[0].defaults['HTTP_HOST'] = host
        self.clients[1].defaults['HTTP_HOST'] = host
        self.clients[2].defaults['HTTP_HOST'] = 'admin.esports.club'
        # Replace the shared fixture's direct balance with a real staff recharge.
        self.boss_wallet.balance = 0
        self.boss_wallet.save(update_fields=['balance'])
        staff = make_console_user(['wallet:recharge', 'escort:view', 'escort:deposit_topup', 'order:refund'])
        account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        admin = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
        quote = admin.get('/api/admin/wallets/recharge-quote/', {'amount': 8000})
        self.assertEqual(quote.data['code'], 0, quote.data)
        result = admin.post('/api/admin/wallets/recharge/', {'account_id': self.accounts[0].pk,
            'amount': 8000, 'gift_amount': 0, 'trade_no': 'income-priority-recharge',
            'client_request_id': 'income-priority-recharge', 'bonus_version': quote.data['data']['version']}, format='json')
        self.assertEqual(result.data['code'], 0, result.data)
        self.account = self.accounts[1]
        self.profile = self.provider.escort_profile
        self.profile.deposit_mode = 'CASH'
        self.profile.deposit_paid = 0
        self.profile.save(update_fields=['deposit_mode', 'deposit_paid'])
        topup = admin.post(f'/api/admin/escorts/{self.profile.pk}/deposit-topups/', {
            'amount': 10000, 'reason': '隔离线下押金', 'reference': 'PRIORITY-RECEIPT',
            'client_request_id': 'priority-cash-receipt'}, format='multipart')
        self.assertEqual(topup.data['code'], 0, topup.data)
        self.wallet = self.provider_wallet
        self.platform = get_platform_wallet()
        self.operator, self.operator_account = staff, account
        self.order = make_completed_order(self.boss, self.provider, amount=10000,
            provider_account=self.account, payment_status='PAID')
        Order.objects.filter(pk=self.order.pk).update(completed_at=self.order.created_at,
            settled_at=self.order.created_at, provider_income=0)

    def gap(self, amount):
        from wallet.refund_deposit import charge_refund_deposit
        refund = OrderRefund.objects.create(order=self.order, amount=amount, reason='隔离退款夹具',
            operator=self.operator, operator_account=self.operator_account)
        with transaction.atomic():
            return charge_refund_deposit(refund=refund, profile=self.profile, amount=amount,
                operator=self.operator, operator_account=self.operator_account)

    def test_due_gift_precedes_later_zero_clock_gift_and_clearance_accepts_queue(self):
        self.configure(1, 1)
        earlier = self.send('priority-earlier-gift')
        deficit = self.gap(2000)
        prior_hold = IncomeHold.objects.get(income_transaction__order=earlier)
        current = prior_hold.release_at + timedelta(minutes=1)
        with _clock_patch(current):
            self.configure(0, 0, version=1)
            later = self.send('priority-later-gift')
            later_hold = IncomeHold.objects.get(income_transaction__order=later)
            freeze = Transaction.objects.get(order=later, wallet=self.wallet, tx_type='EARNINGS_FREEZE')
            self.assertEqual((later_hold.release_at, freeze.remark), (later.completed_at, PRIORITY_GIFT_FREEZE_REMARK))
            deficit.refresh_from_db()
            self.assertEqual(deficit.remaining, 2000)
            self.assertFalse(RefundDepositIncomeApplication.objects.filter(source_transaction__order=later).exists())
            self.assertEqual(release_due_income(now=current, limit=1), 1)
            deficit.refresh_from_db(); later_hold.refresh_from_db()
            self.assertEqual((deficit.remaining, later_hold.released_at), (400, None))
            self.assertEqual(release_due_income(now=current, limit=1), 1)
            deficit.refresh_from_db(); later_hold.refresh_from_db(); self.wallet.refresh_from_db()
            self.assertEqual((deficit.remaining, self.wallet.balance), (0, 1200))
            self.assertEqual(later_hold.released_at, current)
            evidence = clearance_evidence(self.profile, self.wallet, now=current)
            self.assertFalse(evidence.needs_review)
            self.assertEqual(evidence.last_closed_at, current)

    def test_mysql_isolation_cannot_be_assumed_from_session_default(self):
        from wallet.refund_priority import require_current_priority_read
        connection = MagicMock(vendor='mysql', in_atomic_block=True)
        cursor = connection.cursor.return_value.__enter__.return_value
        with patch('wallet.refund_priority.transaction.get_connection', return_value=connection):
            cursor.fetchone.return_value = ('REPEATABLE READ',)
            with self.assertRaises(ValidationError):
                require_current_priority_read()
            cursor.fetchone.return_value = None
            with self.assertRaises(ValidationError):
                require_current_priority_read()

    def test_earlier_gift_with_open_aftersale_does_not_block_releasable_income(self):
        self.configure(1, 1)
        earlier = self.send('priority-open-case-gift')
        case = self.clients[0].post(f'/api/orders/orders/{earlier.pk}/aftersale/',
            {'reason': '礼物待核对', 'client_request_id': 'priority-open-case'}, format='json')
        self.assertEqual(case.data['code'], 0, case.data)
        deficit = self.gap(2000)
        current = earlier.completed_at + timedelta(hours=2)
        with _clock_patch(current):
            self.configure(0, 0, version=1)
            later = self.send('priority-unblocked-gift')
            self.assertFalse(IncomeHold.objects.filter(income_transaction__order=later).exists())
            deficit.refresh_from_db()
            self.assertEqual(deficit.remaining, 400)

    def test_corrupt_due_income_blocks_gift_and_rolls_back_payment(self):
        self.configure(1, 1)
        earlier = self.send('priority-corrupt-earlier')
        deficit = self.gap(2000)
        prior = IncomeHold.objects.get(income_transaction__order=earlier)
        current = prior.release_at + timedelta(minutes=1)
        with _clock_patch(current), transaction.atomic():
            self.configure(0, 0, version=1)
            IncomeHold.objects.filter(pk=prior.pk).update(recovered_amount=prior.amount + 1)
            self.boss_wallet.refresh_from_db()
            before = self.boss_wallet.balance
            result = self.clients[0].post('/api/orders/gifts/send/', {'gift_service_id': self.gift.pk,
                'provider_id': self.account.pk, 'quantity': 1, 'expected_amount': 2000,
                'client_request_id': 'priority-corrupt-later'}, format='json')
            self.assertNotEqual(result.status_code, 200)
            self.boss_wallet.refresh_from_db(); deficit.refresh_from_db()
            self.assertEqual((self.boss_wallet.balance, deficit.remaining), (before, 2000))
            transaction.set_rollback(True)

    def test_unavailable_isolation_proof_rolls_back_gift(self):
        self.configure(0, 0)
        deficit = self.gap(2000)
        self.boss_wallet.refresh_from_db()
        before = (self.boss_wallet.balance, Transaction.objects.count())
        with patch('wallet.refund_priority.require_current_priority_read',
                   side_effect=ValidationError('收益释放顺序暂无法核对')):
            result = self.clients[0].post('/api/orders/gifts/send/', {'gift_service_id': self.gift.pk,
                'provider_id': self.account.pk, 'quantity': 1, 'expected_amount': 2000,
                'client_request_id': 'priority-isolation-failed'}, format='json')
        self.assertEqual(result.status_code, 400)
        self.boss_wallet.refresh_from_db(); deficit.refresh_from_db()
        self.assertEqual((self.boss_wallet.balance, Transaction.objects.count()), before)
        self.assertEqual(deficit.remaining, 2000)

    def test_late_aftersale_without_deficit_keeps_normal_release(self):
        self.configure(1, 1)
        earlier = self.send('no-gap-case-earlier')
        opened = self.clients[0].post(f'/api/orders/orders/{earlier.pk}/aftersale/', {
            'reason': '核对礼物', 'client_request_id': 'no-gap-case-open'}, format='json')
        self.assertEqual(opened.data['code'], 0, opened.data)
        later = self.send('no-gap-case-later')
        first = IncomeHold.objects.get(income_transaction__order=earlier)
        second = IncomeHold.objects.get(income_transaction__order=later)
        staff = make_console_user(['order:view', 'order:settle'])
        account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        admin = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
        current = max(first.release_at, second.release_at) + timedelta(minutes=1)
        with _clock_patch(current):
            resolved = admin.post(f"/api/admin/aftersales/{opened.data['data']['id']}/resolve/",
                                  {'resolution': '已核实并完成'}, format='json')
            self.assertEqual(resolved.data['code'], 0, resolved.data)
            self.assertEqual(release_due_income(now=current), 2)
        first.refresh_from_db(); second.refresh_from_db(); self.wallet.refresh_from_db()
        self.assertEqual((first.released_at, second.released_at, self.wallet.balance), (current, current, 3200))

    def test_unordered_aftersale_closure_stays_pending(self):
        self.configure(1, 1)
        earlier = self.send('uncertain-case-earlier')
        opened = self.clients[0].post(f'/api/orders/orders/{earlier.pk}/aftersale/', {
            'reason': '核对礼物', 'client_request_id': 'uncertain-case-open'}, format='json')
        self.assertEqual(opened.data['code'], 0, opened.data)
        later = self.send('uncertain-case-later')
        first = IncomeHold.objects.get(income_transaction__order=earlier)
        second = IncomeHold.objects.get(income_transaction__order=later)
        deficit = self.gap(2000)
        staff = make_console_user(['order:view', 'order:settle'])
        account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        admin = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
        if connection.vendor == 'mysql':
            lower_target = second.release_at - timedelta(seconds=30)
            from wallet import income_priority_evidence
            orig_observe = income_priority_evidence._observe
            with _clock_patch(lower_target) as control:
                def slow_observe(*args, **kwargs):
                    control.advance(timedelta(seconds=60))
                    return orig_observe(*args, **kwargs)
                with patch('wallet.income_priority_evidence._observe', side_effect=slow_observe):
                    resolved = admin.post(f"/api/admin/aftersales/{opened.data['data']['id']}/resolve/",
                                          {'resolution': '已核实并完成'}, format='json')
            self.assertEqual(resolved.data['code'], 0, resolved.data)
            evidence = IncomeAfterSaleClosureEvidence.objects.filter(case_id=opened.data['data']['id']).first()
            self.assertIsNotNone(evidence)
            self.assertIsNotNone(evidence.upper_at)
            self.assertLess(evidence.lower_at, second.release_at)
            self.assertGreater(evidence.upper_at, second.release_at)
        else:
            resolved = admin.post(f"/api/admin/aftersales/{opened.data['data']['id']}/resolve/",
                                  {'resolution': '已核实并完成'}, format='json')
            self.assertEqual(resolved.data['code'], 0, resolved.data)
        current = max(first.release_at, second.release_at) + timedelta(minutes=5)
        with self.assertLogs('wallet.income', level='WARNING'):
            self.assertEqual(release_due_income(now=current), 0)
        first.refresh_from_db(); second.refresh_from_db(); deficit.refresh_from_db()
        self.assertEqual((first.released_at, second.released_at, deficit.remaining), (None, None, 2000))

    @integration_gates.ordinary_settlement
    @skipUnless(connection.vendor == 'mysql', 'Requires MySQL closure evidence model')
    def test_late_aftersale_closure_does_not_use_freeze_deadline_as_priority(self):
        from orders.tests.factories import make_provider
        from wallet.services import get_wallet
        self.configure(1, 1)
        earlier = self.send('priority-case-earlier')
        opened = self.clients[0].post(f'/api/orders/orders/{earlier.pk}/aftersale/', {
            'reason': '核对礼物', 'client_request_id': 'priority-case-open'}, format='json')
        self.assertEqual(opened.data['code'], 0, opened.data)
        later = self.send('priority-case-later')
        other = make_provider()
        other_account = get_or_create_account_for_legacy_user(other)
        other.escort_profile.account = other_account
        other.escort_profile.save(update_fields=['account'])
        gift = self.clients[0].post('/api/orders/gifts/send/', {'gift_service_id': self.gift.pk,
            'provider_id': other_account.pk, 'quantity': 1, 'expected_amount': 2000,
            'client_request_id': 'priority-other-wallet'}, format='json')
        self.assertEqual(gift.data['code'], 0, gift.data)
        other_order = Order.objects.get(pk=gift.data['data']['id'])
        other_wallet = get_wallet(account=other_account, user=other)
        first_hold = IncomeHold.objects.get(income_transaction__order=earlier)
        second_hold = IncomeHold.objects.get(income_transaction__order=later)
        other_hold = IncomeHold.objects.get(income_transaction__order=other_order)
        deficit = self.gap(2000)
        staff = make_console_user(['order:view', 'order:settle'])
        account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        admin = APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(account)[0])
        current = max(first_hold.release_at, second_hold.release_at, other_hold.release_at) + timedelta(minutes=1)
        with _clock_patch(current - timedelta(seconds=10)):
            resolved = admin.post(f"/api/admin/aftersales/{opened.data['data']['id']}/resolve/",
                                  {'resolution': '已核实并完成'}, format='json')
            self.assertEqual(resolved.data['code'], 0, resolved.data)
            from orders.models import AfterSale
            self.assertEqual(AfterSale.objects.get(pk=opened.data['data']['id']).history[-1].get(
                'gift_income_priority_guard'), 1)
            self.assertEqual(release_due_income(now=current, limit=1), 1)
            first_hold.refresh_from_db(); second_hold.refresh_from_db(); other_hold.refresh_from_db()
            deficit.refresh_from_db(); other_wallet.refresh_from_db()
            self.assertEqual((first_hold.released_at, second_hold.released_at, deficit.remaining), (None, current, 400))
            self.assertEqual((other_hold.released_at, other_wallet.balance), (None, 0))
            self.assertEqual(release_due_income(now=current), 2)
            first_hold.refresh_from_db(); deficit.refresh_from_db(); other_wallet.refresh_from_db()
            self.assertEqual((first_hold.released_at, deficit.remaining, other_wallet.balance), (current, 0, 1600))


@skipUnless('store_b' in settings.DATABASES, 'requires two isolated store databases')
@skipUnless(connection.vendor == 'sqlite', 'Reuses SQLite priority fixture scenarios')
@override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   REQUIRE_RECHARGE_PROOF=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, ALLOWED_HOSTS=['*'])
class RefundIncomePriorityStoresTest(TestCase):
    databases = {'default', 'store_b'} if 'store_b' in settings.DATABASES else {'default'}
    send = test_gift_income_clocks.GiftIncomeClocksTest.send
    configure = test_gift_income_clocks.GiftIncomeClocksTest.configure
    gap = RefundIncomePriorityTest.gap

    def test_priority_is_reconciled_independently_in_both_stores(self):
        for store in (resolve_store(), xinan_store()):
            with self.subTest(store=store.slug), store_context(store):
                RefundIncomePriorityTest.setUp(self)
                RefundIncomePriorityTest.test_due_gift_precedes_later_zero_clock_gift_and_clearance_accepts_queue(self)


@skipUnless(connection.vendor == 'mysql' and os.environ.get('DJANGO_SETTINGS_MODULE') ==
            'config.ordinary_followup_mysql_test_settings', 'requires the disposable MySQL runner')
@override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   REQUIRE_RECHARGE_PROOF=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, ALLOWED_HOSTS=['*'])
class RefundIncomePriorityMySQLTest(TransactionTestCase):
    setUp = RefundIncomePriorityTest.setUp
    send = test_gift_income_clocks.GiftIncomeClocksTest.send
    configure = test_gift_income_clocks.GiftIncomeClocksTest.configure
    gap = RefundIncomePriorityTest.gap

    def test_late_aftersale_does_not_starve_other_wallet(self):
        RefundIncomePriorityTest.test_late_aftersale_closure_does_not_use_freeze_deadline_as_priority(self)

    def test_unordered_aftersale_closure_stays_pending(self):
        RefundIncomePriorityTest.test_unordered_aftersale_closure_stays_pending(self)

    def test_due_release_and_new_zero_clock_gift_race(self):
        self.configure(1, 1)
        earlier = self.send('priority-mysql-earlier')
        deficit = self.gap(2000)
        prior = IncomeHold.objects.get(income_transaction__order=earlier)
        current = prior.release_at + timedelta(minutes=1)
        store, token, gate = resolve_store(), issue_account_tokens(self.accounts[0])[0], Barrier(2)
        with _clock_patch(current):
            self.configure(0, 0, version=1)

            def release():
                close_old_connections()
                try:
                    with store_context(store):
                        gate.wait(timeout=15)
                        return release_due_income(now=current, limit=1)
                finally:
                    close_old_connections()

            def send():
                close_old_connections()
                try:
                    with store_context(store):
                        client = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)
                        gate.wait(timeout=15)
                        return client.post('/api/orders/gifts/send/', {'gift_service_id': self.gift.pk,
                            'provider_id': self.account.pk, 'quantity': 1, 'expected_amount': 2000,
                            'client_request_id': 'priority-mysql-later'}, format='json').data
                finally:
                    close_old_connections()

            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.submit(release), pool.submit(send)
                first.result(timeout=30)
                result = second.result(timeout=30)
            self.assertEqual(result['code'], 0, result)
            later_id = result['data']['id']
            release_due_income(now=current + timedelta(minutes=5))
            deficit.refresh_from_db()
            self.assertEqual(deficit.remaining, 0)
            self.assertEqual(list(RefundDepositIncomeApplication.objects.order_by('pk')
                .values_list('source_transaction__order_id', flat=True)), [earlier.pk, later_id])


@skipUnless(connection.vendor == 'mysql' and 'store_b' in settings.DATABASES
            and os.environ.get('DJANGO_SETTINGS_MODULE') == 'config.ordinary_followup_mysql_test_settings',
            'requires the disposable two-store MySQL runner')
@override_settings(REFUND_DEPOSIT_DEFICIT_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False,
                   REQUIRE_RECHARGE_PROOF=False, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                   CELERY_TASK_ALWAYS_EAGER=False, ALLOWED_HOSTS=['*'])
class RefundIncomePriorityStoresMySQLTest(TransactionTestCase):
    databases = {'default', 'store_b'}
    send = test_gift_income_clocks.GiftIncomeClocksTest.send
    configure = test_gift_income_clocks.GiftIncomeClocksTest.configure
    gap = RefundIncomePriorityTest.gap

    @integration_gates.ordinary_settlement
    def test_late_aftersale_does_not_starve_other_wallet_in_either_store(self):
        for store in (resolve_store(), xinan_store()):
            with self.subTest(store=store.slug), store_context(store):
                RefundIncomePriorityTest.setUp(self)
                RefundIncomePriorityTest.test_late_aftersale_closure_does_not_use_freeze_deadline_as_priority(self)
