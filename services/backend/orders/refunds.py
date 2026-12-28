"""Cumulative refunds recover exact original successful credits, atomically."""
import hashlib
from collections import defaultdict
from django.conf import settings
from django.core import signing
from stores.db import transaction
from stores.context import current_currency_name, current_store
from django.db.models import Prefetch, Sum,F,Q, prefetch_related_objects
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from club_accounts.models import ClubAccount
from console.permissions import get_account_permissions, is_console_account
from users.models import EscortProfile
from wallet.models import IncomeHold, Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.notifier import owner_account_id
from common.canonical_json import digest
from .financial_lock import lock_payroll_if_enabled
from .order_funds import OrderFunds
from .models import Order, OrderRefund, RefundRecoveryLine
from .refund_math import RefundError, proportional_targets
from .settlement import SettlementError
from common import db_schema
from .verification_cache import with_verification_scope

PLAN_SALT = 'orders.partial-refund.v2'


def post_refund_locked(wallet, amount, units, *, order, operator, operator_account, remark):
    """锁内按钱包单位记账。加购用自己的付款与退款凭证，不关联主单流水。"""
    conn = transaction.get_connection()
    if (not conn.in_atomic_block or wallet._state.db != conn.alias
            or (order is not None and order._state.db != conn.alias)):
        raise ValidationError('退款须在本店事务内入账')
    if not wallet.is_active or wallet.coin_units_per_coin != units:
        raise ValidationError('退款钱包状态或记账单位待核对')
    before = wallet.balance
    if type(amount) is not int or not amount or not 0 <= before + amount <= coin_amount_limit(units):
        raise ValidationError('退款钱包余额超出范围')
    wallet.balance += amount
    wallet.save(update_fields=['balance', 'updated_at'] if order is None else ['balance'])
    return Transaction.objects.create(wallet=wallet, order=order, tx_type=Transaction.TxType.REFUND,
        amount=amount, coin_units_per_coin=units, balance_before=before, balance_after=wallet.balance,
        operator=operator, operator_account=operator_account, remark=remark)


def authorized_refund(account):
    return bool(account and account.account_type == ClubAccount.AccountType.STAFF
                and is_console_account(account) and 'order:refund' in get_account_permissions(account))

def current_refund_staff(actor):
    if actor is None or actor._state.db != transaction.get_connection().alias:
        raise PermissionDenied('无权操作本店退款')
    current = ClubAccount.objects.filter(pk=actor.pk, business_cycle=actor.business_cycle,
        account_type=ClubAccount.AccountType.STAFF, is_active=True, can_login=True, license_membership_active=True).first()
    if not authorized_refund(current):
        raise PermissionDenied('退款权限已变化，请重新登录核对')
    return current

def mark_refund_locked(order, *, full, points=False):
    # 已持有订单锁。退清前已结算的人扣一次，退清后才结算的人不再加单。
    if full and not points and not order.is_gift_snapshot and order.payment_status in Order.PAID_STATES:
        from .models import OrderSegmentPersonSettlement
        people = OrderSegmentPersonSettlement.objects.filter(manifest__order=order).values('account_id')
        assignments = order.providers.filter(settled_at__isnull=False).values('provider_id')
        counted = Q(account_id__in=people) | Q(user_id__in=assignments)
        if order.settled_at and order.provider_id and not order.providers.exists() and not people.exists():
            counted |= Q(user_id=order.provider_id)
        EscortProfile.objects.filter(counted, completed_order_count__gt=0).update(
            completed_order_count=F('completed_order_count') - 1)
    order.payment_status = Order.PaymentStatus.REFUNDED if full else Order.PaymentStatus.PARTIALLY_REFUNDED
    order.refunded_at = timezone.now()


def posted_settlement(order, *, credits=None):
    if order.settled_at:
        return True
    if credits is None:
        credits = order.transactions.filter(status='SUCCESS', reversal_of__isnull=True,
            tx_type__in=['INCOME', 'GIFT', 'SHOP_INCOME'], amount__gt=0).exists()
    return bool(credits or order.providers.filter(settled_at__isnull=False, provider_income__gt=0).exists())

def reject_precise_settlement_refund(order):
    from .precise_discount import requires_proof
    from .precise_settlement_models import OrderPreciseSettlementShare
    from .precise_negotiation import uses_precise_vip_payment
    if order.is_gift_snapshot:
        from .gift_wallet_evidence import gift_wallet_units
        if gift_wallet_units(order) != LEGACY_COIN_UNITS or order.transactions.filter(
                tx_type=Transaction.TxType.GIFT, coin_units_per_coin=COIN_HUNDREDTHS).exists():
            raise RefundError('百分位礼物须按原付款和冻结收益核对退款', code='REFUND_LEDGER_INCOMPLETE')
    fixed = (order.commission_type == 'FIXED' and order.transactions.filter(
            tx_type=Transaction.TxType.PAY, coin_units_per_coin=COIN_HUNDREDTHS).exists()
            or OrderPreciseSettlementShare.objects.filter(settlement__order=order, commission_type='FIXED').exists())
    vip_renewal = uses_precise_vip_payment(order) and hasattr(order, 'continuation_claim')
    discount = requires_proof(order, getattr(order, 'precise_settlement', None))
    if fixed or vip_renewal or discount:
        if (order.in_service_at or Order.objects.filter(pk=order.pk, status__in=['IN_SERVICE', 'COMPLETED']).exists()
                or order.status_logs.filter(action='START', to_status='IN_SERVICE').exists()
                or order.work_stints.filter(started_at__isnull=False).exists()):
            if discount:
                raise RefundError('已开工的百分位优惠订单须核对原分账和本次承担', code='REFUND_LEDGER_INCOMPLETE')
            raise RefundError('已开工的百分位会员折扣续单须通过协商核对原分账和本次承担' if vip_renewal
                              else '已开工的百分位固定抽成订单须核对原陪玩待结和本次承担',
                              code='REFUND_LEDGER_INCOMPLETE')
    if (OrderPreciseSettlementShare.objects.filter(settlement__order=order, posted_at__isnull=False).exists()
            or order.transactions.filter(tx_type__in=[Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME],
                status=Transaction.Status.SUCCESS, coin_units_per_coin=COIN_HUNDREDTHS, amount__gt=0).exists()):
        raise RefundError('已入账的百分位收益须按原分账凭证核对退款', code='REFUND_LEDGER_INCOMPLETE')

def parse_refund_amount(value,remaining):
    if value is None:
        return remaining
    if isinstance(value,str) and value.isascii() and value.isdigit():
        value = int(value)
    if type(value) is not int or value <= 0 or value > remaining:
        raise RefundError('退款金额须为正整数且不能超过可退余款',code='REFUND_INVALID_AMOUNT',data={'remaining_amount':remaining})
    return value

def request_fingerprint(amount,reason,allocation=None):
    intent = [amount,reason] if allocation is None else [amount,reason,allocation]
    return digest(intent, ascii_safe=False, compact=False)

def refund_amount_from_api(order, amount, units):
    """Recover the refund engine's original input unit from an explicit API unit."""
    if units is None:
        return amount
    from wallet.money import submitted_coin_units
    from .gift_wallet_evidence import gift_uses_precise_wallet
    try:
        units = submitted_coin_units(units)
        if amount is None:
            return None
        if isinstance(amount, str) and amount.isascii() and amount.isdigit():
            amount = int(amount)
        source = COIN_HUNDREDTHS if order.is_gift_snapshot and gift_uses_precise_wallet(order) else LEGACY_COIN_UNITS
        return convert_coin_units(amount, units, source)
    except ValueError as exc:
        raise RefundError('退款金额或单位无法按原订单核对', code='REFUND_INVALID_AMOUNT') from exc


def refund_amount_in_order_units(order, amount, request_id, *, units=None):
    from .gift_wallet_evidence import gift_refund_uses_hundredths, gift_uses_precise_wallet
    try:
        amount = refund_amount_from_api(order, amount, units)
        if order.is_gift_snapshot and gift_refund_uses_hundredths(order) and not request_id:
            raise RefundError('百分位礼物退款须提供操作凭证', code='REFUND_INVALID_REQUEST')
        if not order.is_gift_snapshot or not gift_uses_precise_wallet(order):
            return amount
        from .precise_gift_refunds import original_order_amount
        return original_order_amount(order, amount)
    except RefundError as exc:
        if isinstance(request_id, str) and request_id and order.refund_records.filter(client_request_id=request_id).exists():
            raise RefundError('同一操作凭证不能用于不同退款意图', code='REFUND_REQUEST_CONFLICT') from exc
        raise


def replay_refund(order,request_id,amount,reason,allocation=None,*,operator_account=None,verify_legacy_prestart=False,
                  case_id=None):
    if not request_id:
        return None
    if not isinstance(request_id,str) or not 1 <= len(request_id) <= 64:
        raise RefundError('退款操作凭证须为1至64字字符串',code='REFUND_INVALID_REQUEST')
    existing = OrderRefund.objects.filter(order=order,client_request_id=request_id).select_related(
        'customer_transaction__wallet').first()
    if existing:
        from .main_order_waiver import is_waiver_refund
        if is_waiver_refund(existing):
            raise RefundError('此操作凭证属于原免单审批', code='REFUND_REQUEST_CONFLICT')
        intended = parse_refund_amount(amount,order.amount) if amount is not None else existing.amount
        if existing.request_fingerprint != request_fingerprint(intended,reason,allocation):
            raise RefundError('同一操作凭证不能用于不同退款意图',code='REFUND_REQUEST_CONFLICT')
        from wallet.store_card_payment import is_card_principal_order, verify_order_card_return
        if is_card_principal_order(order):
            if case_id is not None or not operator_account or existing.operator_account_id != operator_account.pk:
                raise RefundError('请使用原经办账号核对店存卡退款', code='REFUND_REQUEST_CONFLICT')
            try:
                verify_order_card_return(existing, order)
            except ValueError as exc:
                raise RefundError(str(exc), code='REFUND_RECEIPT_REVIEW') from exc
            return existing
        effects = existing.benefit_effects
        from wallet.models import IdempotencyKey
        from .customer_wallet_cancellation import ORIGINAL_SOURCES, SCOPE as customer_cancel_scope
        from .staff_wallet_cancellation import SCOPE as staff_cancel_scope
        if ((isinstance(effects, dict) and ORIGINAL_SOURCES in effects)
                or (existing.operator_account_id and IdempotencyKey.objects.filter(
                    account_id=existing.operator_account_id, request_id=request_id,
                    scope__in=(customer_cancel_scope, staff_cancel_scope)).exists())):
            raise RefundError('此操作凭证属于原取消请求', code='REFUND_REQUEST_CONFLICT')
        if case_id is None:
            from .case_wallet_refund import MARKER, audits_for
            if (isinstance(effects, dict) and MARKER in effects) or audits_for(existing).exists():
                raise RefundError('此操作凭证属于原售后请求', code='REFUND_REQUEST_CONFLICT')
        marker = (effects.get('wallet_coin_units_per_coin', LEGACY_COIN_UNITS)
                  if isinstance(effects, dict) else LEGACY_COIN_UNITS)
        posting = existing.customer_transaction
        units = posting.coin_units_per_coin if posting else LEGACY_COIN_UNITS
        if (marker != LEGACY_COIN_UNITS or units != LEGACY_COIN_UNITS) and (
                not posting or units != marker or posting.order_id != order.pk
                or posting.wallet.account_id != order.customer_account_id
                or posting.tx_type != Transaction.TxType.REFUND or posting.status != Transaction.Status.SUCCESS
                or posting.amount != convert_coin_units(existing.amount, LEGACY_COIN_UNITS, units)
                or posting.balance_after != posting.balance_before + posting.amount
                or posting.reversal_of_id or posting.reversals.exists()):
            raise RefundError('原退款回执与钱包流水不一致，请先核对', code='REFUND_RECEIPT_REVIEW')
        from .gift_wallet_evidence import gift_refund_uses_hundredths, gift_uses_exact_refund_evidence
        if order.is_gift_snapshot and (gift_uses_exact_refund_evidence(order)
                                      or (case_id is not None and gift_refund_uses_hundredths(order))):
            from .precise_gift_refunds import posted_gift_refund
            if not operator_account or existing.operator_account_id != operator_account.pk:
                raise RefundError('请使用原经办账号核对退款', code='REFUND_REQUEST_CONFLICT')
            if posted_gift_refund(order, existing) is None:
                raise RefundError('原礼物退款冲正流水待核对', code='REFUND_RECEIPT_REVIEW')
        from .legacy_funding_refunds import requires_proof, verify_posted
        if requires_proof(existing, order):
            if not operator_account or existing.operator_account_id != operator_account.pk:
                raise RefundError('请使用原经办账号核对退款', code='REFUND_REQUEST_CONFLICT')
            verify_posted(existing)
        from engagement.default_funding_refunds import requires_staff_prestart_proof, verify_staff_prestart_refund
        if requires_staff_prestart_proof(existing, order, include_legacy=verify_legacy_prestart):
            if verify_legacy_prestart and (not operator_account or existing.operator_account_id != operator_account.pk):
                raise RefundError('请使用原经办账号核对退款', code='REFUND_REQUEST_CONFLICT')
            from rest_framework.exceptions import ValidationError
            try:
                verify_staff_prestart_refund(existing, order, include_legacy=verify_legacy_prestart)
            except ValidationError as exc:
                raise RefundError('开工前原退款凭证待核对', code='REFUND_RECEIPT_REVIEW') from exc
        if order.has_wallet_split and order.settled_at:
            if not operator_account or existing.operator_account_id != operator_account.pk:
                raise RefundError('请使用原经办账号核对退款', code='REFUND_REQUEST_CONFLICT')
            from .wallet_split import refund_approval
            try:
                refund_approval(OrderFunds(order), 0, writing=False)
            except (SettlementError, ValueError) as exc:
                raise RefundError(str(exc), code='REFUND_RECEIPT_REVIEW') from exc
        from .precise_discount import verify_prestart_return
        try:
            verify_prestart_return(order, existing)
        except SettlementError as exc:
            raise RefundError(str(exc), code='REFUND_RECEIPT_REVIEW') from exc
    return existing

