"""Internal return of the original assets of a points-paid service order.

Not an authorization or an API: the caller must lock the order, establish the
aftersale/refund entitlement and provider recovery, create OrderRefund with
its *coin* amount, then call this in the same tenant transaction. Failure
must abort the whole transaction. The caller also owns status, coupons, VIP,
earned-points reversal, provider recovery, notifications and idempotency.
"""
from dataclasses import dataclass
from datetime import UTC

from django.conf import settings

from django.core import signing
from django.db.models import Exists, F, OuterRef, Q, Value
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from club_accounts.models import ClubAccount, LegacyAccountMap
from engagement.funding_wallet import refund_locked_order_funding, validate_order_funding_sources
from engagement.models import MemberProfile, OrderFundingAllocation, PointLedger
from engagement.services import change_points
from stores.db import transaction
from stores.context import current_store, default_store_slug
from common.canonical_json import digest
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.models import Transaction, Wallet
from .models import Order, OrderPointsRedemption, OrderPointsRefund, OrderRefund, OrderStatusLog
from . import points_grab_review_refund
from .refund_math import RefundCalculationError, payment_refund, wallet_source_refund


ASSIGNED_CUTOVER_KEY = 'assigned_points_wallet_cutover_v1'
SINGLE_GRAB_CUTOVER_KEY = 'single_grab_points_wallet_cutover_v1'
TEAM_GRAB_CUTOVER_KEY = 'team_grab_points_wallet_cutover_v1'
GRAB_CANCEL_KEYS = {1: SINGLE_GRAB_CUTOVER_KEY, 2: TEAM_GRAB_CUTOVER_KEY}
SINGLE_GRAB_TIMEOUT_KEY = 'single_grab_timeout_points_wallet_cutover_v1'
TEAM_GRAB_TIMEOUT_KEY = 'team_grab_timeout_points_wallet_cutover_v1'
GRAB_TIMEOUT_KEYS = {1: SINGLE_GRAB_TIMEOUT_KEY, 2: TEAM_GRAB_TIMEOUT_KEY}
GRAB_TIMEOUT_REASON = '超时未接单自动取消'


def points_cutover_refund_ids(refunds):
    from .points_transfer_wallet_refund import MARKER as TRANSFER_MARKER
    marked = {row.pk for row in refunds if isinstance(row.benefit_effects, dict)
              and {TRANSFER_MARKER, ASSIGNED_CUTOVER_KEY, points_grab_review_refund.MARKER, *GRAB_CANCEL_KEYS.values(),
                   *GRAB_TIMEOUT_KEYS.values()}.intersection(row.benefit_effects)}
    owner_pool_return = Q(refund__client_request_id__isnull=False, refund__operator_account_id=F('refund__order__customer_account_id'),
        refund__order__dispatch_route=Order.DispatchRoute.PUBLIC, refund__order__commission_allocation_pending=True,
        refund__order__grab_pool_snapshot__required_provider_count__in=GRAB_CANCEL_KEYS.keys())
    team_return = Q(refund__order__grab_pool_snapshot__rounds__team_state__ranking_snapshot__has_key=TEAM_GRAB_CUTOVER_KEY)
    staff_return = (Q(refund__order__grab_pool_snapshot__rounds__single_state__ranking_snapshot__has_key=points_grab_review_refund.MARKER)
        | Q(refund__order__grab_pool_snapshot__rounds__team_state__ranking_snapshot__has_key=points_grab_review_refund.MARKER)
        | (Q(refund__client_request_id__isnull=False, refund__order__required_provider_count__in=(1, 2),
             refund__order__commission_allocation_pending=True, refund__operator_account__account_type='STAFF')
           & (Q(refund__order__grab_pool_snapshot__required_provider_count__in=(1, 2))
              | Q(refund__order__grab_opening_intent__state='REVIEW'))))
    timeout_return = (
        Q(refund__order__grab_pool_snapshot__rounds__single_state__ranking_snapshot__has_key=SINGLE_GRAB_TIMEOUT_KEY)
        | Q(refund__order__grab_pool_snapshot__rounds__team_state__ranking_snapshot__has_key=TEAM_GRAB_TIMEOUT_KEY)
    )
    from .points_service_payment import NATIVE_WALLET_MARKER
    return marked | set(OrderPointsRefund.objects.filter(refund_id__in=[row.pk for row in refunds]).filter(
        Q(coin_transaction__coin_units_per_coin=COIN_HUNDREDTHS) | owner_pool_return | team_return | timeout_return | staff_return
        | Q(refund__order__funding_terms__has_key=NATIVE_WALLET_MARKER)
    ).values_list('refund_id', flat=True))


