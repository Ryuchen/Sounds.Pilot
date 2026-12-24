"""Read the exact committed wallet split of a gift without changing its receipt."""
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.conf import settings
from django.db.models import Exists, OuterRef, Prefetch, Q

from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .gift_refund_deposit import CASH_DEPOSIT, GiftRefundDeposit, read as read_deposit
from .gift_refund_rounding import ROUNDING, STORE_REMARK, GiftRefundRounding, read as read_rounding
from .settlement import compute_split

GIFT_REFUND_CUTOVER = 'gift_refund_cutover'

if TYPE_CHECKING:
    from engagement.models import OrderPointAllocation
    from .models import OrderRefund, ReferralRefundFunding


@dataclass(frozen=True)
class GiftRecovery:
    refund: 'OrderRefund'
    provider_amount: int
    shop_amount: int
    direct_evidence: dict | None = None
    referral_funding: 'ReferralRefundFunding | None' = None


@dataclass(frozen=True)
class GiftWalletEvidence:
    payment: Transaction
    income: Transaction
    shop: Transaction | None
    sources: tuple['OrderPointAllocation', ...]
    recoveries: tuple[GiftRecovery, ...] = ()
    referral: tuple[Transaction, ...] = ()
    rounding: GiftRefundRounding | None = None
    deposit: GiftRefundDeposit | None = None
    immediate_legacy: bool = False

    @property
    def provider_net(self):
        return self.income.amount - sum(row.provider_amount for row in self.recoveries)

    @property
    def shop_net(self):
        return (self.shop.amount if self.shop else 0) - sum(row.shop_amount for row in self.recoveries)


def gift_wallet_units(order):
    snapshot = order.gift_points_snapshot
    return snapshot.get('coin_units_per_coin', LEGACY_COIN_UNITS) if isinstance(snapshot, dict) else LEGACY_COIN_UNITS


def legacy_immediate_referral_gift(order):
    return (order.is_gift_snapshot and gift_wallet_units(order) == LEGACY_COIN_UNITS
            and order.inviter_commission > 0 and order.gift_freeze_hours in (None, 0))


def legacy_immediate_gift(order):
    return legacy_immediate_referral_gift(order) or (
        order.is_gift_snapshot and gift_wallet_units(order) == LEGACY_COIN_UNITS
        and order.gift_provider_business_cycle is None
        and order.gift_aftersale_hours is None and order.gift_freeze_hours is None
        and not order.inviter_commission and not order.inviter_account_id and not order.inviter_id)


def gift_recipient_cycle(order):
    if order.gift_provider_business_cycle:
        return order.gift_provider_business_cycle
    if legacy_immediate_gift(order) and order.completed_at and order.provider_account_id:
        from club_accounts.models import ClubAccount
        if ClubAccount.objects.filter(pk=order.provider_account_id, account_type=ClubAccount.AccountType.PROVIDER,
                                      business_cycle=1, created_at__lte=order.completed_at).exists():
            return 1
    return None


def gift_has_precise_flow():
    from .models import OrderRefund
    return (Exists(Transaction.objects.filter(order_id=OuterRef('pk'), coin_units_per_coin=COIN_HUNDREDTHS,
        tx_type__in=[Transaction.TxType.GIFT, Transaction.TxType.SHOP_INCOME, Transaction.TxType.REFUND,
                     Transaction.TxType.EARNINGS_FREEZE]))
        | Exists(OrderRefund.objects.filter(order_id=OuterRef('pk'), benefit_effects__has_key=GIFT_REFUND_CUTOVER)))


def gift_uses_precise_wallet(order):
    snapshot = order.gift_points_snapshot
    if isinstance(snapshot, dict) and snapshot.get('coin_units_per_coin', LEGACY_COIN_UNITS) != LEGACY_COIN_UNITS:
        return True
    flows = getattr(order, '_gift_wallet_flows', None)
    if flows is not None:
        return any(row.coin_units_per_coin == COIN_HUNDREDTHS and row.tx_type in ('GIFT', 'SHOP_INCOME')
                   and not row.reversal_of_id
                   and not (row.tx_type == 'SHOP_INCOME' and row.remark.startswith(STORE_REMARK)) for row in flows)
    return order.transactions.filter(tx_type__in=[Transaction.TxType.GIFT, Transaction.TxType.SHOP_INCOME],
                                     coin_units_per_coin=COIN_HUNDREDTHS, reversal_of__isnull=True).exclude(
                                         tx_type=Transaction.TxType.SHOP_INCOME, remark__startswith=STORE_REMARK).exists()


def gift_uses_exact_refund_evidence(order):
    if gift_uses_precise_wallet(order):
        return True
    return (order.refund_records.filter(benefit_effects__has_key=GIFT_REFUND_CUTOVER).exists()
            or order.transactions.filter(coin_units_per_coin=COIN_HUNDREDTHS)
                .filter(Q(tx_type=Transaction.TxType.REFUND) | Q(reversal_of__isnull=False)).exists())