def uses_service_aftersale_clock(order):
    if order.status != Order.Status.COMPLETED or order.is_gift_snapshot or order.service_clock_version is None:
        return False
    from .precise_negotiation import applies
    from .points_native_transfer_refund import applies as native_transfer_refund
    return applies(order) or native_transfer_refund(order)


def sample_service_aftersale_opening(order):
    from engagement.confirmation import aftersale_deadline
    from wallet.settlement_clocks import sample

    cutoff = aftersale_deadline(order)
    if not cutoff or order.settled_at:
        return None
    opened = sample(fresh=True).at
    return opened if order.completed_at <= opened < cutoff else None


def can_request_aftersale(order, *, defer_store_clock=False):
    if (getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False) and order.amount == 0 and order.status == 'IN_SERVICE'
            and order.payment_status == 'PAID'):
        from .models import OrderPlatformSubsidy
        if OrderPlatformSubsidy.objects.filter(order=order).exists():
            return not any(row.status in ('OPEN', 'REFUNDED') for row in order.aftersales.all())
    if order.status == 'IN_SERVICE' and order.is_partially_settled_transfer():
        return not any(row.status in ('OPEN', 'REFUNDED') for row in order.aftersales.all())
    if (order.status != 'COMPLETED' or order.payment_status not in Order.PAID_STATES
            or (order.amount > 0 and order.refunded_amount() >= order.amount)):
        return False
    rows = list(order.aftersales.all())
    if rows and rows[0].status in ('OPEN','REFUNDED'):
        return False
    from . import precise_discount_aftersale
    if precise_discount_aftersale.applies(order):
        from wallet.settlement_clocks import ClockUnavailable

        try:
            return (precise_discount_aftersale.accepts_new_case(order)
                    and precise_discount_aftersale.sample_opening(order) is not None)
        except ClockUnavailable:
            return False
    if uses_service_aftersale_clock(order):
        if defer_store_clock:
            return not order.settled_at
        from wallet.settlement_clocks import ClockUnavailable

        try:
            return sample_service_aftersale_opening(order) is not None
        except ClockUnavailable:
            return False
    from engagement.confirmation import aftersale_deadline
    cutoff = aftersale_deadline(order)
    return bool(cutoff and timezone.now() < cutoff)

def _customer_wallet(order):
    rows = list(Wallet.objects.filter(user_id=order.customer_id)) if order.customer_id else []
    if order.customer_account_id:
        rows += list(Wallet.objects.filter(account_id=order.customer_account_id))
    rows = {row.pk:row for row in rows}
    if len(rows) != 1:
        raise RefundError('客户钱包寻址异常，无法退款')
    return next(iter(rows.values()))

def reject_zero_negotiation_refund(order):
    """Do not apply legacy recovery rules to a zero-termination receipt."""
    from rest_framework.exceptions import ValidationError
    from .negotiation_zero import marked_execution_id
    try:
        marker = marked_execution_id(order)
    except ValidationError as exc:
        raise RefundError('零退款协商凭证异常，请先核对', code='ZERO_NEGOTIATION_REVIEW') from exc
    if marker is not None:
        raise RefundError('零退款协商终止后的退款尚待核对，暂不能执行', code='ZERO_NEGOTIATION_REFUND_UNAVAILABLE')


def reject_additional_negotiation_refund(order):
    """Legacy refund accounting cannot compose with a prior negotiated receipt.

    Look up persisted rows, never a possibly prefetched/stale order.  A receipt
    also protects the order if its refund marker has been damaged.  Stores
    predating the execution table can still use their ordinary refund flow.
    """
    rows = list(OrderRefund.objects.filter(order_id=order.pk).values_list('pk', 'benefit_effects'))
    if not rows:
        return
    marked = any(isinstance(effects, dict) and effects.get('negotiation_execution_version') == 1
                 for _, effects in rows)
    if not marked:
        from .models import NegotiationExecution
        connection = transaction.get_connection()
        with connection.cursor() as cursor:
            has_table = NegotiationExecution._meta.db_table in db_schema.table_names(connection, cursor)
        # exists() selects no new zero-refund columns, so this also works on
        # stores with the original execution table but without migration 0121.
        marked = has_table and NegotiationExecution.objects.filter(refund_id__in=[pk for pk, _ in rows]).exists()
    if marked:
        raise RefundError('协商退款后的追加退款尚待核对，暂不能执行',
                          code='NEGOTIATION_ADDITIONAL_REFUND_UNAVAILABLE')


def _card_prestart_refund_basis(order, refund_amount, *, lock):
    from wallet.store_card_bank import require_no_bank_reversal_on_card
    from wallet.store_card_models import BossCard
    from wallet.store_card_payment import lock_existing_order_card, verified_original_card_payment

    if (order.status != Order.Status.GRABBED or order.payment_status != Order.PaymentStatus.PAID
            or order.in_service_at or order.completed_at or order.consumption_confirmed_at
            or order.refund_records.exists() or order.aftersales.exists() or posted_settlement(order)):
        raise RefundError('仅已付款且待开始的店存卡订单可在此办理全额原卡退款')
    if parse_refund_amount(refund_amount, order.amount) != order.amount:
        raise RefundError('待开始的店存卡订单须退回原卡实付全额', code='REFUND_PARTIAL_UNSETTLED')
    try:
        if lock:
            payment, card = lock_existing_order_card(order)
        else:
            payment = verified_original_card_payment(order)
            card = payment.card
            try:
                require_no_bank_reversal_on_card(card.pk)
            except ValueError as exc:
                raise ValueError('本卡有银行冲正待财务核对') from exc
        if card.status != BossCard.Status.ACTIVE:
            raise ValueError('原卡状态待核对')
    except ValueError as exc:
        raise RefundError(str(exc), code='REFUND_RECEIPT_REVIEW') from exc
    return payment, card


def _card_refund_plan(order, payment):
    store = current_store()
    return {
        'store': store.slug, 'store_id': str(store.pk), 'order_id': order.pk, 'order_no': order.order_no,
        'card_id': payment.card_id, 'card_payment_id': payment.pk,
        'payment_request': payment.request.request_id, 'debit_hundredths': payment.debited_hundredths,
        'refund_amount': order.amount,
    }