def _cutover_principal_basis(order, receipt, wallet, *, refund=None, seats=1, native_allowed=False):
    """Bind a first full pre-service return to the original principal and points."""
    from .models import OrderPointsFundingAllocation, OrderPrestartHandoff, Reservation

    allocations = list(order.funding_allocations.select_for_update().select_related('lot').order_by('pk'))
    validate_order_funding_sources(order, allocations)
    from .points_service_payment import verify_payment_source_units
    source_units = verify_payment_source_units(order, receipt.payment, allocations)
    credits = order.transactions.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS)
    if (wallet.coin_units_per_coin != COIN_HUNDREDTHS or (source_units != LEGACY_COIN_UNITS and not native_allowed)
            or receipt.payment.wallet_id != wallet.pk or (wallet.account_id, wallet.user_id) != (order.customer_account_id, order.customer_id)
            or order.required_provider_count != seats or not order.business_cycle
            or order.source_order_id or order.is_gift_snapshot or order.in_service_at or order.completed_at or order.settled_at
            or order.addon_intents.exists() or Reservation.objects.filter(order=order).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or OrderPointsFundingAllocation.objects.filter(service_order=order).exists()
            or OrderPointsFundingAllocation.objects.filter(redemption=receipt).exists()
            or not receipt.paid_units or not receipt.points_hundredths or not allocations
            or credits.count() != (1 if refund else 0)
            or sum(row.amount for row in allocations) != convert_coin_units(receipt.paid_units, LEGACY_COIN_UNITS, source_units)
            or any(row.kind != OrderFundingAllocation.Kind.PREPAID or row.lot.coin_units_per_coin != COIN_HUNDREDTHS
                   or row.refunded_amount != (row.amount if refund else 0) for row in allocations)):
        raise ValidationError('旧积分单的原本金、积分或当前钱包待核对')
    return {'receipt_id': receipt.pk, 'payment_id': receipt.payment_id, 'points_ledger_id': receipt.ledger_id,
            'wallet_id': wallet.pk, 'buyer_cycle': order.business_cycle, 'wallet_units': COIN_HUNDREDTHS,
            'paid_units': receipt.paid_units, 'deal_units': receipt.deal_units, 'discount_units': receipt.discount_units,
            'points_hundredths': receipt.points_hundredths, 'points_config_version': receipt.config_version,
            **({'source_units': source_units} if source_units != LEGACY_COIN_UNITS else {}),
            'sources': [[row.pk, row.lot_id, row.amount] for row in allocations]}


def assigned_cutover_basis(order, receipt, wallet, *, refund=None):
    if not order.provider_account_id:
        raise ValidationError('旧积分单原指派陪玩待核对')
    basis = _cutover_principal_basis(order, receipt, wallet, refund=refund, native_allowed=True)
    from .points_service_payment import uses_native_payment
    if uses_native_payment(order):
        from .points_coupon_payment import verify as verify_coupon
        coupon = verify_coupon(order, refund=refund, lock=refund is None)
        if coupon:
            basis['original_coupon'] = coupon
    return basis


def grab_cancel_cutover_basis(order, receipt, wallet, probe, *, refund=None):
    from .grab_receipt_probe import _effective_state
    from .grab_round_facts import GrabRoundReviewRequired, latest_round_state

    seats = order.required_provider_count
    if seats not in GRAB_CANCEL_KEYS:
        raise ValidationError('旧积分单的原抢单人数待核对')
    try:
        state = latest_round_state(order.pk, seats=seats, lock=True)
    except GrabRoundReviewRequired as exc:
        raise ValidationError('旧积分单的抢单轮次待核对') from exc
    if (not state or not probe or probe.round_id != state.round_id or probe.kind != 'BOSS_CANCEL'
            or probe.actor_id != order.customer_account_id or probe.actor_business_cycle != order.business_cycle
            or order.provider_account_id or order.provider_id or order.providers.exists() or order.aftersales.exists()
            or not order.commission_allocation_pending or order.requires_boss_selection
            or order.dispatch_route != Order.DispatchRoute.PUBLIC
            or state.winner_id or state.status not in (('CANCELLED',) if refund else ('OPEN', 'PARKED'))
            or _effective_state(probe, None, recorded=refund is not None) != 'BEFORE'
            or (refund and (refund.operator_account_id != probe.actor_id or refund.client_request_id != probe.request_key
                            or not probe.created_at <= refund.created_at
                            or refund.reason != (probe.payload.get('reason') or '客户取消')))):
        raise ValidationError('旧积分单的老板原取消登记待核对')
    if seats == 2:
        pointer = state.ranking_snapshot
        opening = getattr(order, 'grab_opening_intent', None)
        if (not opening or opening.state != 'OBSERVED' or opening.payment_id != receipt.payment_id
                or opening.paid_amount != receipt.paid_units
                or max(receipt.payment.created_at, receipt.ledger.created_at) > state.round.opened_at
                or not isinstance(pointer, dict)
                or pointer.get(TEAM_GRAB_CUTOVER_KEY) != (refund.pk if refund else None)
                or (refund and (refund.operator_id or order.cancel_reason != refund.reason
                               or probe.upper_observed_at > refund.created_at))):
            raise ValidationError('旧积分双陪的原轮取消回执待核对')
    basis = _cutover_principal_basis(order, receipt, wallet, refund=refund, seats=seats)
    return {**basis, 'cancel_probe_id': probe.pk, 'cancel_round_id': probe.round_id, 'cancel_fingerprint': probe.fingerprint}


