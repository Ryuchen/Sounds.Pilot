"""多人分账守恒和钱包账号归属。完单与实际入账由 test_order_split 按真实流程验证。"""

from django.contrib.auth import get_user_model

from rest_framework.test import APITestCase

from club_accounts.models import ClubAccount, LegacyAccountMap
from orders.settlement import (
    ProviderShare,
    SettlementError,
    aggregate_order_split,
    assert_order_conserved,
    build_provider_shares,
    split_settlement_bases,
)
from orders.tests.factories import make_user
from wallet.models import Wallet
from wallet.services import WalletAddressingError, get_wallet

User = get_user_model()


class P0DoubleProviderSplitTest(APITestCase):
    def test_double_provider_equal_base_different_rate_conserved(self):
        shares = build_provider_shares(1000, [{'commission_rate': 20}, {'commission_rate': 30}])
        self.assertEqual([(s.settlement_base, s.provider_income) for s in shares], [(500, 400), (500, 350)])
        split = aggregate_order_split(1000, shares)
        self.assertEqual((split.provider_income, split.inviter_commission, split.shop_income), (750, 0, 250))
        self.assertEqual(split.provider_income + split.inviter_commission + split.shop_income, 1000)

    def test_three_provider_base_sum_equals_amount(self):
        self.assertEqual(split_settlement_bases(1000, 3), [334, 333, 333])
        for amount in (1, 7, 999, 1000, 100000):
            self.assertEqual(sum(split_settlement_bases(amount, 3)), amount)

    def test_aggregate_rejects_cross_row_overflow(self):
        bad = [ProviderShare(settlement_base=1000, commission_type='PERCENT', commission_rate=0,
                             commission_fixed=0, provider_income=1000) for _ in range(2)]
        with self.assertRaises(SettlementError):
            aggregate_order_split(1000, bad)
        with self.assertRaises(SettlementError):
            assert_order_conserved(1000, [1000, 1000], 0, 0)
        self.assertEqual(assert_order_conserved(1000, [800, 200], 0, 0), 1000)


class P0WalletAddressingTest(APITestCase):
    def test_get_wallet_backfills_account_dimension(self):
        # 用户先于映射创建 → 钱包 account 维度为 NULL；
        # 之后补齐 LegacyAccountMap，用 user 维度访问应自动回填 account 维度，不报 500。
        user = make_user(role=User.Role.PROVIDER)
        wallet = get_wallet(user_id=user.pk)  # 仅 user 维度建出
        self.assertIsNotNone(wallet)
        self.assertIsNone(wallet.account_id)

        account = ClubAccount.objects.create_account(
            username='p0-acct-backfill',
            password='pass1234',
            account_type=ClubAccount.AccountType.PROVIDER,
        )
        LegacyAccountMap.objects.create(legacy_user_id=user.pk, account=account)

        reloaded = get_wallet(user_id=user.pk)  # 再次访问，应回填 account
        self.assertEqual(reloaded.pk, wallet.pk)
        self.assertEqual(reloaded.account_id, account.pk)
        with self.assertNumQueries(1):
            self.assertEqual(get_wallet(account_id=account.pk, user_id=user.pk, for_update=True).pk, wallet.pk)

    def test_get_wallet_conflict_raises(self):
        # 脏数据：同一 user↔account 映射下，account 维度与 user 维度指向了
        # 不同的钱包行。寻址必须显式抛错，绝不静默合并/丢失资金。
        user1 = make_user(role=User.Role.PROVIDER)
        user2 = make_user(role=User.Role.PROVIDER)
        wallet1 = get_wallet(user_id=user1.pk)  # user1 → wallet1
        wallet2 = get_wallet(user_id=user2.pk)  # user2 → wallet2

        account = ClubAccount.objects.create_account(
            username='p0-acct-conflict',
            password='pass1234',
            account_type=ClubAccount.AccountType.PROVIDER,
        )
        # 映射声明 account ↔ user1，但脏数据里 account 维度指向了 wallet2(user2)
        LegacyAccountMap.objects.create(legacy_user_id=user1.pk, account=account)
        Wallet.objects.filter(pk=wallet2.pk).update(account_id=account.pk)

        with self.assertRaises(WalletAddressingError):
            get_wallet(user_id=user1.pk)

    def test_get_wallet_create_false_returns_none(self):
        # create=False 时查不到就返回 None，绝不偷偷建钱包
        self.assertIsNone(get_wallet(user_id=999999999, create=False))