def build_refund_plan(order,*,refund_amount=None,lock=False,exclude_refund_id=None,negotiated=None,
                      funded_recovery=None, gift_case_id=None):
    """GET stays read-only; confirmation recalculates with ordered locks."""
    from wallet.store_card_payment import is_card_principal_order
    if is_card_principal_order(order):
        if lock or exclude_refund_id or negotiated or funded_recovery or gift_case_id is not None:
            raise RefundError('店存卡订单须沿原卡退款入口办理', code='REFUND_RECEIPT_REVIEW')
        payment, _ = _card_prestart_refund_basis(order, refund_amount, lock=False)
        plan = _card_refund_plan(order, payment)
        return ({'order_id': order.pk, 'refund_amount': order.amount, 'is_settled': False, 'eligible': True,
                 'original_amount': order.amount,
                 'refunded_amount': 0, 'remaining_amount': order.amount, 'remaining_after_refund': 0,
                 'full_refund': True, 'recovery_total': 0, 'recoveries': [], 'shortfalls': [],
                 'plan_token': signing.dumps(plan, salt=PLAN_SALT, compress=True)}, {})
    from .gift_wallet_evidence import gift_refund_uses_hundredths
    if order.is_gift_snapshot and gift_refund_uses_hundredths(order):
        if negotiated is not None or funded_recovery is not None:
            raise RefundError('百分位礼物须在原礼物退款入口核对', code='REFUND_LEDGER_INCOMPLETE')
        if lock and not transaction.get_connection().in_atomic_block:
            raise RuntimeError('退款追缴必须处于订单加锁事务')
        from .precise_gift_refunds import build_plan
        return build_plan(order, refund_amount, lock=lock, draft_refund_id=exclude_refund_id, gift_case_id=gift_case_id)
    from .points_service_payment import needs_integrated_processing
    if needs_integrated_processing(order):
        raise RefundError('积分订单退款处理尚未开放，请联系客服核对', code='POINTS_REFUND_UNAVAILABLE')
    reject_zero_negotiation_refund(order)
    reject_additional_negotiation_refund(order)
    if lock and not transaction.get_connection().in_atomic_block:
        raise RuntimeError('退款追缴必须处于订单加锁事务')
    from .segment_settlement import reject_legacy_refund
    reject_legacy_refund(order)
    if any(case.affected_provider_account_ids for case in order.aftersales.filter(status='OPEN')):
        raise RefundError('指定陪玩的售后退款分摊尚待核对，暂不能执行退款', code='REFUND_SCOPED_ALLOCATION_REQUIRED')
    from .direct_payment_models import DirectPaymentIntent
    if DirectPaymentIntent.objects.filter(order_id=order.pk).exists():
        raise RefundError('微信支付订单的渠道退款尚未开放', code='REFUND_CHANNEL_UNSUPPORTED')
    persisted = Order.objects.values('status','payment_status','settled_at').get(pk=order.pk)
    prior_rows = list(OrderRefund.objects.filter(order=order).exclude(pk=exclude_refund_id).order_by('pk'))
    prior = sum(row.amount for row in prior_rows)
    if prior > order.amount:
        raise RefundError('累计退款超过原实付，请先人工核账',code='REFUND_LEDGER_INCOMPLETE')
    if funded_recovery is not None:
        if order.amount != 0 or prior or negotiated is not None:
            raise RefundError('安全箱补贴追回条件已变化',code='REFUND_LEDGER_INCOMPLETE')
        amount = 0
        negotiated = {'recovery': funded_recovery, 'fingerprint': sorted(funded_recovery.items())}
    else:
        amount = parse_refund_amount(refund_amount,order.amount-prior)
    if order.funding_terms is not None and order.amount:
        from engagement.funding_plan import FundingPlanError, RefundablePart, plan_refund
        from engagement.funding_wallet import validate_order_funding_sources
        from engagement.selected_funding_precision import uses_precise_funding
        from rest_framework.exceptions import ValidationError
        units = COIN_HUNDREDTHS if uses_precise_funding(order) else LEGACY_COIN_UNITS
        allocations = list(order.funding_allocations.select_related('lot').order_by('pk'))
        if (not allocations or sum(row.amount for row in allocations) != convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
                or sum(row.refunded_amount for row in allocations) != convert_coin_units(prior, LEGACY_COIN_UNITS, units)):
            raise RefundError('订单资金来源或历史退款不完整，请先核对', code='REFUND_LEDGER_INCOMPLETE')
        try:
            validate_order_funding_sources(order, allocations)
            plan_refund([RefundablePart(row.pk, row.kind, row.amount, row.refunded_amount)
                         for row in allocations], convert_coin_units(amount, LEGACY_COIN_UNITS, units), units=units)
        except (FundingPlanError, ValidationError) as exc:
            raise RefundError('订单资金来源或历史退款不一致，请先核对', code='REFUND_LEDGER_INCOMPLETE') from exc
    customer = _customer_wallet(order)
    if lock:
        customer = Wallet.objects.select_for_update().get(pk=customer.pk)
    legacy_return = None
    if customer.coin_units_per_coin == COIN_HUNDREDTHS and order.funding_terms is not None:
        from .legacy_funding_refunds import basis_for
        legacy_return = basis_for(order, customer, amount, lock=lock)
    funds = OrderFunds(order)
    originals = [tx for tx in funds.successful if tx.reversal_of_id is None]
    credits = [row for row in originals if row.tx_type in ('INCOME','GIFT','SHOP_INCOME') and row.amount > 0]
    settled = posted_settlement(order, credits=credits)
    reject_precise_settlement_refund(order)
    if not settled and amount != order.amount-prior:
        raise RefundError('未结算订单仅支持退还全部余款',code='REFUND_PARTIAL_UNSETTLED')
    referral_funding = None
    referral_funding_amount = 0
    if settled:
        payments = [row for row in originals if row.tx_type == 'PAY' or (row.tx_type == 'GIFT' and row.amount < 0)]
        paid = -sum(row.amount for row in payments)
        if (paid != order.amount or any(row.wallet_id != customer.pk or row.amount > 0 for row in payments)
                or (negotiated is None and sum(row.amount for row in credits) != paid)):
            raise RefundError('原支付、成功结算入账与订单实付不一致，请先人工核账',code='REFUND_LEDGER_INCOMPLETE')
    reversals = [tx for tx in funds.successful if tx.reversal_of_id is not None]
    reversed_totals = defaultdict(int)
    for row in reversals:
        reversed_totals[row.reversal_of_id] += -row.amount
    weights = {row.pk:row.amount for row in credits}
    switched = settled and order.has_wallet_split
    approval = None
    if switched:
        from .wallet_split import refund_approval
        if negotiated is not None:
            raise RefundError('该分账版本不支持另行指定责任比例', code='REFUND_LEDGER_INCOMPLETE')
        try:
            approval, part, previous_shop = refund_approval(funds, amount, writing=lock, records=prior_rows)
            shop = [row for row in credits if row.tx_type == 'SHOP_INCOME']
            previous_targets = dict.fromkeys(weights, 0)
            if previous_shop or part.shop_return:
                if len(shop) != 1:
                    raise SettlementError('门店原分账不唯一')
                previous_targets[shop[0].pk] = previous_shop + convert_coin_units(
                    part.shop_return, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
            # Finance already collected both parts. No new wallet debit at refund time.
            targets = previous_targets
        except (SettlementError, ValueError) as exc:
            raise RefundError(str(exc), code='REFUND_LEDGER_INCOMPLETE') from exc
    elif negotiated is not None:
        if not settled or prior or set(negotiated['recovery']) != set(weights):
            raise RefundError('协商退款原收益流水已变化，请重新核对',code='REFUND_LEDGER_INCOMPLETE')
        previous_targets = {pk:0 for pk in weights}
        targets = negotiated['recovery']
        if any(type(value) is not int or value < 0 or value > weights[pk] for pk,value in targets.items()):
            raise RefundError('协商追回金额与原收益不符',code='REFUND_LEDGER_INCOMPLETE')
    else:
        previous_targets = proportional_targets(weights,prior) if settled else {}
        targets = proportional_targets(weights,prior+amount) if settled else {}
    referral = []
    if settled:
        from .referral_evidence import paid_referral_credits, ReferralEvidenceError
        from .referral_refund_funding import verify_referral_history
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            referral = paid_referral_credits(order, credits, expected_amount=order.inviter_commission)
            if referral and prior_rows and not switched:
                verify_referral_history(order, credits, referral, prior_rows, read_only=not lock)
        except (ReferralEvidenceError, DjangoValidationError) as exc:
            raise RefundError(str(exc), code='REFUND_REFERRAL_EVIDENCE_REQUIRED') from exc
        pending_referral = list(order.referral_refund_funding.filter(refund__isnull=True,
                                                                      release__isnull=True).order_by('pk'))
        if pending_referral and (len(pending_referral) != 1 or pending_referral[0].target_refund_amount != amount):
            raise RefundError('已有其他退款金额的推荐佣金补资，请先核对',
                              code='REFUND_REFERRAL_STORE_FUNDING_REQUIRED')
    referral_ids = {row.pk for row in referral}
    if settled and any(reversed_totals[row.pk] != (0 if row.pk in referral_ids else previous_targets[row.pk])
                       for row in credits):
        raise RefundError('历史退款与原入账冲正不一致，请先人工核账',code='REFUND_LEDGER_INCOMPLETE')
    deltas = {row.pk:targets[row.pk]-previous_targets[row.pk] for row in credits}
    if settled:
        # Referral credits remain with their recipients, including when the
        # inviter and provider share a wallet. A verified separate store
        # receipt funds the corresponding proportional refund amount.
        if negotiated is not None and referral:
            raise RefundError('已发推荐佣金的协商退款尚待核对',
                              code='REFUND_REFERRAL_STORE_FUNDING_REQUIRED')
        if any(deltas[row.pk] for row in referral):
            from .referral_refund_funding import checked_allocation
            from django.core.exceptions import ValidationError as DjangoValidationError
            referral_funding_amount = sum(deltas[row.pk] for row in referral)
            try:
                referral_funding = checked_allocation(order, refund_amount=amount,
                    referral_amount=referral_funding_amount, lock=lock, exclude_refund_id=exclude_refund_id,
                    read_only=not lock)
            except DjangoValidationError as exc:
                raise RefundError('已发推荐佣金的门店到账补资待核对',
                                  code='REFUND_REFERRAL_STORE_FUNDING_REQUIRED') from exc
            for row in referral:
                deltas[row.pk] = 0
    deposits = [row for row in originals if row.tx_type == 'DEPOSIT' and row.amount < 0]
    platform_deposits = [row for row in originals if row.tx_type == 'DEPOSIT_INCOME' and row.amount > 0]
    wallet_ids = {customer.pk}|{row.wallet_id for row in credits+deposits+platform_deposits}
    wallets = {row.pk:row for row in Wallet.objects.filter(pk__in=wallet_ids)}
    platform_ids = set(Wallet.objects.filter(pk__in=wallet_ids,user__username=settings.PLATFORM_SYSTEM_USERNAME).values_list('pk',flat=True))
    profile_ids = {row.user_id for row in wallets.values()}
    profile_ids.update(order.providers.exclude(provider_id=None).values_list('provider_id',flat=True))
    if order.provider_id:
        profile_ids.add(order.provider_id)
    profiles_qs = EscortProfile.objects.filter(user_id__in=profile_ids).order_by('user_id')
    profiles = {row.user_id:row for row in (profiles_qs.select_for_update() if lock else profiles_qs)}
    if lock:
        for pk in sorted(wallet_ids-platform_ids-{customer.pk}):
            wallets[pk] = Wallet.objects.select_for_update().get(pk=pk)
        for pk in sorted(platform_ids):
            wallets[pk] = Wallet.objects.select_for_update().get(pk=pk)
        wallets[customer.pk] = customer
    if settled and (any(wallet.coin_units_per_coin != LEGACY_COIN_UNITS for wallet in wallets.values())
                    or any(row.coin_units_per_coin != LEGACY_COIN_UNITS for row in originals + reversals)):
        raise RefundError('已结算订单的原分账或钱包单位待核对', code='REFUND_LEDGER_INCOMPLETE')
    holds_qs = IncomeHold.objects.filter(income_transaction_id__in=weights).order_by('wallet_id','pk')
    holds = list(holds_qs.select_for_update() if lock else holds_qs)
    by_wallet = defaultdict(lambda:{'income':0,'held':0,'deposit':0,'debit':0,'ids':[],'safe':True})
    for credit in credits:
        if not deltas[credit.pk]:
            continue
        by_wallet[credit.wallet_id]['income'] += deltas[credit.pk]
        by_wallet[credit.wallet_id]['ids'].append(credit.pk)
    hold_freezes,used_freezes = [],set()
    for hold in holds:
        if not 0 <= hold.recovered_amount <= hold.amount:
            raise RefundError('该单收益冻结记录异常',code='REFUND_LEDGER_INCOMPLETE')
        if hold.released_at or hold.cancelled_at:
            continue
        remaining = hold.amount-hold.recovered_amount
        from wallet.income import valid_freeze_transaction
        if (not valid_freeze_transaction(hold) or hold.freeze_transaction_id in used_freezes
                or wallets[hold.wallet_id].frozen_amount < remaining):
            raise RefundError('该单冻结原流水或余额异常',code='REFUND_LEDGER_INCOMPLETE')
        freeze = hold.freeze_transaction
        used_freezes.add(freeze.pk)
        if -reversed_totals[freeze.pk] != hold.recovered_amount:
            raise RefundError('冻结已追回金额与冲正不一致',code='REFUND_LEDGER_INCOMPLETE')
        taken = min(deltas[hold.income_transaction_id],remaining)
        if taken:
            if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
                wallet = wallets[hold.wallet_id]
                if (hold.income_transaction.wallet_id != wallet.pk
                        or hold.income_transaction.order_id != order.pk
                        or not wallet.account_id or not hold.account_business_cycle
                        or not ClubAccount.objects.filter(pk=wallet.account_id,
                            account_type=ClubAccount.AccountType.PROVIDER,
                            license_membership_active=True,
                            business_cycle=hold.account_business_cycle).exists()):
                    raise RefundError('冻结收益账号或来源周期待核对', code='REFUND_INCOME_CYCLE_REVIEW')
            hold_freezes.append((hold,freeze,taken))
            by_wallet[hold.wallet_id]['held'] += taken
    deposit_pairs,used_deposits = [],set()
    for debit in deposits:
        remaining = -debit.amount+reversed_totals[debit.pk]
        if not 0 <= remaining <= -debit.amount:
            raise RefundError('押金历史冲正异常',code='REFUND_LEDGER_INCOMPLETE')
        wallet,profile = wallets[debit.wallet_id],profiles.get(wallets[debit.wallet_id].user_id)
        ambiguous = Transaction.objects.filter(wallet_id=wallet.pk,tx_type='DEPOSIT',status='SUCCESS',
                    amount__gt=0,reversal_of__isnull=True,pk__gt=debit.pk).exists()
        safe = bool(profile and profile.deposit_paid >= remaining and not ambiguous)
        by_wallet[wallet.pk]['safe'] &= safe
        if not safe or not remaining:
            continue
        matches = [row for row in platform_deposits if row.pk > debit.pk and row.amount == -debit.amount
                   and row.pk not in used_deposits and row.wallet_id in platform_ids]
        if not matches:
            raise RefundError('收益抵扣押金缺少平台配对流水',code='REFUND_LEDGER_INCOMPLETE')
        credit = matches[0]
        used_deposits.add(credit.pk)
        if reversed_totals[credit.pk] != -reversed_totals[debit.pk]:
            raise RefundError('押金配对历史冲正不一致',code='REFUND_LEDGER_INCOMPLETE')
        item = by_wallet[wallet.pk]
        taken = min(remaining,max(0,item['income']-item['held']-item['deposit']))
        if taken:
            deposit_pairs.append((debit,credit,profile,taken))
            item['deposit'] += taken
            by_wallet[credit.wallet_id]['debit'] += taken
    deposit_pool = Transaction.objects.filter(tx_type='DEPOSIT_INCOME',status='SUCCESS',wallet_id__in=platform_ids).aggregate(v=Sum('amount'))['v'] or 0
    recoveries,shortfalls = [],[]
    for wallet_id,item in sorted(by_wallet.items()):
        wallet = wallets[wallet_id]
        required = item['income']+item['debit']-item['held']-item['deposit']
        if required < 0 or item['held'] > wallet.frozen_amount:
            raise RefundError('本次追回与同单冻结/押金不一致',code='REFUND_LEDGER_INCOMPLETE')
        protected = max(0,deposit_pool-item['debit']) if wallet_id in platform_ids else 0
        available = max(0,wallet.balance-protected)
        wallet_account = owner_account_id(wallet)
        is_inviter = ((order.inviter_account_id and wallet_account == order.inviter_account_id) or
                      (order.inviter_id and wallet.user_id == order.inviter_id))
        # A shared provider/inviter wallet can contain distinct credit rows.
        # Preserved referral credits must not label provider recovery as a
        # clawback of the referral commission.
        if is_inviter and any(row.wallet_id == wallet_id and row.pk not in referral_ids and deltas[row.pk] > 0
                              and row.tx_type != 'SHOP_INCOME' for row in credits):
            is_inviter = False
        row = {'wallet_id':wallet_id,'account_id':wallet_account,
               'role':'PLATFORM' if wallet_id in platform_ids else ('INVITER' if is_inviter else 'PROVIDER'),
               'income_amount':item['income'],'held_amount':item['held'],'deposit_amount':item['deposit'],
               'available_required':required,'available_balance':available,'protected_deposit_amount':protected,
               'shortfall':max(0,required-available),'original_transaction_ids':item['ids'],'source_safe':item['safe'],
               'explanation':'' if item['safe'] else '原抵扣后押金来源不明确；仅从可用余额追回，不动其他押金'}
        recoveries.append(row)
        if row['shortfall']:
            shortfalls.append({'wallet_id':wallet_id,'account_id':row['account_id'],'required':required,'available':available,'shortfall':row['shortfall']})
    valid = bool((amount or funded_recovery is not None) and persisted['payment_status'] in Order.PAID_STATES and persisted['status'] in ('PENDING','GRABBED','IN_SERVICE','COMPLETED'))
    from engagement.confirmation import refund_within_aftersale_window
    valid &= refund_within_aftersale_window(order)
    if not settled:
        valid &= not order.consumption_confirmed_at
    facts = {'order':[order.pk,order.amount,order.customer_id,order.customer_account_id,order.provider_id,order.provider_account_id,
                     order.inviter_id,order.inviter_account_id,order.settlement_mode,order.business_cycle,str(order.consumption_confirmed_at),persisted],
             'amount':amount,'refunds':[(r.pk,r.amount,r.client_request_id) for r in prior_rows],
             'transactions':[(r.pk,r.wallet_id,r.tx_type,r.amount,r.reversal_of_id) for r in originals+reversals],
             'wallets':[(pk,r.balance,r.frozen_amount) for pk,r in sorted(wallets.items())],
             'profiles':[(pk,r.deposit_paid) for pk,r in sorted(profiles.items())],
             'holds':[(r.pk,r.amount,r.recovered_amount,str(r.released_at),str(r.cancelled_at),str(r.release_at)) for r in holds],
             'recoveries':recoveries}
    if switched:
        facts['wallet_split'] = [order.wallet_split_snapshot, approval.pk, approval.adjustment_id, approval.refund_request_id]
    if negotiated is not None:
        facts['negotiated'] = negotiated['fingerprint']
    if legacy_return:
        facts['legacy_funding_full_return'] = legacy_return
    if referral_funding:
        facts['referral_funding'] = [referral_funding.pk, referral_funding.receipt_id,
                                     referral_funding.amount, referral_funding.request_key]
    fingerprint = digest(facts, compact=False, stringify_unknown=True)
    signed = {'order_id': order.pk, 'refund_amount': amount, 'fingerprint': fingerprint}
    if legacy_return:
        from .legacy_funding_refunds import evidence_key
        signed[evidence_key(legacy_return)] = legacy_return
    public = {'order_id':order.pk,'is_settled':settled,'eligible':bool(valid and not shortfalls),
              'original_amount':order.amount,'refunded_amount':prior,'remaining_amount':order.amount-prior,
              'refund_amount':amount,'remaining_after_refund':order.amount-prior-amount,'full_refund':prior+amount == order.amount,
              'recovery_total':amount if approval else sum(deltas.values()),'referral_store_funding':referral_funding_amount,
              'recoveries':recoveries,'shortfalls':shortfalls,
              **({'wallet_credit_amount': convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS),
                  'wallet_coin_units_per_coin': COIN_HUNDREDTHS} if legacy_return else {}),
              'plan_token':signing.dumps(signed, salt=PLAN_SALT, compress=True)}
    return public,{'approval':approval,'wallets':wallets,'credits':credits,'deltas':deltas,'hold_freezes':hold_freezes,
                  'deposit_pairs':deposit_pairs,'fingerprint':fingerprint,'referral_funding':referral_funding}