def grab_timeout_cutover_basis(order, receipt, wallet, *, observed_at, refund=None):
    from datetime import timedelta

    from .grab_clock_contract import production_enabled
    from .grab_cutoff_watermark import verify
    from .grab_round_facts import GrabRoundReviewRequired, latest_round_state
    from .grab_round_opening import cutoff_bounds
    from .models import OrderGrabReviewCancellation

    seats = order.required_provider_count
    if seats not in GRAB_TIMEOUT_KEYS:
        raise ValidationError('旧积分单的原抢单人数待核对')
    try:
        state = latest_round_state(order.pk, seats=seats, lock=True)
        if not state or state.round.number != 1 or (refund is None and not production_enabled()):
            raise ValueError('缺少正式开池时钟')
        _, total_upper = cutoff_bounds(state.round, 'PARKED')
    except (GrabRoundReviewRequired, ValueError) as exc:
        raise ValidationError('旧积分单超时的原轮次或截止待核对') from exc
    if (order.dispatch_route != Order.DispatchRoute.PUBLIC or not order.commission_allocation_pending
            or order.requires_boss_selection or order.provider_account_id or order.provider_id or order.providers.exists()
            or order.aftersales.exists() or state.winner_id or state.round.receipt_probes.exists()
            or OrderGrabReviewCancellation.objects.filter(order=order).exists()
            or state.status not in (('CANCELLED',) if refund else ('OPEN', 'PARKED'))
            or not observed_at or not observed_at.tzinfo or observed_at - timedelta(microseconds=1) < total_upper
            or max(receipt.payment.created_at, receipt.ledger.created_at) > state.round.opened_at
            or not verify(state.round, [], observed_at=observed_at, precision_us=1, recorded=refund is not None)
            or (refund and (observed_at > refund.created_at or refund.operator_id or refund.operator_account_id
                or not isinstance(state.ranking_snapshot, dict)
                or state.ranking_snapshot.get(GRAB_TIMEOUT_KEYS[seats]) != refund.pk))):
        raise ValidationError('旧积分单无人抢单超时的原证据待核对')
    basis = _cutover_principal_basis(order, receipt, wallet, refund=refund, seats=seats)
    return {**basis, 'timeout_round_id': state.round_id, 'timeout_cutoff_at': total_upper.isoformat(),
            'timeout_observed_at': observed_at.isoformat()}


