"""后台钱包状态、提现收款方式与流水昵称筛选通过真实权限、接口和数据库验证。"""
from django.test import override_settings
from rest_framework.test import APITestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from club_accounts.tokens import issue_account_tokens
from orders.tests.factories import make_console_user, make_provider, make_user
from wallet.models import Transaction, Wallet, WithdrawRequest


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class WalletListStatusFilterTest(APITestCase):
    def setUp(self):
        staff = make_console_user(['wallet:view', 'transaction:view', 'withdraw:view'])
        account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        token, _ = issue_account_tokens(account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        self.active = self.wallet_for(make_user(username='qa_active_wallet', nickname='在用客户'))
        self.disabled = self.wallet_for(make_user(username='qa_disabled_wallet', nickname='停用客户'))
        self.disabled.is_active = False
        self.disabled.save(update_fields=['is_active'])

    def wallet_for(self, user):
        account = get_or_create_account_for_legacy_user(user)
        wallet, _ = Wallet.objects.get_or_create(user=user)
        wallet.account = account
        wallet.save(update_fields=['account'])
        return wallet

    def ids(self, **filters):
        response = self.client.get('/api/admin/wallets/', filters)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return {row['id'] for row in response.data['data']['list']}

    def test_account_status_filter_follows_frontend_values(self):
        self.assertEqual(self.ids(), {self.active.id, self.disabled.id})
        self.assertEqual(self.ids(is_active=''), {self.active.id, self.disabled.id})
        self.assertEqual(self.ids(is_active='1'), {self.active.id})
        self.assertEqual(self.ids(is_active='0'), {self.disabled.id})

    def test_account_status_combines_with_other_filters(self):
        self.assertEqual(self.ids(is_active='1', keyword='qa_disabled'), set())
        self.assertEqual(self.ids(is_active='0', keyword='qa_disabled'), {self.disabled.id})
        self.assertEqual(self.ids(is_active='1', account_type='PROVIDER'), set())

    def test_unknown_account_status_is_rejected(self):
        response = self.client.get('/api/admin/wallets/', {'is_active': '2'})
        self.assertEqual(response.status_code, 400, response.data)
        self.assertNotEqual(response.data.get('code'), 0, response.data)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class WithdrawalPayeeMethodFilterTest(APITestCase):
    def setUp(self):
        staff = make_console_user(['withdraw:view'])
        account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        token, _ = issue_account_tokens(account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        self.provider = make_provider()
        self.provider.username = 'qa_payee_provider'
        self.provider.save(update_fields=['username'])
        self.provider_account = get_or_create_account_for_legacy_user(self.provider)
        self.rows = {
            method: self.request_for(method)
            for method in (WithdrawRequest.PayeeMethod.WECHAT, WithdrawRequest.PayeeMethod.ALIPAY,
                           WithdrawRequest.PayeeMethod.BANK)
        }

    def request_for(self, method, status=WithdrawRequest.Status.PENDING):
        return WithdrawRequest.objects.create(
            user=self.provider,
            account=self.provider_account,
            amount=1000,
            actual_amount=1000,
            payee_method=method,
            payee_account=f'account-{method.lower()}',
            payee_name='收款人',
            status=status,
        )

    def ids(self, **filters):
        response = self.client.get('/api/admin/withdrawals/', filters)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return {row['id'] for row in response.data['data']['list']}

    def test_payee_method_filters_the_list(self):
        self.assertEqual(self.ids(), {row.id for row in self.rows.values()})
        self.assertEqual(self.ids(payee_method=''), {row.id for row in self.rows.values()})
        self.assertEqual(self.ids(payee_method='ALIPAY'), {self.rows[WithdrawRequest.PayeeMethod.ALIPAY].id})
        self.assertEqual(self.ids(payee_method=' alipay '), {self.rows[WithdrawRequest.PayeeMethod.ALIPAY].id})
        self.assertEqual(self.ids(payee_method='WECHAT'), {self.rows[WithdrawRequest.PayeeMethod.WECHAT].id})
        self.assertEqual(self.ids(payee_method='BANK'), {self.rows[WithdrawRequest.PayeeMethod.BANK].id})

    def test_payee_method_combines_with_other_filters(self):
        rejected = self.request_for(WithdrawRequest.PayeeMethod.ALIPAY, WithdrawRequest.Status.REJECTED)
        self.assertEqual(self.ids(payee_method='ALIPAY', status='REJECTED'), {rejected.id})
        self.assertEqual(self.ids(payee_method='WECHAT', status='REJECTED'), set())
        self.assertEqual(
            self.ids(payee_method='ALIPAY', payee_account='account-alipay'),
            {self.rows[WithdrawRequest.PayeeMethod.ALIPAY].id, rejected.id},
        )

    def test_unknown_payee_method_is_rejected(self):
        response = self.client.get('/api/admin/withdrawals/', {'payee_method': 'CASH'})
        self.assertEqual(response.status_code, 400, response.data)
        self.assertNotEqual(response.data.get('code'), 0, response.data)


@override_settings(LEGACY_FORCE_AUTH_COMPAT=False)
class TransactionKeywordNicknameTest(APITestCase):
    def setUp(self):
        staff = make_console_user(['transaction:view'])
        account = get_or_create_account_for_legacy_user(staff)
        staff.admin_membership.account = account
        staff.admin_membership.save(update_fields=['account'])
        token, _ = issue_account_tokens(account)
        self.client.credentials(HTTP_AUTHORIZATION='Bearer ' + token)
        self.boss = make_user(username='qa_tx_boss', nickname='流水昵称甲')
        self.other = make_user(username='qa_tx_other', nickname='流水昵称乙')
        self.boss_wallet = self.wallet_for(self.boss)
        self.other_wallet = self.wallet_for(self.other)
        self.boss_tx = self.tx_for(self.boss_wallet, 'TX-FILTER-BOSS')
        self.other_tx = self.tx_for(self.other_wallet, 'TX-FILTER-OTHER')
        self.legacy_user = make_user(username='qa_tx_legacy', nickname='历史昵称丙')
        self.legacy_wallet, _ = Wallet.objects.get_or_create(user=self.legacy_user)
        self.legacy_wallet.account = None
        self.legacy_wallet.save(update_fields=['account'])
        self.legacy_tx = self.tx_for(self.legacy_wallet, 'TX-FILTER-LEGACY')

    def wallet_for(self, user):
        account = get_or_create_account_for_legacy_user(user)
        wallet, _ = Wallet.objects.get_or_create(user=user)
        wallet.account = account
        wallet.save(update_fields=['account'])
        return wallet

    def tx_for(self, wallet, tx_no):
        return Transaction.objects.create(
            wallet=wallet, tx_no=tx_no, tx_type=Transaction.TxType.TOPUP,
            amount=1000, balance_before=0, balance_after=1000,
            coin_units_per_coin=wallet.coin_units_per_coin,
        )

    def ids(self, **filters):
        response = self.client.get('/api/admin/transactions/', filters)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['code'], 0, response.data)
        return {row['id'] for row in response.data['data']['list']}

    def test_keyword_matches_nickname_username_and_tx_no(self):
        self.assertEqual(self.ids(keyword='流水昵称甲'), {self.boss_tx.id})
        self.assertEqual(self.ids(keyword='qa_tx_boss'), {self.boss_tx.id})
        self.assertEqual(self.ids(keyword='TX-FILTER-BOSS'), {self.boss_tx.id})
        self.assertEqual(self.ids(keyword='TX-FILTER-'), {self.boss_tx.id, self.other_tx.id, self.legacy_tx.id})

    def test_keyword_matches_legacy_wallet_nickname_without_account(self):
        self.assertEqual(self.ids(keyword='历史昵称丙'), {self.legacy_tx.id})
        self.assertEqual(self.ids(keyword='qa_tx_legacy'), {self.legacy_tx.id})
        # 有账户的钱包不再回落到历史用户昵称，避免串到旧资料。
        self.boss.nickname = '历史昵称丙'
        self.boss.save(update_fields=['nickname'])
        self.assertEqual(self.ids(keyword='历史昵称丙'), {self.legacy_tx.id})

    def test_keyword_stays_inside_the_requested_wallet(self):
        self.assertEqual(self.ids(wallet_id=str(self.boss_wallet.id), keyword='流水昵称甲'), {self.boss_tx.id})
        self.assertEqual(self.ids(wallet_id=str(self.boss_wallet.id), keyword='流水昵称乙'), set())
        self.assertEqual(self.ids(wallet_id=str(self.other_wallet.id), keyword='流水昵称乙'), {self.other_tx.id})