def gift_refund_uses_hundredths(order):
    if gift_uses_exact_refund_evidence(order):
        return True
    if not (settings.WALLET_HUNDREDTHS_API_ENABLED and settings.WALLET_BOOK_WRITE_GATE_ENABLED):
        return False
    from wallet.models import new_wallet_coin_units
    from .refunds import RefundError
    try:
        return new_wallet_coin_units() == COIN_HUNDREDTHS
    except ValueError as exc:
        raise RefundError('本店礼物退款记账单位待核对', code='REFUND_LEDGER_INCOMPLETE') from exc


def gift_source_evidence(sources):
    return [[row.pk, row.lot_id, row.lot.account_id, row.lot.source_key, row.lot.kind, row.amount, row.source_gift_amount]
            for row in sorted(sources, key=lambda row: row.pk)]


def with_gift_ledger_evidence(orders):
    """Fetch source and journal proof in chunks when verifying a history list."""
    from engagement.models import OrderPointAllocation
    from .models import OrderRefund
    return orders.annotate(gift_has_refund=Exists(OrderRefund.objects.filter(order_id=OuterRef('pk')))).prefetch_related(
        Prefetch('transactions', queryset=_gift_flows(Transaction.objects.all()), to_attr='_gift_wallet_flows'),
        Prefetch('point_allocations', queryset=OrderPointAllocation.objects.select_related('lot'), to_attr='_gift_wallet_sources'),
        Prefetch('refund_records', queryset=OrderRefund.objects.select_related('customer_transaction'), to_attr='_gift_wallet_refunds'),
    )


def _gift_flows(transactions):
    return transactions.filter(Q(tx_type__in=[
        Transaction.TxType.GIFT, Transaction.TxType.SHOP_INCOME, Transaction.TxType.REFUND, Transaction.TxType.INCOME,
        Transaction.TxType.EARNINGS_RELEASE, Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME,
    ]) | Q(reversal_of__isnull=False)).select_related('wallet__user').annotate(
        gift_reversed=Exists(Transaction.objects.filter(reversal_of_id=OuterRef('pk')))).order_by('pk')


