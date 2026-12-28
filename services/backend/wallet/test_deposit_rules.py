from datetime import timedelta
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
from orders.tests.factories import make_provider, make_console_user
from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from console.models import AdminMembership
from wallet.club_rules import DEPOSIT_PERCENT_KEY, deposit_rules
from wallet.income import hold_provider_income, release_due_income as _release_due_income
from wallet.models import Transaction, IncomeHold, SystemConfig, get_platform_wallet
from wallet.settlement_clocks import trusted_test_clock


def release_due_income(*, now, limit=500):
    return _release_due_income(now=trusted_test_clock(now), limit=limit)


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class DepositRatioTests(APITestCase):
    def setUp(self):
        SystemConfig.objects.create(key='club_income_rules_enabled', value='1')
        self.user = make_provider(deposit_mode='EARNINGS', deposit_paid=0)
        self.profile = self.user.escort_profile
        self.profile.account = get_or_create_account_for_legacy_user(self.user)
        self.profile.save(update_fields=['account'])
        self.wallet = self.user.wallet
        self.wallet.balance = 0
        self.wallet.save(update_fields=['balance'])

    def hold(self, amount):
        with transaction.atomic():
            self.wallet.refresh_from_db()
            before = self.wallet.balance
            self.wallet.balance += amount
            self.wallet.save(update_fields=['balance'])
            income = Transaction.objects.create(wallet=self.wallet, amount=amount, tx_type='INCOME',
                balance_before=before, balance_after=self.wallet.balance)
            self.profile.refresh_from_db()
            return hold_provider_income(income, profile=self.profile, hold_hours=72)

    def admin(self, perms):
        user = make_console_user(perms=perms)
        account = get_or_create_account_for_legacy_user(user)
        AdminMembership.objects.filter(user=user).update(account=account)
        token, _ = issue_account_tokens(account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer '+token)

    def test_default_double_target_and_six_four_split_conserve_every_cent(self):
        self.assertEqual(deposit_rules()['earnings_target'], 2 * deposit_rules()['cash_target'])
        hold = self.hold(10001)
        self.assertEqual((hold.deposit_amount, hold.amount),(6000,4001))
        self.wallet.refresh_from_db(); self.profile.refresh_from_db()
        self.assertEqual((self.wallet.balance,self.wallet.frozen_amount,self.profile.deposit_paid),(0,4001,6000))
        self.assertEqual(get_platform_wallet().balance,6000)

    def test_configuration_affects_future_income_preserves_existing_holds(self):
        self.admin(['deposit_rule:view','deposit_rule:edit'])
        old = self.hold(10000)
        response = self.client.put('/api/admin/config/deposit-rules',{'deposit_percent':25},format='json')
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data['data']['settlement_percent'],75)
        new = self.hold(10000); old.refresh_from_db()
        self.assertEqual((old.deposit_amount,old.amount,new.deposit_amount,new.amount),(6000,4000,2500,7500))
        release_due_income(now=timezone.now()+timedelta(hours=73))
        self.wallet.refresh_from_db()
        self.assertEqual((self.wallet.balance,self.wallet.frozen_amount),(11500,0))

    def test_remaining_deposit_cap_and_completed_target_route_all_income_to_settlement(self):
        self.profile.deposit_paid = 79950
        self.profile.deposit_business_cycle = self.profile.account.business_cycle
        self.profile.save(update_fields=['deposit_paid', 'deposit_business_cycle'])
        first = self.hold(1000)
        self.assertEqual((first.deposit_amount,first.amount),(50,950))
        second = self.hold(1000)
        self.assertEqual((second.deposit_amount,second.amount),(0,1000))
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.deposit_paid,80000)

    def test_zero_and_full_percent_edges_and_cash_mode_do_not_lose_money(self):
        SystemConfig.objects.create(key=DEPOSIT_PERCENT_KEY,value='0')
        hold = self.hold(10000)
        self.assertEqual((hold.deposit_amount,hold.amount),(0,10000))
        SystemConfig.objects.filter(key=DEPOSIT_PERCENT_KEY).update(value='100')
        self.assertIsNone(self.hold(10000))
        self.assertEqual(IncomeHold.objects.count(),1)
        self.profile.deposit_mode='CASH'
        self.profile.save(update_fields=['deposit_mode'])
        hold=self.hold(10000)
        self.assertEqual((hold.deposit_amount,hold.amount),(0,10000))
        self.wallet.refresh_from_db();self.profile.refresh_from_db()
        self.assertEqual((self.wallet.balance,self.wallet.frozen_amount,self.profile.deposit_paid),(0,20000,10000))

    def test_config_permissions_and_invalid_values(self):
        url='/api/admin/config/deposit-rules'
        self.assertIn(self.client.get(url).status_code,(401,403))
        self.admin(['deposit_rule:view'])
        self.assertEqual(self.client.get(url).status_code,200)
        self.assertEqual(self.client.put(url,{'deposit_percent':10},format='json').status_code,403)
        self.admin(['deposit_rule:edit'])
        for value in [-1,101,'invalid',25.5,None]:
            self.assertEqual(self.client.put(url,{'deposit_percent':value},format='json').status_code,400)
        self.assertFalse(SystemConfig.objects.filter(key=DEPOSIT_PERCENT_KEY).exists())

    def test_conditional_update_rejects_stale_value_and_preserves_new_setting(self):
        self.admin(['deposit_rule:view', 'deposit_rule:edit'])
        url = '/api/admin/config/deposit-rules'
        initial = self.client.get(url).data['data']
        self.assertTrue(initial['conditional_write_supported'])
        self.assertEqual(initial['deposit_percent'], 60)
        self.assertEqual(self.client.put(url, {'deposit_percent': 25, 'expected_deposit_percent': 60}, format='json').status_code, 200)
        stale = self.client.put(url, {'deposit_percent': 80, 'expected_deposit_percent': 60}, format='json')
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(deposit_rules()['deposit_percent'], 25)
        self.assertEqual(self.client.put(url, {'deposit_percent': 0, 'expected_deposit_percent': 25}, format='json').status_code, 200)
        self.assertEqual(deposit_rules()['deposit_percent'], 0)

    def test_conditional_update_handles_invalid_legacy_value_using_effective_default(self):
        SystemConfig.objects.create(key=DEPOSIT_PERCENT_KEY, value='invalid')
        self.admin(['deposit_rule:view', 'deposit_rule:edit'])
        response = self.client.put('/api/admin/config/deposit-rules', {'deposit_percent': 80, 'expected_deposit_percent': 60}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(deposit_rules()['deposit_percent'], 80)

    def test_zero_hold_hours_does_not_deduct_deposit(self):
        with transaction.atomic():
            self.wallet.balance = 10000
            self.wallet.save(update_fields=['balance'])
            income = Transaction.objects.create(wallet=self.wallet, amount=10000, tx_type='INCOME', balance_before=0, balance_after=10000)
            self.assertIsNone(hold_provider_income(income, profile=self.profile, hold_hours=0))
        self.wallet.refresh_from_db(); self.profile.refresh_from_db()
        self.assertEqual((self.wallet.balance, self.wallet.frozen_amount, self.profile.deposit_paid), (10000, 0, 0))

    def test_public_rules_and_corrupt_config_fall_back_safely(self):
        SystemConfig.objects.create(key=DEPOSIT_PERCENT_KEY,value='not-a-ratio')
        response=self.client.get('/api/provider-registration/rules/')
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.data['data']['deposit_percent'],60)
        self.assertFalse(any('secret' in key for key in response.data['data']))

    @override_settings(WALLET_HUNDREDTHS_API_ENABLED=True)
    def test_store_settings_and_public_rules_share_the_new_book_unit(self):
        from wallet.club_rules import deposit_target
        from wallet.models import WALLET_COIN_UNITS_KEY

        self.admin(['deposit_rule:view', 'deposit_rule:edit'])
        initial = self.client.get('/api/admin/config/deposit-rules').data['data']
        SystemConfig.objects.update_or_create(key=WALLET_COIN_UNITS_KEY, defaults={'value': '100'})
        path = '/api/admin/config/deposit-targets'
        payload = {'cash_target': 400010, 'earnings_target': 800020, 'expected_version': initial['version'],
                   'coin_units_per_coin': 100}
        invalid = self.client.put(path, {**payload, 'earnings_target': 800021}, format='json')
        self.assertEqual(invalid.status_code, 400, invalid.data)
        saved = self.client.put(path, payload, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual((saved.data['data']['cash_target'], saved.data['data']['earnings_target']), (400010, 800020))
        current = self.client.get('/api/provider-registration/rules/').data['data']
        self.assertEqual((current['cash_target'], current['earnings_target'], current['coin_units_per_coin']),
                         (400010, 800020, 100))
        self.assertEqual((deposit_target('CASH'), deposit_target('EARNINGS')), (40001, 80002))
