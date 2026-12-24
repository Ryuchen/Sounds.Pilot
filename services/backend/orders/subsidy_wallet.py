"""Funding and ledger evidence for direct safety-box subsidy shares."""
from django.conf import settings

from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


def subsidy_postings(order):
    return order.transactions.exclude(tx_type=Transaction.TxType.PAY)


def _direct_subsidy_source(order, share):
    """Identify the original zero payment and funded seat before using a share."""
    from coupons.benefits import used_safety_box
    from .direct_payment_models import DirectPaymentIntent
    from .models import (OrderOriginalShareTransfer, OrderPrestartHandoff, OrderSegmentFinancialCoverage,
                         OrderSegmentFinancialSnapshot, Reservation)
    from .settlement import SettlementError
    from .subsidy_segment_capture import verify_entry_capture

    assignment, subsidy = share.assignment, share.subsidy
    if (order.status not in (order.Status.GRABBED, order.Status.IN_SERVICE, order.Status.COMPLETED)
            or order.payment_status != order.PaymentStatus.PAID
            or order.required_provider_count != 1 or order.amount != 0 or share.retained_amount
            or order.provider_income or order.shop_income or order.inviter_commission
            or subsidy.order_id != order.pk or subsidy.basis != order.original_amount
            or assignment.order_id != order.pk or assignment.released_at
            or not order.provider_account_id or assignment.provider_id != order.provider_id
            or assignment.provider_account_id != order.provider_account_id
            or order.providers.exclude(pk=assignment.pk).exists() or order.refund_records.exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or Reservation.objects.filter(order=order).exists()
            or DirectPaymentIntent.objects.filter(order=order).exists()):
        return None
    if not OrderSegmentFinancialCoverage.objects.filter(attribution__order=order, source='PLATFORM_SUBSIDY').exists():
        return None
    try:
        verify_entry_capture(order, [share])
    except SettlementError:
        return None
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet')[:2])
    if len(payments) != 1:
        return None
    payment = payments[0]
    if (payment.status != Transaction.Status.SUCCESS or payment.amount or payment.balance_before != payment.balance_after
            or payment.wallet.user_id != order.customer_id or payment.wallet.account_id != order.customer_account_id
            or payment.reversal_of_id or payment.reversals.exists()):
        return None
    if not used_safety_box(order, subsidy.coupon_id_snapshot):
        return None
    entry = OrderSegmentFinancialSnapshot.objects.filter(segment__attribution__order=order,
        segment__provider_account_id=assignment.provider_account_id).first()
    return (payment, entry) if entry else None


def _computed_precise_amount(entry):
    from .settlement import compute_provider_income
    return compute_provider_income(convert_coin_units(entry.incoming_basis, LEGACY_COIN_UNITS, COIN_HUNDREDTHS),
        entry.commission_type, entry.commission_rate,
        convert_coin_units(entry.commission_fixed, LEGACY_COIN_UNITS, COIN_HUNDREDTHS))


def record_native_subsidy_entitlement(order, payment):
    """Capture the cent-coin amount in the original buyer debit transaction."""
    from .models import OrderPlatformSubsidyShare, OrderPreciseSubsidyEntitlement
    from .settlement import SettlementError
    from stores.db import transaction
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('安全箱精确应付须与原付款同事务记录')
    shares = list(OrderPlatformSubsidyShare.objects.filter(subsidy__order=order).select_related(
        'subsidy', 'assignment')[:2])
    source = _direct_subsidy_source(order, shares[0]) if len(shares) == 1 else None
    if not source or source[0].pk != payment.pk or payment.coin_units_per_coin != COIN_HUNDREDTHS:
        raise SettlementError('安全箱精确应付缺少原付款或本人入席凭证')
    return OrderPreciseSubsidyEntitlement.objects.create(
        share=shares[0], payment=payment, entry=source[1], amount_hundredths=_computed_precise_amount(source[1]))


def requires_native_subsidy(order, share=None):
    if share is None:
        from .models import OrderPreciseSubsidyEntitlement
        captured = OrderPreciseSubsidyEntitlement.objects.filter(share__subsidy__order=order).exists()
    else:
        captured = getattr(share, 'precise_entitlement', None) is not None
    return captured or order.transactions.filter(
        tx_type=Transaction.TxType.PAY, coin_units_per_coin=COIN_HUNDREDTHS).exists()