def reverse_order_entry_locked(order, original, wallet, amount, *, source, remark, refund=None, deposit_pair=None):
    """调用方已锁本店订单和钱包，金额按当前钱包单位传入。门店预扣在退款时再关联追回明细。"""
    conn = transaction.get_connection()
    if (not conn.in_atomic_block or any(row._state.db != conn.alias for row in (order, original, wallet))
            or (refund and (refund._state.db != conn.alias or refund.order_id != order.pk))
            or original.order_id != order.pk or original.wallet_id != wallet.pk
            or original.status != 'SUCCESS' or original.reversal_of_id or not wallet.is_active
            or original.balance_before + original.amount != original.balance_after
            or type(amount) is not int or amount * original.amount >= 0):
        raise RefundError('原流水、钱包或冲正方向待核对', code='REFUND_LEDGER_INCOMPLETE')
    units = wallet.coin_units_per_coin
    try:
        remaining = abs(convert_coin_units(original.amount, original.coin_units_per_coin, COIN_HUNDREDTHS))
        for row in original.reversals.select_for_update().exclude(status='FAILED'):
            if (row.status != 'SUCCESS' or row.order_id != order.pk or row.wallet_id != wallet.pk
                    or row.tx_type != original.tx_type or row.amount * original.amount >= 0
                    or row.balance_before + row.amount != row.balance_after):
                raise ValueError
            remaining -= abs(convert_coin_units(row.amount, row.coin_units_per_coin, COIN_HUNDREDTHS))
        if abs(convert_coin_units(amount, units, COIN_HUNDREDTHS)) > remaining:
            raise ValueError
    except ValueError as exc:
        raise RefundError('累计冲正金额或原流水单位待核对', code='REFUND_LEDGER_INCOMPLETE') from exc
    before = wallet.balance
    if not 0 <= before + amount <= coin_amount_limit(units):
        raise RefundError('追回后余额超出范围，本次退款未执行', code='REFUND_RECOVERY_INSUFFICIENT')
    wallet.balance += amount
    wallet.save(update_fields=['balance', 'frozen_amount'] if source == 'HOLD' else ['balance'])
    reversal = Transaction.objects.create(wallet=wallet, order=order, tx_type=original.tx_type,
        amount=amount, coin_units_per_coin=units, reversal_of=original, deposit_pair=deposit_pair,
        deposit_owner_id=original.deposit_owner_id if source == 'DEPOSIT' else None,
        deposit_business_cycle=original.deposit_business_cycle if source == 'DEPOSIT' else None,
        balance_before=before, balance_after=wallet.balance, remark=remark[:255],
        operator_id=refund.operator_id if refund else None,
        operator_account_id=refund.operator_account_id if refund else None)
    if refund:
        RefundRecoveryLine.objects.create(refund=refund, original_transaction=original,
            reversal_transaction=reversal, wallet=wallet, source=source, amount=amount)
    return reversal


def recover_settlement(order,refund,*,plan_token,operator,operator_account,negotiated=None,funded_recovery=None,
                       gift_case_id=None,before_post=None):
    if not authorized_refund(operator_account):
        raise RefundError('仅有退款权限的后台账号可追回已结算资金')
    from .gift_wallet_evidence import gift_refund_uses_hundredths, gift_uses_precise_wallet
    native_gift = order.is_gift_snapshot and gift_uses_precise_wallet(order)
    precise_refund = order.is_gift_snapshot and gift_refund_uses_hundredths(order)
    requested = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if native_gift else refund.amount
    preview,state = build_refund_plan(order,refund_amount=requested,lock=True,exclude_refund_id=refund.pk,
                                      negotiated=negotiated,funded_recovery=funded_recovery, gift_case_id=gift_case_id)
    if preview['shortfalls']:
        raise RefundError('追回余额不足，本次退款未执行',code='REFUND_RECOVERY_INSUFFICIENT',data={'shortfalls':preview['shortfalls'],'preview':preview})
    try:
        token = signing.loads(plan_token or '',salt=PLAN_SALT,max_age=600)
    except signing.BadSignature:
        token = None
    signed = state.get('signed', {'order_id':order.pk,'refund_amount':refund.amount,'fingerprint':state['fingerprint']})
    if token != signed or (precise_refund and not preview['eligible']):
        raise RefundError('退款试算已变化或过期，请重新试算确认',code='REFUND_PLAN_CHANGED',data={'preview':preview})
    from wallet.refund_deposit import enabled as deficit_enabled, protection_enabled as deficit_protected
    if (deficit_protected() and state['deposit_pairs'] and (not deficit_enabled()
            or any(state['wallets'][debit.wallet_id].balance > 0
                   for debit, _credit, _profile, _taken in state['deposit_pairs']))):
        # The legacy allocator consumes deposit ahead of available wallet.
        # Do not record that old ordering as a compliant refund deficit.
        raise RefundError('旧退款方案未先使用陪玩可用余额，须按新顺序重新核对',
                          code='REFUND_DEPOSIT_ORDER_REVIEW')
    if before_post is not None:
        before_post()
    if state.get('approval'):
        if state['approval'].refund_request_id != refund.client_request_id:
            raise RefundError('本次退款与原审批请求不符', code='REFUND_REQUEST_CONFLICT')
        refund.approved_recovery = state['approval']
        debit = refund.approved_recovery.shop_reversal
        if debit:
            RefundRecoveryLine.objects.create(refund=refund, original_transaction_id=debit.reversal_of_id,
                reversal_transaction=debit, wallet_id=debit.wallet_id, source='COMMISSION', amount=debit.amount)
        refund.save(update_fields=['approved_recovery'])
    refund.plan_fingerprint = state['fingerprint']
    if state.get('gift_cutover'):
        refund._gift_cutover = state['gift_cutover']
    def reverse(original,amount,source, deposit_pair=None):
        return reverse_order_entry_locked(order, original, state['wallets'][original.wallet_id], amount,
            source=source, refund=refund, deposit_pair=deposit_pair, remark=f'订单退款冲回：{order.order_no}')
    for debit,credit,profile,taken in state['deposit_pairs']:
        from wallet.deposit_cycle import deposit_cycle
        try:
            deposit_cycle(profile)
        except ValueError as exc:
            raise RefundError(str(exc), code='REFUND_DEPOSIT_CYCLE_REVIEW') from exc
        if (debit.deposit_owner_id != profile.account_id or credit.deposit_owner_id != profile.account_id
                or debit.deposit_business_cycle != profile.deposit_business_cycle
                or credit.deposit_business_cycle != profile.deposit_business_cycle):
            raise RefundError('押金流水账号周期待核对', code='REFUND_DEPOSIT_CYCLE_REVIEW')
        provider_reversal = reverse(debit,taken,'DEPOSIT')
        store_reversal = reverse(credit,-taken,'DEPOSIT', deposit_pair=provider_reversal)
        profile.deposit_paid -= taken
        profile.save(update_fields=['deposit_paid'])
        if deficit_enabled():
            from wallet.refund_deposit import register_refund_deficit
            register_refund_deficit(refund=refund, profile=profile, provider_transaction=provider_reversal,
                                    store_transaction=store_reversal)
    for hold,freeze,taken in state['hold_freezes']:
        state['wallets'][hold.wallet_id].frozen_amount -= taken
        reverse(freeze,taken,'HOLD')
        hold.recovered_amount += convert_coin_units(taken, state['wallets'][hold.wallet_id].coin_units_per_coin,
                                                     freeze.coin_units_per_coin)
        if hold.recovered_amount == hold.amount:
            hold.cancelled_at,hold.cancelled_by_refund = timezone.now(),refund
        hold.save(update_fields=['recovered_amount','cancelled_at','cancelled_by_refund'])
    if state.get('gift_cash_profile'):
        from .gift_refund_deposit import CASH_DEPOSIT, post

        payout = post(refund, state['gift_cash_profile'], state['wallets'],
                      refund._gift_cutover[CASH_DEPOSIT], operator, operator_account)
        refund._gift_cutover = {**refund._gift_cutover, CASH_DEPOSIT: payout.evidence()}
    for credit in state['credits']:
        delta = state['deltas'][credit.pk]
        if delta:
            reverse(credit,-delta,'COMMISSION' if credit.tx_type == 'SHOP_INCOME' else 'INCOME')
    if state.get('gift_cutover'):
        from .gift_refund_rounding import ROUNDING, post
        rounding = state['gift_cutover'].get(ROUNDING)
        if rounding:
            refund._gift_cutover[ROUNDING] = post(order, refund, state['wallets'], rounding).evidence()
    if state['referral_funding']:
        funding = state['referral_funding']
        funding.refund = refund
        funding.save(update_fields=['refund'])
        from users.receipt_usage_sources import verify_allocations_locked
        verify_allocations_locked(funding.receipt_id)
    refund.recovered_amount = convert_coin_units(preview['recovery_total'],
        preview.get('coin_units_per_coin', LEGACY_COIN_UNITS), LEGACY_COIN_UNITS)
    return list(state['wallets'].values())