def _verify_cutover_refund(order, receipt, row, effects, *, only_refund):
    from .models import OrderGrabReceiptProbe
    from .refunds import request_fingerprint

    credit, refund = row.coin_transaction, row.refund
    kinds = {ASSIGNED_CUTOVER_KEY, points_grab_review_refund.MARKER,
             *GRAB_CANCEL_KEYS.values(), *GRAB_TIMEOUT_KEYS.values()}.intersection(effects)
    if (len(kinds) != 1 or not only_refund or not credit or not row.is_final
            or refund.customer_transaction_id not in (None, credit.pk)
            or order.status != Order.Status.CANCELLED or order.payment_status != Order.PaymentStatus.REFUNDED
            or not order.refunded_at
            or row.coin_units != receipt.paid_units or row.points_hundredths != receipt.points_hundredths
            or not refund.created_at <= credit.created_at <= order.refunded_at):
        raise ValidationError('旧积分单的百分位全退凭证待核对')
    kind = kinds.pop()
    timed_out = kind in GRAB_TIMEOUT_KEYS.values()
    if not timed_out and (not refund.client_request_id or
            refund.request_fingerprint != request_fingerprint(row.coin_units, refund.reason)):
        raise ValidationError('旧积分单的原取消请求待核对')
    reason = refund.reason
    saved = effects[kind]
    if kind == ASSIGNED_CUTOVER_KEY:
        basis = assigned_cutover_basis(order, receipt, credit.wallet, refund=refund)
        action, from_status = OrderStatusLog.Action.REFUND, Order.Status.GRABBED
        if effects.get('points_assigned_prestart_cancel') is not True:
            raise ValidationError('原积分退款入口待核对')
    elif kind == points_grab_review_refund.MARKER:
        basis = points_grab_review_refund.completed_effect(order, receipt, row, saved)
        action, from_status = OrderStatusLog.Action.CANCEL, Order.Status.PENDING
    elif kind in GRAB_CANCEL_KEYS.values():
        if kind != GRAB_CANCEL_KEYS.get(order.required_provider_count):
            raise ValidationError('旧积分单的取消凭证与原抢单人数不一致')
        probe_id = saved.get('cancel_probe_id') if isinstance(saved, dict) else None
        probe = OrderGrabReceiptProbe.objects.select_for_update().filter(pk=probe_id).first()
        basis = grab_cancel_cutover_basis(order, receipt, credit.wallet, probe, refund=refund)
        action, from_status = OrderStatusLog.Action.CANCEL, Order.Status.PENDING
        if kind == TEAM_GRAB_CUTOVER_KEY and (not row.points_ledger_id
                or not credit.created_at <= row.points_ledger.created_at <= order.refunded_at):
            raise ValidationError('旧积分双陪的原积分返还时间待核对')
    else:
        if kind != GRAB_TIMEOUT_KEYS.get(order.required_provider_count):
            raise ValidationError('旧积分单的超时凭证与原抢单人数不一致')
        stamp = saved.get('timeout_observed_at') if isinstance(saved, dict) else None
        try:
            observed = parse_datetime(stamp) if isinstance(stamp, str) else None
        except ValueError as exc:
            raise ValidationError('原积分超时观察时间待核对') from exc
        basis = grab_timeout_cutover_basis(order, receipt, credit.wallet, observed_at=observed, refund=refund)
        action, from_status, reason = OrderStatusLog.Action.AUTO_CANCEL, Order.Status.PENDING, GRAB_TIMEOUT_REASON
        if (refund.client_request_id or refund.request_fingerprint or refund.reason != '超时未接单自动退款'
                or order.cancel_reason != GRAB_TIMEOUT_REASON or not row.points_ledger_id
                or not credit.created_at <= row.points_ledger.created_at <= order.refunded_at):
            raise ValidationError('原积分超时退款来源待核对')
    logs = order.status_logs.filter(action=action, from_status=from_status, to_status=Order.Status.CANCELLED,
        operator_id=refund.operator_id, operator_account_id=refund.operator_account_id,
        reason=reason, created_at__gte=credit.created_at)
    if (saved != basis or not logs.exists()
            or ((timed_out or kind in (TEAM_GRAB_CUTOVER_KEY, points_grab_review_refund.MARKER)) and logs.count() != 1)):
        raise ValidationError('旧积分单的取消审计待核对')


def _plan(order, current_refund_id, equivalent_units, *, history_only=False, lock=True):
    if history_only and (current_refund_id is not None or equivalent_units is not None):
        raise ValidationError('退款历史核对参数无效')
    history = _load_assets(order, current_refund_id, lock=lock)
    if history_only:
        return history.receipt, history.rows, None
    plan, sources = history.plan(equivalent_units)
    return history.receipt, plan, sources


@dataclass(frozen=True)
class RefundHistory:
    order: Order
    receipt: OrderPointsRedemption
    rows: list[OrderPointsRefund]
    paid: dict[str, int]
    raw_paid: dict[str, int]
    balances: tuple[tuple[int, ...], ...]
    head: str

    @property
    def coin_units(self):
        return self.balances[-1][1]

    @property
    def prepaid_units(self):
        return self.balances[-1][3]

    def verify(self):
        """审计时从原付款独立复算每笔退款，不以签名替代金额复算。"""
        if _verified_balances(self.order, self.receipt, self.paid, self.rows, audit=True) != (self.balances, self.head):
            raise ValidationError('历史退款余额与快照不一致')

    def plan(self, equivalent_units, *, before=None):
        index = len(self.rows)
        if before is not None:
            index = sum(row.created_at < before for row in self.rows)
            if any(row.created_at >= before for row in self.rows[:index]):
                raise ValidationError('历史退款时间与记账顺序不一致')
        return _next_refund(self.receipt, self.paid, equivalent_units, self.balances[index])

    def require(self, refund_id):
        for row in self.rows:
            if row.refund_id == refund_id:
                return row
        raise ValidationError('积分退款缺少原支付构成凭证')


def _load_assets(order, current_refund_id, *, lock):
    from copy import deepcopy
    from .points_addon_receipt_usage import locked_proofs

    proofs = locked_proofs(order.pk) if (lock and current_refund_id is None
        and order._state.db == transaction.get_connection().alias and not order.get_deferred_fields()) else None
    if proofs is None:
        return _read_assets(order, current_refund_id, lock=lock)
    cached = proofs.get(_load_assets)
    if cached and all(vars(order)[f.attname] == vars(cached.order)[f.attname] for f in order._meta.concrete_fields):
        return deepcopy(cached)
    history = _read_assets(order, current_refund_id, lock=True)
    proofs[_load_assets] = deepcopy(history)
    return history


