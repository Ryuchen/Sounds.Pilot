from unittest.mock import patch

from django.test import TestCase

from club_accounts.services import get_or_create_account_for_legacy_user
from orders.services import _credit_wallet
from orders.tests.factories import make_order, make_user
from stores.db import transaction
from wallet.models import Transaction


class CreditCommitLogTest(TestCase):
    def test_deferred_money_log_is_written_only_for_committed_credit(self):
        user = make_user()
        account = get_or_create_account_for_legacy_user(user)
        order = make_order(user)
        args = dict(order=order, amount=100, tx_type=Transaction.TxType.INCOME,
                    remark='隔离测试入账', event='test.credit', trace_id='test-trace',
                    user_id=user.pk, account_id=account.pk)
        with patch('orders.services.log_money_event') as log:
            with self.captureOnCommitCallbacks(execute=True):
                try:
                    with transaction.atomic():
                        _credit_wallet(**args)
                        raise RuntimeError('回滚测试')
                except RuntimeError:
                    pass
                self.assertFalse(Transaction.objects.filter(order=order, tx_type='INCOME').exists())
                with transaction.atomic():
                    credit = _credit_wallet(**args)
                log.assert_not_called()
            log.assert_called_once()
            self.assertEqual(log.call_args.args, ('test.credit',))
            self.assertEqual(log.call_args.kwargs['amount'], 100)
            self.assertEqual(Transaction.objects.get(order=order, tx_type='INCOME').pk, credit.pk)

    def test_bad_amount_inactive_wallet_and_overflow_leave_no_entry(self):
        from orders.settlement import SettlementError
        from wallet.money import coin_amount_limit
        from wallet.services import get_wallet

        user = make_user()
        account = get_or_create_account_for_legacy_user(user)
        order = make_order(user)
        wallet = get_wallet(user=user, account=account)
        for active, balance, amount in ((True, 0, -1), (True, 0, 1.5), (False, 0, 1),
                                        (True, coin_amount_limit(wallet.coin_units_per_coin), 1)):
            with self.subTest(active=active, balance=balance, amount=amount):
                wallet.balance, wallet.is_active = balance, active
                wallet.save(update_fields=['balance', 'is_active'])
                with self.assertRaises(SettlementError):
                    _credit_wallet(order=order, amount=amount, tx_type='INCOME', user_id=user.pk,
                                   account_id=account.pk, remark='不可入账', event='test.credit', trace_id=None)
                wallet.refresh_from_db()
                self.assertEqual(wallet.balance, balance)
                self.assertFalse(order.transactions.exists())

    def test_reversal_is_bound_to_original_order_wallet_and_remaining_credit(self):
        from orders.refunds import RefundError, reverse_order_entry_locked
        from wallet.services import get_wallet

        user = make_user()
        order, other = make_order(user), make_order(user)
        credit = _credit_wallet(order=order, amount=100, tx_type='SHOP_INCOME', platform=True,
                                remark='门店收入', event='test.credit', trace_id=None)
        wallet = credit.wallet
        args = dict(source='COMMISSION', remark='门店冲回')
        reverse_order_entry_locked(order, credit, wallet, -40, **args)
        for target, owner, amount in ((other, wallet, -1), (order, get_wallet(user=user), -1),
                                      (order, wallet, 1), (order, wallet, -61)):
            with self.assertRaises(RefundError):
                reverse_order_entry_locked(target, credit, owner, amount, **args)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance, credit.balance_after - 40)
        self.assertEqual(list(credit.reversals.values_list('amount', flat=True)), [-40])