def schedule_refund_notices(order, amount, *, partial, original_card=False):
    """Tell offline parties about a committed balance refund once per operation."""
    from .services import push_message_safe

    amount_text = amount // 10
    title = '订单部分退款' if partial else '订单已退款'
    terminated = partial and order.status == Order.Status.CANCELLED
    customer_prefix = '已终止，' if terminated else ''
    destination = '至原店存卡，可查看原订单。' if original_card else '至余额，可查看订单和钱包流水。'
    recipients = [(order.customer_id, order.customer_account_id,
                   f'订单「{order.order_no}」{customer_prefix}已退还 {amount_text} {current_currency_name()}{destination}', True)]
    shares = list(order.providers.filter(
        Q(released_at__isnull=True) | Q(settlement_base__gt=0) | Q(provider_income__gt=0)
    ).values_list('provider_id', 'provider_account_id'))
    if not shares and order.provider_id:
        shares = [(order.provider_id, order.provider_account_id)]
    latest = order.refund_records.order_by('-pk').first()
    inviter_owner = Q(wallet__account_id=order.inviter_account_id) if order.inviter_account_id else Q(wallet__user_id=order.inviter_id)
    referral_recovered = bool((order.inviter_id or order.inviter_account_id) and latest and latest.recovery_lines.filter(
            Q(original_transaction__remark__startswith='推荐分佣：') |
            Q(original_transaction__remark__startswith='礼物推荐分佣：'),
            inviter_owner).exists())
    referral_negotiated = bool(latest and any(row.get('role') == 'INVITER' and row.get('entitlement', 0) > 0
                                              for row in latest.negotiated_allocation))
    referral_affected = referral_recovered or referral_negotiated
    for user_id, account_id in shares:
        is_inviter = referral_affected and (
            (account_id and account_id == order.inviter_account_id) or
            (user_id and user_id == order.inviter_id))
        income = '收益（含推荐收益）' if is_inviter else '收益'
        status_text = '已终止并部分退款' if terminated else '已部分退款' if partial else '已退款'
        recipients.append((user_id, account_id,
            f'订单「{order.order_no}」{status_text}，{income}变化请查看钱包流水。', True))

    # A distinct inviter may receive a retained negotiated share or a reversal
    # without being a service participant; route them to their own wallet.
    if referral_affected:
        recipients.append((order.inviter_id, order.inviter_account_id,
                           f'订单「{order.order_no}」退款，推荐收益变化请查看钱包流水。', False))
    from site_messages.order_refund_notice import enabled as refund_notice_enabled, prepare as prepare_refund_notice
    from .points_service_payment import needs_integrated_processing
    from .direct_payment_models import DirectPaymentIntent
    from .early_completion_returns import is_completion_refund
    from engagement.default_funding_refunds import requires_staff_prestart_proof
    from .main_order_waiver import waiver_evidence
    exact_notice = latest and (is_completion_refund(latest) or waiver_evidence(latest)
                               or requires_staff_prestart_proof(latest, order))
    recovery = (not original_card and (refund_notice_enabled() or exact_notice) and not needs_integrated_processing(order)
                and not DirectPaymentIntent.objects.filter(order=order).exists())
    source = prepare_refund_notice(order, latest, amount) if recovery else None
    seen_users, seen_accounts = set(), set()
    for user_id, account_id, preview, can_open_order in recipients:
        if (not user_id and not account_id) or (user_id and user_id in seen_users) or (account_id and account_id in seen_accounts):
            continue
        if user_id:
            seen_users.add(user_id)
        if account_id:
            seen_accounts.add(account_id)
        from site_messages.order_cycle import recipient_cycle
        cycle = recipient_cycle(order, account_id)
        if recovery:
            from site_messages.order_refund_notice import record
            record(source, account_id=account_id, legacy_user_id=user_id, cycle=cycle, title=title,
                   preview=preview, can_open_order=can_open_order)
        else:
            transaction.on_commit(lambda user_id=user_id, account_id=account_id, preview=preview, can_open_order=can_open_order, cycle=cycle:
                push_message_safe(recipient_id=user_id, recipient_account_id=account_id, title=title,
                                  preview=preview, msg_type='ORDER', related_order_id=order.pk if can_open_order else None,
                                  action_url='' if can_open_order else '/pages/wallet/index',
                                  recipient_business_cycle=cycle, require_cycle=True))


def reject_pending_waiver_refund(order):
    """Keep ordinary refunds off an original payment subject to an approved waiver."""
    from .main_order_waiver import has_partial_waivers, has_pending_waiver

    if has_pending_waiver(order):
        raise RefundError('本单已有待处理的免单，请沿原审批办理', code='REFUND_REQUEST_CONFLICT')
    if has_partial_waivers(order):
        raise RefundError('本单已有部分免单，请先核对原审批和可退金额', code='REFUND_REQUEST_CONFLICT')


@transaction.atomic
def apply_admin_refund(order_id,*,reason,operator,operator_account,refund_amount=None,client_request_id=None,plan_token=None,notify=True,
                       refund_amount_units=None,book_admitted=False, gift_case_id=None, gift_direct_request=None):
    from .points_service_payment import needs_integrated_processing
    candidate = Order.objects.filter(pk=order_id).first()
    formal_enabled = getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True
    prestart_points = bool((formal_enabled or getattr(settings, 'SERVICE_POINTS_ASSIGNED_CANCEL_ENABLED', False))
        and candidate and candidate.status in (Order.Status.PENDING, Order.Status.GRABBED)
        and candidate.payment_status == Order.PaymentStatus.PAID
        and needs_integrated_processing(candidate))
    formal_assigned = prestart_points and formal_enabled
    points_book_admitted = book_admitted
    if prestart_points and not points_book_admitted and not candidate.aftersales.exists():
        from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
        try:
            admit_wallet_write()
            points_book_admitted = True
        except WalletBookWritePaused:
            # A request already in flight can have committed while the pause drained writers.
            if (not isinstance(client_request_id, str) or not client_request_id
                    or not OrderRefund.objects.filter(order=candidate, client_request_id=client_request_id).exists()):
                raise
            formal_assigned = False
    if formal_assigned:
        lock_payroll_if_enabled()
        current = Order.objects.select_for_update().get(pk=order_id)
        if current.status == Order.Status.GRABBED and current.payment_status == Order.PaymentStatus.PAID:
            from .points_business_access import service_order
            with service_order(order_id, phase='assignment'):
                return _apply_admin_refund(order_id, reason=reason, operator=operator, operator_account=operator_account,
                    refund_amount=refund_amount, client_request_id=client_request_id, plan_token=plan_token, notify=notify,
                    refund_amount_units=refund_amount_units, points_book_admitted=points_book_admitted)
    return _apply_admin_refund(order_id, reason=reason, operator=operator, operator_account=operator_account,
        refund_amount=refund_amount, client_request_id=client_request_id, plan_token=plan_token, notify=notify,
        refund_amount_units=refund_amount_units, points_book_admitted=points_book_admitted, gift_case_id=gift_case_id,
        gift_direct_request=gift_direct_request)