def _read_assets(order, current_refund_id, *, lock):
    from .fund_ledger import wallet_entry_matches
    receipts = OrderPointsRedemption.objects.select_related('order', 'ledger', 'payment__fund_entry').filter(order=order)
    receipt = (receipts.select_for_update() if lock else receipts).first()
    if not receipt:
        raise ValidationError('原积分付款凭据缺失，请先核对')
    from .points_service_payment import verify_original_payment, verify_payment_source_units
    units = verify_original_payment(order, receipt)
    if receipt.payment_id and not wallet_entry_matches(receipt.payment, order):
        raise ValidationError('订单分类账与原付款不一致')
    recorded = OrderPointsRefund.objects.filter(redemption=receipt).annotate(
        reversed_coin=Exists(Transaction.objects.filter(reversal_of_id=OuterRef('coin_transaction_id'))),
    ).select_related(
        'refund', 'coin_transaction__wallet', 'coin_transaction__fund_entry', 'points_ledger').order_by('refund_id')
    refunds = OrderRefund.objects.filter(order=order).exclude(pk=current_refund_id)
    previous = list(recorded.select_for_update() if lock else recorded)
    for row in previous:
        if row.coin_transaction_id and not wallet_entry_matches(row.coin_transaction, order):
            raise ValidationError('订单分类账与退款流水不一致')
        row.redemption = receipt
    other_refunds = set((refunds.select_for_update() if lock else refunds).values_list('pk', flat=True))
    if other_refunds != {row.refund_id for row in previous}:
        raise ValidationError('历史退款缺少原支付构成记录，请先核对')
    cutover_ids = points_cutover_refund_ids([row.refund for row in previous])
    from . import points_transfer_wallet_refund
    from .points_main_order_waiver import POINTS_PROOF, verify_asset_link
    coin_tx_ids = {row.coin_transaction_id for row in previous if row.coin_transaction_id}
    for row in previous:
        if row.refund.order_id != order.pk or row.refund.amount != row.coin_units:
            raise ValidationError('历史退款记录不一致，请先核对')
        effects = row.refund.benefit_effects
        effects = effects if isinstance(effects, dict) else {}
        credit_units = LEGACY_COIN_UNITS
        if POINTS_PROOF in effects:
            if len(previous) != 1 or current_refund_id is not None:
                raise ValidationError('积分首次免单仅有一笔实际退款')
            verify_asset_link(order, receipt, row)
            credit_units = units
        elif row.refund_id in cutover_ids:
            if not lock:
                raise ValidationError('此积分退款凭证须在门店资金事务内核对')
            if points_transfer_wallet_refund.MARKER in effects:
                points_transfer_wallet_refund.verify_credit(order, receipt, row, effects[points_transfer_wallet_refund.MARKER])
            else:
                _verify_cutover_refund(order, receipt, row, effects, only_refund=len(previous) == 1)
            credit_units = COIN_HUNDREDTHS
        if row.coin_units and (not row.coin_transaction_id or row.coin_transaction.order_id != order.pk
                or row.coin_transaction.wallet_id != receipt.payment.wallet_id
                or row.coin_transaction.tx_type != Transaction.TxType.REFUND
                or row.coin_transaction.status != Transaction.Status.SUCCESS
                or row.coin_transaction.coin_units_per_coin != credit_units
                or row.coin_transaction.amount != convert_coin_units(row.coin_units, LEGACY_COIN_UNITS, credit_units)
                or row.coin_transaction.reversal_of_id
                or row.coin_transaction.operator_id != row.refund.operator_id
                or row.coin_transaction.operator_account_id != row.refund.operator_account_id
                or row.reversed_coin
                or row.coin_transaction.balance_after != row.coin_transaction.balance_before + row.coin_transaction.amount):
            raise ValidationError('历史店币退款流水不一致，请先核对')
        if row.points_hundredths and (not row.points_ledger_id or row.points_ledger.order_id != order.pk
                or row.points_ledger.account_id != order.customer_account_id
                or row.points_ledger.kind != 'ORDER_POINTS_RETURN'
                or row.points_ledger.event_key != f'order:{order.pk}:points-return:{row.refund_id}'
                or row.points_ledger.amount != row.points_hundredths
                or row.points_ledger.operator_id != row.refund.operator_account_id):
            raise ValidationError('历史积分退款流水不一致，请先核对')
    source_rows = OrderFundingAllocation.objects.select_related('lot').filter(order=order)
    allocations = list(source_rows.select_for_update() if lock else source_rows)
    validate_order_funding_sources(order, allocations)
    verify_payment_source_units(order, receipt.payment, allocations)
    kinds = OrderFundingAllocation.Kind.values
    try:
        raw_paid = {kind: sum(row.amount for row in allocations if row.kind == kind) for kind in kinds}
        paid = {kind: convert_coin_units(total, units, LEGACY_COIN_UNITS) for kind, total in raw_paid.items()}
        returned = {kind: convert_coin_units(sum(row.refunded_amount for row in allocations if row.kind == kind),
                        units, LEGACY_COIN_UNITS) for kind in kinds}
    except ValueError as exc:
        raise ValidationError('原积分单的各类本金归集单位待核对') from exc
    recorded = {'PREPAID': sum(row.prepaid_units for row in previous), 'GIFT': sum(row.gift_units for row in previous),
                'COMPENSATION': sum(row.compensation_units for row in previous)}
    if (not allocations or sum(paid.values()) != receipt.paid_units or returned != recorded
            or any(row.lot.account_id != order.customer_account_id for row in allocations)):
        raise ValidationError('历史退款资金来源不一致，请先核对')
    point_ledger_ids = {row.points_ledger_id for row in previous if row.points_ledger_id}
    coins = Transaction.objects.filter(order=order, wallet_id=receipt.payment.wallet_id,
        tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS).order_by().values_list('pk', Value(0))
    points = PointLedger.objects.filter(order=order, kind='ORDER_POINTS_RETURN').order_by().values_list('pk', Value(1))
    if set(coins.union(points, all=True)) != ({(pk, 0) for pk in coin_tx_ids} | {(pk, 1) for pk in point_ledger_ids}):
        raise ValidationError('退款流水缺少对应凭据，请先核对')
    balances, head = _verified_balances(order, receipt, paid, previous)
    return RefundHistory(order, receipt, previous, paid, raw_paid, balances, head)