def precise_gift_posting(order, *, draft_refund_id=None, posted_refunds=(), allow_legacy=False):
    """Verify the original payment and split in the gift's recorded unit."""
    from .refund_math import proportional_targets

    units = gift_wallet_units(order)
    immediate = allow_legacy and legacy_immediate_gift(order)
    refunded = sum(row.amount for row in posted_refunds)
    if not 0 <= refunded <= order.amount:
        return None
    expected_status = ((order.Status.CANCELLED, order.PaymentStatus.REFUNDED) if refunded == order.amount
                       else (order.Status.COMPLETED, order.PaymentStatus.PARTIALLY_REFUNDED if refunded
                             else order.PaymentStatus.PAID))
    permitted_units = (LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if allow_legacy else (COIN_HUNDREDTHS,)
    if (type(units) is not int or units not in permitted_units or not order.is_gift_snapshot or order.amount <= 0
            or order.amount != order.original_amount or (not (immediate and order.unit_price_snapshot is None)
                and (type(order.unit_price_snapshot) is not int or order.amount != order.unit_price_snapshot * order.game_rounds))
            or (order.status, order.payment_status) != expected_status
            or not order.customer_account_id or not order.provider_account_id
            or (not immediate and (not order.gift_provider_business_cycle or order.inviter_commission
                or any(type(hours) is not int or hours < 0 for hours in (order.gift_aftersale_hours, order.gift_freeze_hours))))
            or not order.completed_at or order.settled_at != order.completed_at):
        return None
    if not posted_refunds:
        has_refund = (order.gift_has_refund if hasattr(order, 'gift_has_refund') and not draft_refund_id
                      else order.refund_records.exclude(pk=draft_refund_id).exists())
        if has_refund:
            return None
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
    flows = getattr(order, '_gift_wallet_flows', None)
    if flows is None:
        flows = list(_gift_flows(order.transactions.all()))
    rounding = None
    deposit = None
    referral = []
    if immediate:
        from .referral_evidence import ReferralEvidenceError, paid_referral_credits
        allowed_deposits = ()
        if posted_refunds:
            refund = posted_refunds[-1]
            effects = refund.benefit_effects
            cutover = effects.get(GIFT_REFUND_CUTOVER) if isinstance(effects, dict) else None
            if isinstance(cutover, dict) and ROUNDING in cutover:
                rounding = read_rounding(order, refund, cutover[ROUNDING])
                if rounding is None:
                    return None
                flows = [row for row in flows if row.pk not in (rounding.debit.pk, rounding.credit.pk)]
            if isinstance(cutover, dict) and CASH_DEPOSIT in cutover:
                deposit = read_deposit(order, refund, cutover[CASH_DEPOSIT])
                if not deposit:
                    return None
                allowed_deposits = (deposit.store_debit.pk, deposit.credit.pk)
                flows = [row for row in flows if row.pk not in allowed_deposits]
        if order.transactions.filter(status=Transaction.Status.SUCCESS).exclude(tx_type__in=[
            Transaction.TxType.GIFT, Transaction.TxType.SHOP_INCOME, Transaction.TxType.REFUND, Transaction.TxType.INCOME,
        ]).exclude(pk__in=allowed_deposits).exists():
            return None
        try:
            referral = paid_referral_credits(order, [row for row in flows if row.status == Transaction.Status.SUCCESS
                and not row.reversal_of_id and row.amount > 0], expected_amount=order.inviter_commission)
        except ReferralEvidenceError:
            return None
        if order.inviter_commission and (not order.inviter_account_id or len(referral) != 1
                or any(not _matches(row, Transaction.TxType.INCOME, order.inviter_commission,
                    order.inviter_account_id, order.inviter_id, LEGACY_COIN_UNITS)
                    or row.remark != f'礼物推荐分佣：{order.order_no}' for row in referral)):
            return None
    from .models import RefundRecoveryLine
    recovered = dict(RefundRecoveryLine.objects.filter(refund__in=posted_refunds)
                     .values_list('reversal_transaction_id', 'original_transaction_id')) if posted_refunds else {}
    receipt_ids = {row.customer_transaction_id for row in posted_refunds}
    if any(row.status == Transaction.Status.SUCCESS and (
            (row.reversal_of_id and row.pk not in recovered) or (row.tx_type == Transaction.TxType.INCOME and row not in referral)
            or (row.tx_type == Transaction.TxType.REFUND and row.pk not in receipt_ids)) for row in flows):
        return None
    sources = getattr(order, '_gift_wallet_sources', None)
    if sources is None:
        sources = list(order.point_allocations.select_related('lot'))
    if (not sources or sum(row.amount for row in sources) != paid
            or any(row.lot.account_id != order.customer_account_id or row.amount <= 0
                   or row.lot.kind not in ('PREPAID', 'RECHARGE') or row.source_gift_amount not in (0, None)
                   or (allow_legacy and (row.lot.source_key.startswith('wallet:')
                                        or row.lot.source_key.endswith(':prior-balance')))
                   or (row.lot.kind == 'RECHARGE' and row.source_gift_amount is None) for row in sources)):
        return None
    targets = proportional_targets({row.pk: row.amount for row in sources},
                                   convert_coin_units(refunded, LEGACY_COIN_UNITS, units))
    if any(row.refunded_amount != targets[row.pk] or row.released != (targets[row.pk] == row.amount) for row in sources):
        return None
    split = compute_split(paid, order.commission_rate)
    shop_amount = split.shop_income - order.inviter_commission if immediate else split.shop_income
    if immediate and (shop_amount < 0 or order.provider_income != split.provider_income or order.shop_income != shop_amount):
        return None
    flows = [row for row in flows if not row.reversal_of_id and row.tx_type in (
        Transaction.TxType.GIFT, Transaction.TxType.SHOP_INCOME)]
    if len(flows) != (3 if shop_amount else 2):
        return None
    payment, income, *shop_rows = flows
    shop = shop_rows[0] if shop_rows else None
    reversed_ids = set(recovered.values())
    if (not _matches(payment, Transaction.TxType.GIFT, -paid, order.customer_account_id, order.customer_id, units)
            or not _matches(income, Transaction.TxType.GIFT, split.provider_income, order.provider_account_id,
                            order.provider_id, units, reversed=income.pk in reversed_ids)):
        return None
    if shop and (not _matches(shop, Transaction.TxType.SHOP_INCOME, shop_amount, None, shop.wallet.user_id, units,
                              reversed=shop.pk in reversed_ids)
                 or not shop.wallet.user_id or shop.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME):
        return None
    if immediate:
        last_income = referral[0] if referral else income
        if (not order.completed_at <= payment.created_at <= income.created_at <= last_income.created_at
                or (shop and shop.created_at < last_income.created_at)):
            return None
    if rounding and (rounding.debit.wallet_id != income.wallet_id or (shop and rounding.credit.wallet_id != shop.wallet_id)):
        return None
    return GiftWalletEvidence(payment, income, shop, tuple(sources), referral=tuple(referral), rounding=rounding,
                             deposit=deposit, immediate_legacy=immediate)


def precise_gift_history(order, *, draft_refund_id=None, allow_legacy=False):
    if order.payment_status == order.PaymentStatus.PAID:
        return precise_gift_posting(order, draft_refund_id=draft_refund_id, allow_legacy=allow_legacy)
    refunds = getattr(order, '_gift_wallet_refunds', None)
    if refunds is None or draft_refund_id:
        refunds = list(order.refund_records.exclude(pk=draft_refund_id).select_related('customer_transaction').order_by('pk'))
    if not refunds:
        return None
    from .precise_gift_refunds import verify_refunds
    return verify_refunds(order, sorted(refunds, key=lambda row: row.pk))


def _matches(entry, kind, amount, account_id, user_id, units, *, reversed=False):
    return (entry.tx_type == kind and entry.status == Transaction.Status.SUCCESS
            and entry.amount == amount and entry.coin_units_per_coin == units
            and entry.wallet.account_id == account_id and entry.wallet.user_id == user_id
            and entry.balance_before + entry.amount == entry.balance_after
            and not entry.reversal_of_id and entry.gift_reversed == reversed)