def _apply_admin_refund(order_id,*,reason,operator,operator_account,refund_amount=None,client_request_id=None,plan_token=None,notify=True,
                        refund_amount_units=None,points_book_admitted=False, gift_case_id=None, gift_direct_request=None):
    from .services import refund_to_customer,refresh_escort_status
    from .state_machine import transition,log_only
    from .notifier import notify_order_update
    lock_payroll_if_enabled()
    order = Order.objects.select_for_update().get(pk=order_id)
    from wallet.store_card_payment import is_card_principal_order, return_locked_order_principal
    card_order = is_card_principal_order(order)
    verify_wallet_book = settings.WALLET_BOOK_WRITE_GATE_ENABLED
    if verify_wallet_book:
        operator_account = ClubAccount.objects.filter(pk=operator_account.pk, business_cycle=operator_account.business_cycle,
            account_type=ClubAccount.AccountType.STAFF).first() if (
                operator_account and operator_account._state.db == transaction.get_connection().alias) else None
    if not authorized_refund(operator_account):
        if verify_wallet_book:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('退款权限已变化，请重新登录核对')
        raise RefundError('仅有退款权限的后台账号可操作退款')
    refund_amount = refund_amount_in_order_units(order, refund_amount, client_request_id, units=refund_amount_units)
    from .models import OrderPlatformSubsidy
    zero_subsidy = bool(order.amount == 0 and OrderPlatformSubsidy.objects.filter(order=order).exists())
    if zero_subsidy and (refund_amount is None or type(refund_amount) is int and refund_amount == 0
                         or refund_amount == '0'):
        refund_amount = None
    if verify_wallet_book and gift_direct_request is not None and order.is_gift_snapshot and isinstance(client_request_id, str):
        from .direct_gift_refund import DirectGiftRefundReplayNeeded, requires_direct_recovery
        committed = order.refund_records.select_related('customer_transaction').filter(client_request_id=client_request_id).first()
        if committed and requires_direct_recovery(order, committed):
            raise DirectGiftRefundReplayNeeded()
    replayed = replay_refund(order,client_request_id,refund_amount,reason,operator_account=operator_account,
                            verify_legacy_prestart=verify_wallet_book, case_id=gift_case_id)
    if replayed:
        if card_order:
            current_refund_staff(operator_account)
            order._refund_replayed = True
            return order
        if zero_subsidy:
            from .subsidy_wallet import requires_native_subsidy
            if requires_native_subsidy(order):
                from .subsidy_prestart_cancel import verify_native_cancellation
                verify_native_cancellation(replayed)
        from django.core.exceptions import ValidationError as DjangoValidationError
        from .referral_refund_funding import verify_replay
        try:
            verify_replay(replayed)
        except (DjangoValidationError, SettlementError) as exc:
            raise RefundError('推荐佣金退款凭据不一致，请先核对', code='REFUND_RECEIPT_REVIEW') from exc
        from .points_service_payment import needs_integrated_processing
        if needs_integrated_processing(order):
            from rest_framework.exceptions import ValidationError
            from .points_service_refund import points_cutover_refund_ids, verify_refund_history_locked
            if (replayed.operator_account_id != operator_account.pk
                    and replayed.pk in points_cutover_refund_ids([replayed])):
                raise RefundError('请使用原经办账号核对退款', code='REFUND_REQUEST_CONFLICT')
            try:
                from .points_prestart_cancel_funding import verify_replay_locked as verify_cancel_funding_replay
                verify_cancel_funding_replay(replayed)
                verify_refund_history_locked(replayed.pk)
            except (ValidationError, DjangoValidationError, SettlementError) as exc:
                raise RefundError('积分退款凭据不一致，请先核对', code='REFUND_RECEIPT_REVIEW') from exc
        order._refund_replayed = True
        return order
    if order.payment_status not in Order.PAID_STATES or order.status == 'CANCELLED':
        raise RefundError('订单当前没有可退余额')
    reject_pending_waiver_refund(order)
    if card_order:
        if gift_case_id is not None or not isinstance(client_request_id, str) or not client_request_id.strip():
            raise RefundError('原卡退款须提供原单和退款操作凭证', code='REFUND_INVALID_REQUEST')
        if verify_wallet_book and not points_book_admitted:
            from wallet.book_write_gate import WalletBookGateUnavailable
            raise WalletBookGateUnavailable()
        from .financial_lock import lock_order_money
        lock_order_money()
        payment, card = _card_prestart_refund_basis(order, refund_amount, lock=True)
        if plan_token:
            try:
                plan = signing.loads(plan_token, salt=PLAN_SALT, max_age=600) if isinstance(plan_token, str) else None
            except signing.BadSignature:
                plan = None
            if plan != _card_refund_plan(order, payment):
                raise RefundError('原卡退款方案已变化，请刷新后核对', code='REFUND_PLAN_CHANGED')
        actor = current_refund_staff(operator_account)

        def return_principal(locked):
            from .platform_service_fee_cancellation import CANCELLATION_MARKER
            effects = ({CANCELLATION_MARKER: {'card_payment_id': payment.pk}}
                       if settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED else {})
            refund = OrderRefund.objects.create(order=locked, amount=locked.amount, reason=reason, benefit_effects=effects,
                operator=operator, operator_account=actor, client_request_id=client_request_id,
                request_fingerprint=request_fingerprint(locked.amount, reason))
            try:
                return_locked_order_principal(refund, payment, card)
            except ValueError as exc:
                raise RefundError(str(exc), code='REFUND_RECEIPT_REVIEW') from exc
            locked.cancel_reason = reason
            locked.payment_status = Order.PaymentStatus.REFUNDED
            locked.refunded_at = timezone.now()

        order = transition(order.pk, Order.Status.CANCELLED, operator=operator, operator_account=actor,
            action='REFUND', reason=reason, side_effect=return_principal,
            update_fields=['cancel_reason', 'payment_status', 'refunded_at'])
        refresh_escort_status(provider_ids=[order.provider_id], account_ids=[order.provider_account_id],
                              exclude_order_ids=[order.pk])
        if settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
            from .platform_service_fee_card import record_card_fee
            record_card_fee(order, cancellation=order.refund_records.get())
        schedule_refund_notices(order, order.amount, partial=False, original_card=True)
        if notify:
            transaction.on_commit(lambda: notify_order_update(order))
        return order
    if order.status == Order.Status.PENDING:
        from .grab_customer_review import PendingGrabCancellationReview, require_no_pending_review
        from .grab_round_facts import GrabRoundReviewRequired, latest_round_state
        try:
            latest_round_state(order.pk, seats=order.required_provider_count, lock=True)
            require_no_pending_review(order.pk)
        except GrabRoundReviewRequired as exc:
            raise RefundError(str(exc), code='GRAB_ROUND_REVIEW') from exc
        except PendingGrabCancellationReview as exc:
            raise RefundError(str(exc), code='GRAB_CANCEL_REVIEW_PENDING') from exc
    if zero_subsidy and order.status == Order.Status.GRABBED:
        if refund_amount is not None or plan_token:
            raise RefundError('安全箱服务前取消不产生钱包退款，请核对原券')
        from .subsidy_prestart_cancel import capture_locked, finish_locked
        facts = capture_locked(order)
        def cancel_safety_box(locked):
            refund = refund_to_customer(locked, reason=reason, operator=operator, operator_account=operator_account,
                refund_amount=None, client_request_id=client_request_id)
            finish_locked(locked, refund, facts)
            locked.cancel_reason = reason
        order = transition(order.pk, Order.Status.CANCELLED, operator=operator, operator_account=operator_account,
            action='REFUND', reason=reason, side_effect=cancel_safety_box,
            update_fields=['cancel_reason', 'payment_status', 'refunded_at'])
        refresh_escort_status(provider_ids=[order.provider_id, *order.providers.values_list('provider_id', flat=True)],
            account_ids=[order.provider_account_id, *order.providers.values_list('provider_account_id', flat=True)],
            exclude_order_ids=[order.pk])
        from .services import push_message_safe
        transaction.on_commit(lambda: push_message_safe(recipient_id=order.customer_id,
            recipient_account_id=order.customer_account_id, recipient_business_cycle=order.business_cycle,
            require_cycle=True, title='订单已取消', preview='订单已取消，原安全箱券已退回。',
            msg_type='ORDER', related_order_id=order.pk))
        if facts['provider_cycle']:
            transaction.on_commit(lambda: push_message_safe(recipient_id=order.provider_id,
                recipient_account_id=order.provider_account_id, recipient_business_cycle=facts['provider_cycle'],
                require_cycle=True, title='订单已取消', preview='服务开始前订单已取消，本单不产生补贴收益。',
                msg_type='ORDER', related_order_id=order.pk))
        if notify:
            transaction.on_commit(lambda: notify_order_update(order))
        return order
    amount = parse_refund_amount(refund_amount,order.amount-order.refunded_amount())
    from .points_service_payment import needs_integrated_processing
    from .points_business_access import permits as points_permits
    from .models import Reservation
    if (needs_integrated_processing(order)
            and Reservation.objects.filter(order=order, status=Reservation.Status.CONVERTED).exists()
            and (points_permits(order, phase='assignment', kind='service')
                 or getattr(settings, 'SERVICE_POINTS_RESERVATION_CANCEL_TESTING', False))):
        if amount != order.amount or plan_token:
            raise RefundError('预约未开始时仅支持按原支付构成全额退款')
        from .points_reserved_cancel import refund_locked
        def effect(locked):
            refund_locked(locked, reason=reason, operator=operator, operator_account=operator_account,
                          request_id=client_request_id)
            locked.cancel_reason = reason
        order = transition(order.pk, Order.Status.CANCELLED, operator=operator, operator_account=operator_account,
            action='REFUND', reason=reason, side_effect=effect,
            update_fields=['cancel_reason', 'payment_status', 'refunded_at'])
        evidence_id = getattr(order, '_reservation_cancel_funding_evidence_id', None)
        if evidence_id:
            from django.db import DatabaseError
            from rest_framework.exceptions import ValidationError
            from .models import ReservationPointsCancelFundingEvidence
            from .reservation_cancel_funding import verify_locked
            try:
                verify_locked(ReservationPointsCancelFundingEvidence.objects.get(pk=evidence_id))
            except (ValidationError, DatabaseError) as exc:
                raise RefundError('预约退款补资释放凭证待核对') from exc
        refresh_escort_status(provider_ids=[order.provider_id, *order.providers.values_list('provider_id', flat=True)],
            account_ids=[order.provider_account_id, *order.providers.values_list('provider_account_id', flat=True)],
            exclude_order_ids=[order.pk])
        schedule_refund_notices(order, amount, partial=False)
        if notify:
            transaction.on_commit(lambda: notify_order_update(order))
        return order
    if (needs_integrated_processing(order) and order.status == Order.Status.GRABBED
            and (points_permits(order, phase='assignment', kind='service')
                 or getattr(settings, 'SERVICE_POINTS_ASSIGNED_CANCEL_ENABLED', False))):
        if getattr(settings, 'WALLET_BOOK_WRITE_GATE_ENABLED', False) and not points_book_admitted:
            from wallet.book_write_gate import WalletBookGateUnavailable
            raise WalletBookGateUnavailable()
        if amount != order.amount:
            raise RefundError('未开始的积分订单仅支持按原支付构成全额退款')
        from .points_assigned_cancel import refund_locked
        def effect(locked):
            refund_locked(locked, reason=reason, operator=operator, operator_account=operator_account,
                          request_id=client_request_id, plan_token=plan_token)
            locked.cancel_reason = reason
        order = transition(order.pk, Order.Status.CANCELLED, operator=operator, operator_account=operator_account,
            action='REFUND', reason=reason, side_effect=effect,
            update_fields=['cancel_reason', 'payment_status', 'refunded_at'])
        refresh_escort_status(provider_ids=[order.provider_id, *order.providers.values_list('provider_id', flat=True)],
            account_ids=[order.provider_account_id, *order.providers.values_list('provider_account_id', flat=True)],
            exclude_order_ids=[order.pk])
        schedule_refund_notices(order, amount, partial=False)
        if notify:
            transaction.on_commit(lambda: notify_order_update(order))
        return order
    partial = amount < order.amount-order.refunded_amount()
    if order.is_gift_snapshot and order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED and gift_case_id is None:
        from .direct_gift_refund import is_admin_refund_path
        from .gift_wallet_evidence import gift_refund_uses_hundredths, gift_wallet_units
        if (gift_wallet_units(order) == LEGACY_COIN_UNITS and not is_admin_refund_path(gift_direct_request, order)
                and gift_refund_uses_hundredths(order)):
            raise RefundError('请从原后台订单或售后入口办理礼物余款', code='REFUND_CASE_REQUIRED')
    kwargs = dict(reason=reason,operator=operator,operator_account=operator_account,allow_settled_recovery=True,
                  plan_token=plan_token,refund_amount=amount,client_request_id=client_request_id, gift_case_id=gift_case_id)
    if verify_wallet_book:
        kwargs['before_post'] = lambda: current_refund_staff(operator_account)
    if partial:
        if order.status != 'COMPLETED' or not posted_settlement(order):
            raise RefundError('仅已结算完成订单支持部分退款',code='REFUND_PARTIAL_UNSETTLED')
        refund_to_customer(order,**kwargs)
        order.save(update_fields=['payment_status','refunded_at','updated_at'])
        log_only(order,action='REFUND',operator=operator,operator_account=operator_account,reason=reason)
    else:
        refund = None
        def effect(locked):
            nonlocal refund
            refund = refund_to_customer(locked,**kwargs)
            locked.cancel_reason = reason
        order = transition(order.pk,'CANCELLED',operator=operator,operator_account=operator_account,action='REFUND',
            reason=reason,side_effect=effect,allow_settled_refund=True,
            update_fields=['cancel_reason','payment_status','refunded_at'])
        from .precise_discount_funding_release import cancelled, post_locked
        if refund and cancelled(order):
            post_locked(order, refund)
        from .platform_service_fee_cancellation import record_full_cancellation
        record_full_cancellation(order)
        from .staff_assigned_refund import KEY as STAFF_WINNER
        from .legacy_funding_refunds import PRECISE_EVIDENCE_KEY
        if refund and STAFF_WINNER in refund.benefit_effects.get(PRECISE_EVIDENCE_KEY, {}):
            seats = dict(order.providers.values_list('provider_account_id', 'provider_business_cycle'))
            current = ClubAccount.objects.filter(pk__in=seats, is_active=True, can_login=True,
                license_membership_active=True).values_list('pk', 'business_cycle')
            refresh_escort_status(account_ids=[pk for pk, cycle in current if cycle == seats[pk]], exclude_order_ids=[order.pk])
        else:
            refresh_escort_status(provider_ids=[order.provider_id,*order.providers.values_list('provider_id',flat=True)],
                account_ids=[order.provider_account_id,*order.providers.values_list('provider_account_id',flat=True)],exclude_order_ids=[order.pk])
    if gift_case_id is None:
        if order.is_gift_snapshot and client_request_id:
            from .gift_wallet_evidence import GIFT_REFUND_CUTOVER
            gift_refund = order.refund_records.get(client_request_id=client_request_id)
            cutover = gift_refund.benefit_effects.get(GIFT_REFUND_CUTOVER)
            if cutover and cutover.get('direct') is True:
                from .direct_gift_refund import record_remainder
                record_remainder(gift_direct_request, order, gift_refund, operator_account)
        schedule_refund_notices(order, amount, partial=partial)
    if notify:
        transaction.on_commit(lambda:notify_order_update(order))
    return order


def _exact_refund_ids(refund_ids):
    """Exact-refund id set for the given refund primary keys."""
    from .models import NegotiationExecution
    return set(NegotiationExecution.objects.filter(refund_id__in=refund_ids).filter(
        Q(proposal__precise_basis__commissioned_full_refund__isnull=False)
        | Q(proposal__precise_basis__partial_refund__isnull=False)
        | Q(shares__coin_units_per_coin=COIN_HUNDREDTHS)
    ).values_list('refund_id', flat=True))


def prepare_provider_refund_evidence(orders, account):
    """Batch the requesting provider's refund evidence for a list response."""
    if not account or account.account_type != 'PROVIDER':
        return
    from django.db.models import Prefetch, Q, prefetch_related_objects
    from club_accounts.models import LegacyAccountMap
    from .models import RefundRecoveryLine

    orders = [order for order in orders if order and list(order.refund_records.all())]
    for start in range(0, len(orders), 200):
        chunk = orders[start:start + 200]
        recoveries = RefundRecoveryLine.objects.select_related('wallet', 'reversal_transaction', 'original_transaction')
        prefetch_related_objects(chunk, Prefetch('refund_records__recovery_lines', queryset=recoveries), 'precise_settlement')
        ids = [order.pk for order in chunk]
        legacy_user = LegacyAccountMap.objects.filter(account_id=account.pk).values('legacy_user_id')
        wallets = list(Wallet.objects.filter(Q(account_id=account.pk) |
            Q(account_id__isnull=True, user_id__in=legacy_user)))
        by_id = {wallet.pk: wallet for wallet in wallets}
        owned_by_order = defaultdict(set)
        for order_id, wallet_id in Transaction.objects.filter(order_id__in=ids, wallet_id__in=by_id).values_list('order_id', 'wallet_id').distinct():
            owned_by_order[order_id].add(wallet_id)
        incomes = defaultdict(list)
        for tx in Transaction.objects.filter(order_id__in=ids, wallet_id__in=by_id,
                status='SUCCESS', tx_type__in=['INCOME', 'GIFT']).select_related('reversal_of'):
            incomes[tx.order_id].append(tx)
        frozen = defaultdict(int)
        for hold in IncomeHold.objects.filter(wallet_id__in=by_id, income_transaction__order_id__in=ids,
                released_at__isnull=True, cancelled_at__isnull=True).values('wallet_id', 'income_transaction__order_id', 'amount', 'recovered_amount'):
            order_id = hold['income_transaction__order_id']
            if hold['wallet_id'] in owned_by_order[order_id]:
                frozen[order_id] += hold['amount'] - hold['recovered_amount']
        exact_ids = _exact_refund_ids([record.pk for order in chunk for record in order.refund_records.all()])
        for order in chunk:
            order._provider_refund_evidence = {
                'account_id': account.pk, 'wallet_ids': set(by_id),
                'wallets': [by_id[pk] for pk in owned_by_order[order.pk]],
                'income': incomes[order.pk], 'frozen': frozen[order.pk],
                'exact_refund_ids': exact_ids & {record.pk for record in order.refund_records.all()},
            }