def _next_refund(receipt, paid, equivalent_units, balance):
    eq, coin, points, prepaid, gift, compensation = balance
    try:
        plan = payment_refund(paid_coin_units=receipt.paid_units, paid_point_hundredths=receipt.points_hundredths,
            point_value_units=receipt.discount_units, refund_equivalent_units=equivalent_units,
            previously_refunded_equivalent_units=eq, previously_refunded_coin_units=coin,
            previously_refunded_point_hundredths=points)
        sources = wallet_source_refund(coin_units=plan.coin_units,
            paid_prepaid_units=paid['PREPAID'], paid_gift_units=paid['GIFT'], paid_compensation_units=paid['COMPENSATION'],
            refunded_prepaid_units=prepaid, refunded_gift_units=gift, refunded_compensation_units=compensation)
    except RefundCalculationError as exc:
        raise ValidationError(str(exc)) from None
    return plan, sources


def _advance(head, balance, row):
    delta = (row.equivalent_units, row.coin_units, row.points_hundredths,
             row.prepaid_units, row.gift_units, row.compensation_units)
    total = tuple(a + b for a, b in zip(balance, delta, strict=True))
    return digest([head, row.refund_id, row.created_at.astimezone(UTC).isoformat(), row.coin_transaction_id, row.points_ledger_id,
                   row.is_final, delta, total]), total


def _signer():
    return signing.Signer(salt='orders.points-refund.v1', key=settings.FUNDING_SNAPSHOT_KEY or settings.SECRET_KEY,
                          fallback_keys=[key for key in settings.FUNDING_SNAPSHOT_PREVIOUS_KEYS if key])


def _verified_balances(order, receipt, paid, rows, *, audit=False):
    # 逐笔校验实际流水和签名链。旧凭证没有签名，仍须逐笔核对当次舍入。
    store = current_store()
    head = digest([store.slug if store else default_store_slug(), order.pk, order.customer_account_id,
                   order.business_cycle, receipt.pk, receipt.payment_id, receipt.ledger_id, receipt.config_version,
                   receipt.deal_units, receipt.paid_units, receipt.points_hundredths, receipt.discount_units, paid])
    balances = [(0, 0, 0, 0, 0, 0)]
    for version, row in enumerate(rows, 1):
        head, total = _advance(head, balances[-1], row)
        snapshot = row.funding_snapshot
        if snapshot is None or audit:
            item, source = _next_refund(receipt, paid, row.equivalent_units, balances[-1])
            if ((row.coin_units, row.points_hundredths, row.is_final, row.prepaid_units, row.gift_units,
                 row.compensation_units) != (item.coin_units, item.point_hundredths, item.is_final,
                                              source.prepaid_units, source.gift_units, source.compensation_units)):
                raise ValidationError('历史退款逐笔构成不一致，请先核对')
        if snapshot is not None:
            try:
                if (not isinstance(snapshot, dict) or set(snapshot) != {'version', 'totals', 'signature'}
                        or not isinstance(snapshot['signature'], str)
                        or _signer().unsign(snapshot['signature']) != head
                        or digest([snapshot['version'], snapshot['totals']]) != digest([version, total])):
                    raise ValidationError('退款资金快照与原付款或流水不一致')
            except signing.BadSignature as exc:
                raise ValidationError('退款资金快照签名无效') from exc
        balances.append(total)
    return tuple(balances), head