def subsidy_amount_hundredths(order, share):
    """Return a proved obligation, keeping old shares in their original unit."""
    source = _direct_subsidy_source(order, share)
    if source is None:
        return None
    payment, entry = source
    captured = getattr(share, 'precise_entitlement', None)
    if payment.coin_units_per_coin == LEGACY_COIN_UNITS:
        return convert_coin_units(share.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if captured is None else None
    expected = _computed_precise_amount(entry)
    if (not captured or captured.payment_id != payment.pk or captured.entry_id != entry.pk
            or captured.amount_hundredths != expected):
        return None
    return expected


def precise_subsidy_income(order, share):
    """Distinguish proved expected income, posted income and missing evidence."""
    unknown = {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': None,
               'posted_income': None, 'posted_at': None}
    if not share.paid_at:
        if (share.income_transaction_id or share.expense_transaction_id or share.assignment.settled_at
                or subsidy_postings(order).exists()):
            return unknown
        return {**unknown, 'expected_income': subsidy_amount_hundredths(order, share)}
    if share.amount:
        pair = verified_subsidy_wallet_pair(share, order=order)
        return ({**unknown, 'expected_income': pair[0].amount, 'posted_income': pair[0].amount,
                 'posted_at': share.paid_at} if pair else unknown)
    if (share.income_transaction_id or share.expense_transaction_id or subsidy_postings(order).exists()
            or share.assignment.settled_at != share.paid_at or subsidy_amount_hundredths(order, share) != 0
            or not _valid_precise_clock_history(order, share)):
        return unknown
    return {**unknown, 'expected_income': 0, 'posted_income': 0, 'posted_at': share.paid_at}


def _valid_precise_clock_history(order, share):
    from .settlement import SettlementError
    from .subsidies import _share_ready, _verify_direct_clock_history
    from wallet.settlement_clocks import require_clock
    try:
        if not _share_ready(order, share.assignment, now=share.paid_at):
            return False
        _verify_direct_clock_history(order, share.subsidy, [share], require_clock())
    except SettlementError:
        return False
    return True


def verified_subsidy_wallet_pair(share, *, order=None, allow_legacy_expense_reversal=False):
    """Return the two postings once their amount, unit and owners agree."""
    income, expense = share.income_transaction, share.expense_transaction
    assignment = share.assignment
    if (not income or not expense or not share.amount or not share.paid_at or not assignment.settled_at
            or assignment.order_id != share.subsidy.order_id or income.order_id != assignment.order_id
            or expense.order_id != assignment.order_id or income.coin_units_per_coin != expense.coin_units_per_coin
            or income.tx_type != Transaction.TxType.INCOME or expense.tx_type != Transaction.TxType.SUBSIDY_EXPENSE
            or income.status != Transaction.Status.SUCCESS or expense.status != Transaction.Status.SUCCESS
            or income.wallet.user_id != assignment.provider_id or income.wallet.account_id != assignment.provider_account_id
            or not expense.wallet.user_id or expense.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or income.balance_after != income.balance_before + income.amount
            or expense.balance_after != expense.balance_before + expense.amount
            or income.reversal_of_id or expense.reversal_of_id or income.reversals.exists()):
        return None
    units = income.coin_units_per_coin
    if (share.payout_coin_units_per_coin or LEGACY_COIN_UNITS) != units:
        return None
    expected = share.amount
    if units == COIN_HUNDREDTHS:
        order = order or share.subsidy.order
        expected = subsidy_amount_hundredths(order, share)
        if (expense.wallet.account_id or assignment.settled_at != share.paid_at
                or expected is None
                or subsidy_postings(order).exclude(pk__in=[income.pk, expense.pk]).exists()
                or not _valid_precise_clock_history(order, share)):
            return None
    if income.amount != expected or expense.amount != -expected:
        return None
    if (units == COIN_HUNDREDTHS or not allow_legacy_expense_reversal) and expense.reversals.exists():
        return None
    return income, expense