def _unlinked_dual_hourly_refund_ids(order, rows):
    from wallet.models import IdempotencyKey
    from .early_completion_hours import DUAL_REFUND_SCOPE

    store = current_store()
    if not store or order._state.db != store.database_alias:
        return set()
    by_id = {row.pk: row for row in rows if row._state.db == store.database_alias
             and row.order_id == order.pk and row.operator_account_id and row.client_request_id and row.request_fingerprint}
    if not by_id:
        return set()

    receipts = list(IdempotencyKey.objects.filter(
        scope=DUAL_REFUND_SCOPE, account_id__in={row.operator_account_id for row in by_id.values()},
        request_id__in={row.client_request_id for row in by_id.values()},
    ))
    if not receipts:
        return set()
    fingerprints = {(actor, hashlib.sha256(f'{order.pk}:{number}:{cycle}'.encode()).hexdigest())
                    for actor, number, cycle in order.dual_hourly_agreements.filter(seat__number__in=(1, 2))
                    .values_list('seat__provider_account_id', 'seat__number', 'seat__provider_business_cycle')}
    found = set()
    for receipt in receipts:
        refund_id = receipt.response.get('refund_id') if isinstance(receipt.response, dict) else None
        row = by_id.get(refund_id) if type(refund_id) is int else None
        if (row and (receipt.account_id, receipt.request_id, receipt.request_fingerprint)
                == (row.operator_account_id, row.client_request_id, row.request_fingerprint)
                and (receipt.account_id, receipt.request_fingerprint) in fingerprints):
            found.add(row.pk)
    return found


def _dual_hourly_summary_credits(order, rows):
    from django.core.exceptions import ObjectDoesNotExist
    from rest_framework.exceptions import ValidationError
    from .early_completion_hours import DUAL_REFUND_PROOF, HOURLY_UNITS, verify_dual_hourly_refund
    from .models import DualHourlyAgreement

    # A surviving marker or agreement link identifies the row even when the proof is damaged.
    candidates = {row.pk for row in rows
                  if isinstance(row.benefit_effects, dict) and DUAL_REFUND_PROOF in row.benefit_effects}
    if order.escort_mode == Order.EscortMode.DOUBLE and order.price_unit_snapshot in HOURLY_UNITS:
        candidates.update(DualHourlyAgreement.objects.filter(refund_id__in=[row.pk for row in rows])
                          .values_list('refund_id', flat=True))
        candidates.update(_unlinked_dual_hourly_refund_ids(order, [row for row in rows if row.pk not in candidates]))
    credits = {}
    for row in rows:
        if row.pk not in candidates:
            continue
        try:
            verify_dual_hourly_refund(order, row)
        except (ObjectDoesNotExist, SettlementError, ValidationError, ValueError):
            credits[row.pk] = None
        else:
            credits[row.pk] = row.customer_transaction
    return credits