def verify_refund_history_locked(refund_id):
    """Reconcile all recorded points returns; never authorize another debit."""
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('积分退款凭证必须在门店事务内核对')
    if type(refund_id) is not int or refund_id <= 0:
        raise ValidationError('积分退款编号无效')
    order_id = OrderRefund.objects.filter(pk=refund_id).values_list('order_id', flat=True).first()
    if not order_id:
        raise ValidationError('积分退款不存在')
    return verified_history_locked(order_id).require(refund_id)


def verified_refunds_locked(order_id):
    return {row.refund_id: row for row in verified_history_locked(order_id).rows}


def verified_history_locked(order_id):
    from copy import deepcopy
    from .verification_cache import verification_scope
    key = (verified_history_locked, order_id)
    with verification_scope() as vrun:
        if vrun is not None and vrun.active() and key in vrun.cache:
            return deepcopy(vrun.cache[key])
        result = _verified_history_locked(order_id)
        if vrun is not None and vrun.active():
            vrun.cache[key] = deepcopy(result)
        return result


def _verified_history_locked(order_id):
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('积分退款凭证必须在门店事务内核对')
    from .points_addon_receipt_usage import locked_proofs
    proofs = locked_proofs(order_id)
    if proofs is None:
        return _refunds_for_order_locked(order_id)
    from copy import deepcopy
    if verified_history_locked not in proofs:
        proofs[verified_history_locked] = _refunds_for_order_locked(order_id)
    return deepcopy(proofs[verified_history_locked])


def _refunds_for_order_locked(order_id):
    from .points_receipt_usage import locked_order
    order = locked_order(order_id)
    if not order:
        raise Order.DoesNotExist
    if not order.customer_account_id:
        raise ValidationError('积分退款缺少老板账号')
    account = ClubAccount.objects.select_for_update().get(pk=order.customer_account_id)
    if (account.business_cycle != order.business_cycle or (order.customer_id is not None and not LegacyAccountMap.objects.filter(
            account_id=account.pk, legacy_user_id=order.customer_id).exists())):
        raise ValidationError('积分退款账号或业务周期不一致')
    from .points_service_payment import MARKER
    history = _load_assets(order, None, lock=True)
    if not isinstance(order.funding_terms, dict) or order.funding_terms.get(MARKER) != {'receipt_id': history.receipt.pk}:
        raise ValidationError('订单积分付款保护标记不一致')
    return history


def refund_assets_locked(*, order_id, refund_id, equivalent_units, wallet_cutover_basis=None, grab_cancel_probe=None,
                         grab_timeout_at=None, grab_staff_review=False, before_post=None, transfer_proposal=None,
                         waiver_clock=None):
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('积分订单退款必须在门店事务内执行')
    order = Order.objects.select_for_update().get(pk=order_id)
    account = ClubAccount.objects.select_for_update().get(pk=order.customer_account_id)
    wallet = Wallet.objects.select_for_update().get(account_id=account.pk)
    profile = MemberProfile.objects.select_for_update().get(account_id=account.pk)
    refund = OrderRefund.objects.select_for_update().get(pk=refund_id, order_id=order.pk)
    if (account.business_cycle != order.business_cycle or order.funding_terms is None
            or OrderPointsRefund.objects.filter(refund=refund).exists()):
        raise ValidationError('退款账号周期、资金依据或操作状态异常，请先核对')
    if (wallet.user_id != order.customer_id or (order.customer_id is not None and not
            LegacyAccountMap.objects.select_for_update().filter(account_id=account.pk,
                legacy_user_id=order.customer_id).exists())):
        raise ValidationError('订单、钱包和历史账号归属不一致，请先核对')
    history = _load_assets(order, refund.pk, lock=True)
    receipt = history.receipt
    plan, sources = history.plan(equivalent_units)
    from .points_service_payment import MARKER
    if order.funding_terms.get(MARKER) != {'receipt_id': receipt.pk}:
        raise ValidationError('订单积分付款保护标记不一致，请先核对')
    if refund.amount != plan.coin_units:
        raise ValidationError('退款店币与原支付构成不一致，请重新核对')
    if receipt.payment.wallet_id != wallet.pk:
        raise ValidationError('原付款钱包与退款账号不一致，请先核对')
    cutover_transfer = transfer_proposal is not None
    if waiver_clock is not None:
        from .points_main_order_waiver import posting_units
        from wallet.settlement_clocks import require_clock

        waiver_clock = require_clock(waiver_clock)
        if cutover_transfer or wallet_cutover_basis is not None:
            raise ValidationError('积分免单原办理凭证范围待核对')
        credit_units = posting_units(refund, order, receipt, wallet, plan, sources,
                                    equivalent=equivalent_units, clock=waiver_clock)
    elif cutover_transfer:
        from . import points_transfer_wallet_refund
        from .points_native_transfer_refund import signed as native_transfer_signed
        if (not wallet.is_active or equivalent_units != transfer_proposal.refund_units
                or (plan.is_final and not native_transfer_signed(transfer_proposal))):
            raise ValidationError('积分转单百分位退款方案待核对')
        basis = points_transfer_wallet_refund.basis(order, receipt, wallet, transfer_proposal, refund, posted=False)
        refund.benefit_effects = {points_transfer_wallet_refund.MARKER: basis}
        refund.save(update_fields=['benefit_effects'])
        credit_units = COIN_HUNDREDTHS
    elif wallet_cutover_basis is not None:
        if grab_timeout_at is not None:
            expected = grab_timeout_cutover_basis(order, receipt, wallet, observed_at=grab_timeout_at)
        elif grab_cancel_probe is not None:
            expected = grab_cancel_cutover_basis(order, receipt, wallet, grab_cancel_probe)
        elif grab_staff_review:
            expected = points_grab_review_refund.capture(order, receipt, wallet)
        else:
            expected = assigned_cutover_basis(order, receipt, wallet)
        if (not wallet.is_active or not plan.is_final or plan.coin_units != receipt.paid_units
                or plan.point_hundredths != receipt.points_hundredths
                or wallet_cutover_basis != expected):
            raise ValidationError('旧积分单的百分位退款方案待核对')
        credit_units = COIN_HUNDREDTHS
    else:
        credit_units = LEGACY_COIN_UNITS
    if plan.coin_units and wallet.coin_units_per_coin != credit_units:
        raise ValidationError('积分退款的钱包记账单位待核对')
    credit_amount = convert_coin_units(plan.coin_units, LEGACY_COIN_UNITS, credit_units)
    if wallet.balance + credit_amount > coin_amount_limit(credit_units):
        raise ValidationError('退款后钱包余额超过系统范围')
    coin_tx = None
    if plan.coin_units:
        if before_post is not None:
            before_post()
        from .points_service_payment import uses_native_payment
        native_transfer = cutover_transfer and uses_native_payment(order)
        precise_waiver = waiver_clock is not None and credit_units == COIN_HUNDREDTHS
        refund_locked_order_funding(order, wallet, plan.coin_units,
                                    verified_precise_wallet=(wallet_cutover_basis is not None or precise_waiver
                                                             or (native_transfer and plan.is_final)),
                                    legacy_signed_principal=cutover_transfer and not native_transfer,
                                    native_points_partial=(native_transfer or precise_waiver) and not plan.is_final)
        from .refunds import post_refund_locked
        coin_tx = post_refund_locked(wallet, credit_amount, credit_units, order=order, operator=refund.operator,
            operator_account=refund.operator_account, remark=refund.reason[:255])
        if cutover_transfer:
            refund.customer_transaction = coin_tx
            refund.save(update_fields=['customer_transaction'])
    ledger = None
    if plan.point_hundredths:
        key = f'order:{order.pk}:points-return:{refund.pk}'
        if PointLedger.objects.filter(event_key=key).exists():
            raise ValidationError('积分退款流水已存在，请先核对')
        ledger = change_points(profile, plan.point_hundredths, key, 'ORDER_POINTS_RETURN',
                               '服务订单退回抵扣积分', order=order, operator=refund.operator_account)
    fields = dict(redemption=receipt, refund=refund, coin_transaction=coin_tx,
        created_at=waiver_clock.at if waiver_clock is not None else timezone.now(),
        points_ledger=ledger, equivalent_units=equivalent_units, coin_units=plan.coin_units,
        points_hundredths=plan.point_hundredths, prepaid_units=sources.prepaid_units,
        gift_units=sources.gift_units, compensation_units=sources.compensation_units, is_final=plan.is_final)
    head, total = _advance(history.head, history.balances[-1], OrderPointsRefund(**fields))
    snapshot = {'version': len(history.rows) + 1, 'totals': list(total), 'signature': _signer().sign(head)}
    posted = OrderPointsRefund.objects.create(funding_snapshot=snapshot, **fields)
    if waiver_clock is not None:
        # Both new credit records belong to the same attested store posting.
        if coin_tx is not None:
            Transaction.stamp_posting(waiver_clock.at, coin_tx)
        if ledger is not None:
            PointLedger.objects.filter(pk=ledger.pk).update(created_at=waiver_clock.at)
            ledger.created_at = waiver_clock.at
    from engagement.license_points_review import reverse_reviewed_points
    reverse_reviewed_points(order, refund=refund)
    return posted