@with_verification_scope
def refund_summary(order,*,detailed=False,account=None,customer_owner=False,provider_owner=False,include_coupon_results=False,shared_cache=None):
    rows = sorted(order.refund_records.all(), key=lambda row: (row.created_at, row.pk), reverse=True)
    dual_hourly_credits = _dual_hourly_summary_credits(order, rows)
    unverified_dual = {pk for pk, credit in dual_hourly_credits.items() if credit is None}
    provider = bool(account and account.account_type == 'PROVIDER')
    hidden_scoped_refunds = False
    if provider and not detailed:
        # A scoped negotiation is private to the affected participant.  The
        # other teammate may still see their own service and settlement, but
        # not the customer's refund amount or the other person's reason.
        marked = [row.pk for row in rows if row.pk not in unverified_dual
                  and isinstance(row.benefit_effects, dict) and row.benefit_effects.get('negotiation_execution_version') == 1]
        if marked:
            from .models import NegotiationExecutionShare
            own_refunds = set(NegotiationExecutionShare.objects.filter(
                execution__refund_id__in=marked, account_id=account.pk).values_list('execution__refund_id', flat=True))
            hidden_scoped_refunds = any(pk not in own_refunds for pk in marked)
            rows = [row for row in rows if row.pk not in marked or row.pk in own_refunds]
        # Points negotiations use distinct posting evidence.  Never expose
        # another teammate's reason or amount through the generic summary.
        from .points_service_payment import display_has_points, needs_integrated_processing
        has_points = (display_has_points if hasattr(order, '_display_points_evidence')
                      else needs_integrated_processing)
        if rows and has_points(order):
            from .models import PointsNegotiationPosting, PointsNegotiationPostingShare
            from stores.db import connection
            with connection.cursor() as cursor:
                tables = set(db_schema.table_names(connection, cursor))
            required = {PointsNegotiationPosting._meta.db_table, PointsNegotiationPostingShare._meta.db_table}
            own = set()
            if required.issubset(tables):
                own = set(PointsNegotiationPostingShare.objects.filter(account_id=account.pk,
                    posting__points_refund__refund_id__in=[row.pk for row in rows])
                    .values_list('posting__points_refund__refund_id', flat=True))
            hidden_scoped_refunds = hidden_scoped_refunds or any(row.pk not in own for row in rows)
            rows = [row for row in rows if row.pk in own]
    if not rows:
        return None
    if shared_cache is None:
        shared_cache = {}
    prefetch_related_objects(
        rows,
        Prefetch('recovery_lines', queryset=RefundRecoveryLine.objects.select_related(
            'wallet', 'reversal_transaction', 'original_transaction')),
        'customer_transaction',
        'negotiation_execution',
        'negotiation_execution__proposal',
        'negotiation_execution__customer_transaction',
    )
    owner_account_map = shared_cache.setdefault('_refund_owner_account_map', {})
    missing_user_ids = {
        recovery.wallet.user_id
        for row in rows for recovery in row.recovery_lines.all()
        if recovery.wallet is not None and not recovery.wallet.account_id and recovery.wallet.user_id not in owner_account_map
    }
    if missing_user_ids:
        from club_accounts.models import LegacyAccountMap
        found_users = dict(LegacyAccountMap.objects.filter(
            legacy_user_id__in=missing_user_ids,
        ).values_list('legacy_user_id', 'account_id'))
        for user_id in missing_user_ids:
            owner_account_map[user_id] = found_users.get(user_id)
    shared_rows = [row for row in rows if row.pk not in unverified_dual]
    gift_proof = None
    precise_gift = False
    if order.is_gift_snapshot:
        from .gift_wallet_evidence import gift_uses_exact_refund_evidence, precise_gift_history
        precise_gift = gift_uses_exact_refund_evidence(order)
        if precise_gift:
            gift_proof = precise_gift_history(order)
    gift_credits = {item.refund.pk: item.refund.customer_transaction for item in gift_proof.recoveries} if gift_proof else {}
    evidence = getattr(order, '_provider_refund_evidence', None)
    if evidence and (not provider or evidence['account_id'] != account.pk):
        evidence = None
    records,all_lines = [],[]
    funding_by_refund = {}
    if detailed:
        from .models import ReferralRefundFunding
        funding_by_refund = {item.refund_id: item for item in ReferralRefundFunding.objects.filter(refund__in=rows)}
    legacy_provider_ids = set()
    if provider and any(row.negotiated_allocation for row in shared_rows):
        from club_accounts.models import LegacyAccountMap
        legacy_provider_ids = set(LegacyAccountMap.objects.filter(account_id=account.pk).values_list('legacy_user_id', flat=True))
    from .legacy_funding_refunds import requires_proof, verify_posted as mixed_return_posted
    from .legacy_negotiation_wallet import requires_proof as requires_cutover_proof, verified_wallet_credit
    from .main_order_waiver import DUAL_PROOF, PARTIAL_PROOF, read_waiver_credit, waiver_evidence
    from .points_service_refund import points_cutover_refund_ids, verify_refund_history_locked
    from .points_native_transfer_refund import applies as native_points_transfer
    from .points_native_transfer_recovery import KEY as NATIVE_POINTS_RECOVERY
    from .precise_discount import requires_proof as requires_discount_proof, verify_prestart_return
    from .precise_negotiation import requires_discount_refund_proof

    row_ids = [row.pk for row in rows]
    if provider and evidence and not detailed and 'exact_refund_ids' in evidence:
        exact_refund_ids = evidence['exact_refund_ids'] & set(row_ids)
    else:
        exact_refund_ids = _exact_refund_ids(row_ids)
    cutover_points_ids = points_cutover_refund_ids(shared_rows) if detailed or customer_owner else set()
    precise_recovery = False
    gift_history_unavailable = precise_gift and gift_proof is None
    prestart_discount = not order.in_service_at and requires_discount_proof(order, getattr(order, 'precise_settlement', None))
    for row in rows:
        rounding = (gift_proof.rounding if gift_proof and gift_proof.rounding
                    and gift_proof.rounding.refund_id == row.pk else None)
        deposit = (gift_proof.deposit if gift_proof and gift_proof.deposit
                   and gift_proof.deposit.deficit.refund_id == row.pk else None)
        item = {'id':row.pk,'amount':row.amount,'created_at':row.created_at,'reason':row.reason,'client_request_id':row.client_request_id}
        if row.pk in unverified_dual:
            item['amount'] = None
            if detailed or customer_owner:
                item['wallet_credit'] = None
            if detailed:
                item.update(recovered_amount=None, benefit_effects=None, negotiated_allocation=[],
                            recovery_lines=[], referral_store_funding=None)
            elif provider:
                item.update(recovered_amount=None, referral_recovered_amount=None)
            records.append(item)
            continue
        effects = row.benefit_effects if isinstance(row.benefit_effects, dict) else {}
        exact_waiver = PARTIAL_PROOF in effects or DUAL_PROOF in effects
        waiver_credit = read_waiver_credit(row) if exact_waiver and (detailed or customer_owner) else None
        allocations = row.negotiated_allocation if isinstance(row.negotiated_allocation, list) else []
        discount_refund = requires_discount_refund_proof(row)
        native_recovery = (row.recovered_amount or NATIVE_POINTS_RECOVERY in effects or
                           row.recovered_coin_units_per_coin == COIN_HUNDREDTHS) and native_points_transfer(order)
        commissioned = native_recovery or discount_refund or row.pk in exact_refund_ids or row.recovered_coin_units_per_coin == COIN_HUNDREDTHS or any(
            isinstance(allocation, dict) and allocation.get('coin_units_per_coin') == COIN_HUNDREDTHS
            for allocation in allocations)
        exact = None
        native_share = None
        if commissioned:
            precise_recovery = True
            if not native_recovery:
                from wallet.settlement_display import _precise_refunded_share
                exact = _precise_refunded_share(order)
            if exact and (exact.execution.refund_id != row.pk or exact.coin_units_per_coin != COIN_HUNDREDTHS):
                exact = None
            if detailed or customer_owner:
                tx = exact.execution.customer_transaction if exact else None
                item['wallet_credit'] = ({'amount': tx.amount, 'coin_units_per_coin': tx.coin_units_per_coin,
                                          'transaction_id': tx.pk} if tx else None)
        if (detailed or customer_owner) and requires_proof(row, order):
            try:
                credit = mixed_return_posted(row)
            except RefundError:
                item['wallet_credit'] = None
            else:
                item['wallet_credit'] = {'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
                                         'transaction_id': credit.pk}
        if (detailed or customer_owner) and requires_cutover_proof(row):
            from rest_framework.exceptions import ValidationError
            try:
                credit = verified_wallet_credit(row)
            except ValidationError:
                item['wallet_credit'] = None
            else:
                item['wallet_credit'] = {'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
                                         'transaction_id': credit.pk}
        if row.pk in cutover_points_ids or (provider and native_recovery):
            from rest_framework.exceptions import ValidationError
            try:
                with transaction.atomic():
                    posted = verify_refund_history_locked(row.pk)
                    credit = posted.coin_transaction
                    if native_recovery:
                        native_share = posted.negotiation_posting.shares.get()
            except ValidationError:
                if detailed or customer_owner:
                    item.update(wallet_credit=None, points_return_hundredths=None)
            else:
                if detailed or customer_owner:
                    item['points_return_hundredths'] = posted.points_hundredths
                    if credit:
                        item['wallet_credit'] = {'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
                                                 'transaction_id': credit.pk}
                    else:
                        item.pop('wallet_credit', None)
                        item['points_ledger_id'] = posted.points_ledger_id
        from engagement.default_funding_refunds import requires_staff_prestart_proof, verify_staff_prestart_refund
        if (detailed or customer_owner) and requires_staff_prestart_proof(row, order):
            from rest_framework.exceptions import ValidationError
            try:
                credit = verify_staff_prestart_refund(row, order)
            except ValidationError:
                item['wallet_credit'] = None
            else:
                item['wallet_credit'] = {'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
                                         'transaction_id': credit.pk}
        if precise_gift and (detailed or customer_owner):
            credit = gift_credits.get(row.pk)
            item['wallet_credit'] = ({'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
                                      'transaction_id': credit.pk} if credit else None)
        if exact_waiver and (detailed or customer_owner):
            item['wallet_credit'] = ({
                'amount': waiver_credit.amount, 'coin_units_per_coin': waiver_credit.coin_units_per_coin,
                'transaction_id': waiver_credit.pk,
            } if waiver_credit else None)
        prestart_discount_verified = False
        if prestart_discount and (detailed or customer_owner or include_coupon_results):
            try:
                verify_prestart_return(order, row)
            except SettlementError:
                if detailed or customer_owner:
                    item['wallet_credit'] = None
            else:
                prestart_discount_verified = True
        if include_coupon_results or (account and account.account_type == 'BOSS' and (account.pk == order.customer_account_id or customer_owner)):
            # Only events explicitly recorded at refund time are exposed;
            # old refunds have no reliable coupon-to-order link after restoration.
            if discount_refund:
                verified_discount = exact and exact.execution.proposal.precise_basis.get('ordinary_discount')
                item['coupon_results'] = effects.get('order_coupon_results') if verified_discount else None
            elif prestart_discount:
                item['coupon_results'] = effects.get('order_coupon_results') if prestart_discount_verified else None
            elif 'order_coupon_results' in effects:
                item['coupon_results'] = effects['order_coupon_results']
            if effects.get('subsidy_negotiated'):
                item['safety_box_replenishment'] = 'SETTLED' if order.settled_at else 'WAITING_SETTLEMENT'
            if effects.get('gift_claim_results'):
                item['gift_claim_results'] = effects['gift_claim_results']
            if effects.get('gift_rights_preserved'):
                item['gift_rights_preserved'] = True
        naming = effects.get('gift_naming')
        if naming and account and (account.pk in (order.customer_account_id, order.provider_account_id) or customer_owner or provider_owner):
            item['gift_naming_result'] = {'expires_at': naming['expires_at']}
            if naming.get('preserved'):
                item['gift_naming_result']['preserved'] = True
            else:
                item['gift_naming_result']['remaining_paid_grants'] = naming['remaining_paid_grants']
        lines = []
        if (detailed or provider) and not gift_history_unavailable:
            recovery_lines = row.recovery_lines.all()
            if 'recovery_lines' not in getattr(row, '_prefetched_objects_cache', {}):
                recovery_lines = recovery_lines.select_related('wallet', 'reversal_transaction', 'original_transaction')
            lines = list(recovery_lines)
        if detailed:
            precise_share = native_share or exact
            item.update(recovered_amount=(precise_share.wallet_deduction + precise_share.deposit_deduction if precise_share else None)
                if commissioned else (None if gift_history_unavailable else row.recovered_amount),
                benefit_effects=row.benefit_effects, negotiated_allocation=row.negotiated_allocation,
                recovery_lines=[{'original_transaction_id':r.original_transaction_id,'reversal_transaction_id':r.reversal_transaction_id,
                'wallet_id':r.wallet_id,'account_id':owner_account_id(r.wallet, account_map=owner_account_map),'tx_type':r.reversal_transaction.tx_type,'amount':r.amount,
                'coin_units_per_coin':r.reversal_transaction.coin_units_per_coin,'source':r.source} for r in lines])
            if commissioned:
                item['recovered_coin_units_per_coin'] = COIN_HUNDREDTHS
                if precise_share and (native_share or precise_share.deposit_deduction):
                    item.update(wallet_deduction=precise_share.wallet_deduction, deposit_deduction=precise_share.deposit_deduction)
                if native_share:
                    item['pending_deduction'] = native_share.pending_deduction
            if exact_waiver:
                item['recovered_amount'] = row.recovered_amount if waiver_credit else None
                if waiver_credit:
                    proof = waiver_evidence(row)
                    item.update(pending_deduction=proof['pending_deduction'], wallet_deduction=proof['wallet_deduction'],
                                deposit_deduction=proof['deposit_deduction'],
                                deduction_coin_units_per_coin=proof['coin_units_per_coin'])
            funding = funding_by_refund.get(row.pk)
            item['referral_store_funding'] = ({'amount': funding.amount, 'coin_units_per_coin': LEGACY_COIN_UNITS,
                'allocation_id': funding.pk, 'receipt_id': funding.receipt_id} if funding and not gift_history_unavailable else None)
            if rounding:
                item['rounding_to_store'] = rounding.evidence()
            if deposit:
                item.update(cash_deposit_funding=deposit.evidence(), deposit_deduction=deposit.credit.amount,
                            wallet_deduction=deposit.credit.balance_before, deduction_coin_units_per_coin=COIN_HUNDREDTHS)
            all_lines.extend(item['recovery_lines'])
        elif provider and commissioned:
            precise_share = native_share or exact
            mine = precise_share if precise_share and precise_share.account_id == account.pk else None
            item.update(recovered_amount=mine.wallet_deduction + mine.deposit_deduction if mine else None,
                referral_recovered_amount=0 if mine else None,
                negotiated_provider_burden=mine.burden if mine else None,
                negotiated_provider_retained=mine.retained_income if mine else None,
                net_income=((mine.retained_income if getattr(mine, 'settled_at', None) else 0) - mine.wallet_deduction)
                if mine else None)
            if mine and mine.deposit_deduction:
                item.update(wallet_deduction=mine.wallet_deduction, deposit_deduction=mine.deposit_deduction)
            if mine and native_share:
                item['pending_deduction'] = native_share.pending_deduction
        elif provider:
            if rounding and rounding.debit.wallet.account_id == account.pk:
                item['rounding_to_store_amount'] = rounding.credit.amount
            if deposit and deposit.credit.wallet.account_id == account.pk:
                credit = deposit.credit
                item.update(deposit_deduction=credit.amount, wallet_deduction=credit.balance_before)
            own_income = [r for r in lines if r.reversal_transaction.tx_type in ('INCOME','GIFT') and
                          (r.wallet_id in evidence['wallet_ids'] if evidence is not None else owner_account_id(r.wallet) == account.pk)]
            item['recovered_amount'] = item['referral_recovered_amount'] = 0
            for line in own_income:
                key = ('referral_recovered_amount' if line.original_transaction.remark.startswith(('推荐分佣：', '礼物推荐分佣：'))
                       else 'recovered_amount')
                amount = -line.amount
                if precise_gift:
                    amount = convert_coin_units(amount, line.reversal_transaction.coin_units_per_coin, COIN_HUNDREDTHS)
                item[key] += amount
            own_allocations = [allocation for allocation in row.negotiated_allocation
                if allocation.get('role') == 'PROVIDER' and
                (allocation.get('account_id') == account.pk or
                 (allocation.get('account_id') is None and allocation.get('user_id') in legacy_provider_ids))]
            if own_allocations:
                item['negotiated_provider_burden'] = sum(allocation['amount'] for allocation in own_allocations)
                item['negotiated_provider_retained'] = sum(allocation['retained'] for allocation in own_allocations)
        if row.pk in dual_hourly_credits:
            credit = dual_hourly_credits[row.pk]
            if credit is not None:
                try:
                    item['amount'] = convert_coin_units(credit.amount, credit.coin_units_per_coin, LEGACY_COIN_UNITS)
                except ValueError:
                    credit = None
                    item['amount'] = None
            else:
                item['amount'] = None
            if detailed or customer_owner:
                item['wallet_credit'] = {
                    'amount': credit.amount, 'coin_units_per_coin': credit.coin_units_per_coin,
                    'transaction_id': credit.pk,
                } if credit is not None else None
        records.append(item)
    total = sum(item['amount'] for item in records) if all(item['amount'] is not None for item in records) else None
    data = {'id':rows[0].pk,'amount':total,'original_amount':order.amount,
            'coin_units_per_coin':LEGACY_COIN_UNITS,
            'remaining_amount':None if hidden_scoped_refunds or total is None else max(0,order.amount-total),
            'refund_count':len(rows),'created_at':rows[0].created_at,'reason':rows[0].reason,'records':records}
    if detailed:
        units = COIN_HUNDREDTHS if precise_recovery else LEGACY_COIN_UNITS
        recovered = (sum(convert_coin_units(item['recovered_amount'],
                         item.get('recovered_coin_units_per_coin', LEGACY_COIN_UNITS), units)
                         for item in records) if all(item['recovered_amount'] is not None for item in records) else None)
        data.update(recovered_amount=recovered,recovery_lines=all_lines,benefit_effects=records[0]['benefit_effects'])
        if precise_recovery:
            data['recovered_coin_units_per_coin'] = units
    elif provider and precise_recovery:
        if len(records) != 1 or records[0]['recovered_amount'] is None:
            data['income_breakdown_unavailable'] = True
            return data
        receipt = records[0]
        data.update(income_coin_units_per_coin=COIN_HUNDREDTHS, recovered_amount=receipt['recovered_amount'],
            negotiated_provider_burden=receipt['negotiated_provider_burden'],
            negotiated_provider_retained=receipt['negotiated_provider_retained'], net_income=receipt['net_income'],
            referral_recovered_amount=0, referral_net_income=0, remaining_frozen_amount=0)
        if 'deposit_deduction' in receipt:
            data.update(wallet_deduction=receipt['wallet_deduction'], deposit_deduction=receipt['deposit_deduction'])
    elif provider:
        wallets = evidence['wallets'] if evidence is not None else [r for r in Wallet.objects.filter(pk__in=order.transactions.values('wallet_id')) if owner_account_id(r) == account.pk]
        owned = [r.pk for r in wallets]
        for key in ('recovered_amount', 'referral_recovered_amount'):
            data[key] = sum(record[key] for record in records) if all(record[key] is not None for record in records) else None
        own_negotiated = [r for r in records if 'negotiated_provider_burden' in r]
        if own_negotiated:
            data['negotiated_provider_burden'] = sum(r['negotiated_provider_burden'] for r in own_negotiated)
            data['negotiated_provider_retained'] = sum(r['negotiated_provider_retained'] for r in own_negotiated)
        income = evidence['income'] if evidence is not None else list(order.transactions.filter(wallet_id__in=owned,status='SUCCESS',tx_type__in=['INCOME','GIFT']).select_related('reversal_of'))
        def referral(tx):
            original = tx.reversal_of if tx.reversal_of_id else tx
            return original.remark.startswith(('推荐分佣：', '礼物推荐分佣：'))
        data['net_income'] = sum(convert_coin_units(tx.amount, tx.coin_units_per_coin, COIN_HUNDREDTHS)
                                 if precise_gift else tx.amount for tx in income if not referral(tx))
        data['referral_net_income'] = sum(convert_coin_units(tx.amount, tx.coin_units_per_coin, COIN_HUNDREDTHS)
                                          if precise_gift else tx.amount for tx in income if referral(tx))
        # A historic unlabelled referral in the same wallet cannot be
        # distinguished from service pay by amount alone.
        same_inviter = any((order.inviter_account_id and wallet.account_id == order.inviter_account_id) or
                           (order.inviter_id and wallet.user_id == order.inviter_id) for wallet in wallets)
        recorded_referral = sum(tx.amount for tx in income if not tx.reversal_of_id and referral(tx))
        negotiated_referral = next((item for refund in shared_rows for item in refund.negotiated_allocation
                                    if item.get('role') == 'INVITER'), None)
        expected_referral = negotiated_referral['retained'] if negotiated_referral else order.inviter_commission
        if same_inviter and expected_referral and recorded_referral != expected_referral:
            for key in ('recovered_amount', 'referral_recovered_amount', 'net_income', 'referral_net_income'):
                data[key] = None
            for item in records:
                item['recovered_amount'] = item['referral_recovered_amount'] = None
            data['income_breakdown_unavailable'] = True
        data['remaining_frozen_amount'] = evidence['frozen'] if evidence is not None else sum(r.amount-r.recovered_amount for r in IncomeHold.objects.filter(
            wallet_id__in=owned,income_transaction__order=order,released_at__isnull=True,cancelled_at__isnull=True))
        if precise_gift:
            data['income_coin_units_per_coin'] = COIN_HUNDREDTHS
            if gift_proof and gift_proof.deposit and 'deposit_deduction' in records[0]:
                data.update(wallet_deduction=records[0]['wallet_deduction'], deposit_deduction=records[0]['deposit_deduction'])
            if gift_proof is None:
                for key in ('recovered_amount', 'net_income', 'referral_recovered_amount',
                            'referral_net_income', 'remaining_frozen_amount'):
                    data[key] = None
                for item in records:
                    item['recovered_amount'] = item['referral_recovered_amount'] = None
                data['income_breakdown_unavailable'] = True
    if provider and not detailed:
        from wallet.dual_hourly_display import UNKNOWN_SEAT, for_order as dual_hourly_display
        dual = dual_hourly_display(order)
        if dual is not None:
            seat = dual.seats.get(account.pk, UNKNOWN_SEAT)
            data.update(net_income=seat.posted_income, income_coin_units_per_coin=LEGACY_COIN_UNITS)
            if seat.status == 'REVIEW':
                data.update(remaining_frozen_amount=None, income_breakdown_unavailable=True)
    return data
