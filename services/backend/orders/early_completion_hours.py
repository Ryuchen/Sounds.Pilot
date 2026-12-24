"""Verify a booked hourly service and record both participants' actual seconds."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
import json

from django.conf import settings
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils.timezone import now
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from engagement.db_conflict import api_lock_conflict
from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
from stores.context import current_currency_name, current_store
from stores.db import transaction
from wallet.models import IdempotencyKey, SystemConfig, Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key, normalize_request_id

from .early_completion_models import DualHourlyAgreement, EarlyCompletionHours, EarlyCompletionHoursConfirmation
from .early_completion_rounds import EarlyCompletionConflict, _assignment, _body, _participant_cycle, _visible_orders
from .models import Order, OrderOriginalShareTransfer, OrderRefund, OrderStatusLog, Reservation
from .precise_settlement import _valid_credit
from .reservation_pricing import DEFAULT_EARLY_COMPLETION_THRESHOLD_SECONDS, HOURLY_UNITS, HOUR_SECONDS, early_completion_seconds
from .settlement import SettlementError, compute_provider_income, split_settlement_bases


SCOPE = 'order.early-completion.hours'
CONFIG_KEY = 'order_hourly_completion_threshold'
DUAL_REFUND_SCOPE = 'order.dual-hours.refund'
DUAL_REFUND_PROOF = 'dual_hourly_completion_v1'


def threshold_rules(value=None):
    if value is None:
        return {'threshold_seconds': DEFAULT_EARLY_COMPLETION_THRESHOLD_SECONDS, 'version': 0}
    try:
        rules = json.loads(value)
    except (ValueError, TypeError):
        rules = None
    if (not isinstance(rules, dict) or set(rules) != {'threshold_seconds', 'version'}
            or type(rules['threshold_seconds']) is not int or not 0 < rules['threshold_seconds'] < HOUR_SECONDS
            or type(rules['version']) is not int or rules['version'] <= 0):
        raise SettlementError('本店小时单取整门槛待核对')
    return rules


def current_rules():
    row = SystemConfig.objects.filter(key=CONFIG_KEY).first()
    return threshold_rules(row.value if row else None)


def lock_payroll_events_for_completion(order_id):
    if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False) and (
            settings.EARLY_COMPLETION_HOURS_ENABLED or EarlyCompletionHours.objects.filter(order_id=order_id).exists()):
        from console.payroll_event_barrier import lock_payment_refund_events
        lock_payment_refund_events()


@dataclass(frozen=True)
class Basis:
    reservation: Reservation
    assignment: object
    stint: object
    payment: Transaction
    purchased_seconds: int
    plan_id: int
    share_id: int


def _basis(order, *, agreement=None, returned=0):
    if (order.status not in (Order.Status.IN_SERVICE, Order.Status.COMPLETED)
            or not order.in_service_at or order.required_provider_count != 1 or order.escort_mode != Order.EscortMode.SINGLE
            or order.price_unit_snapshot not in HOURLY_UNITS or order.is_gift_snapshot or order.source_order_id
            or order.room_required_snapshot or order.experience_kind or order.funding_terms is not None
            or order.boss_discount or order.promo_discount or order.coupon_discount
            or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or order.commission_allocation_pending or order.commission_type != 'PERCENT'
            or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL or order.service_clock_version is None
            or order.addon_intents.filter(payment__isnull=False).exists()
            or Order.objects.filter(source_order=order, is_gift_snapshot=False).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        raise SettlementError('当前小时单缺少可核对的原协议，或超出提前完成范围')
    reservation = Reservation.objects.filter(order=order, status=Reservation.Status.CONVERTED).first()
    if (not reservation or reservation.required_provider_count != 1 or reservation.service_id != order.service_id
            or (reservation.customer_id, reservation.customer_account_id, reservation.customer_business_cycle)
               != (order.customer_id, order.customer_account_id, order.business_cycle)
            or reservation.duration_minutes <= 0 or reservation.duration_minutes % 60
            or reservation.end_time - reservation.start_time != timedelta(minutes=reservation.duration_minutes)
            or order.unit_price_snapshot % 2
            or not 0 < order.amount == order.original_amount == order.unit_price_snapshot * (reservation.duration_minutes // 60)):
        raise SettlementError('原预约、时长或购入金额待核对')
    try:
        assignment = _assignment(order)
    except EarlyCompletionConflict as exc:
        raise SettlementError('原陪玩席位待核对') from exc
    legacy_income = compute_provider_income(order.amount, commission_rate=assignment.commission_rate)
    stints = list(order.work_stints.all()[:2])
    if (len(stints) != 1 or stints[0].account_id != assignment.provider_account_id or stints[0].incoming_id
            or stints[0].released_at or stints[0].started_at != order.in_service_at
            or (reservation.provider_id, reservation.provider_account_id, reservation.provider_business_cycle)
               != (assignment.provider_id, assignment.provider_account_id, assignment.provider_business_cycle)
            or assignment.provider_id != order.provider_id or assignment.commission_type != 'PERCENT'
            or assignment.commission_rate != order.commission_rate or assignment.provider_income != legacy_income
            or assignment.settlement_base != order.amount or order.provider_income != legacy_income
            or order.shop_income != order.amount - legacy_income):
        raise SettlementError('原陪玩席位、入队时点或分成凭证待核对')
    paid_amount = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    provider_income = compute_provider_income(paid_amount, commission_rate=assignment.commission_rate)
    plan = getattr(order, 'precise_settlement', None)
    if (not plan or plan.order_id != order.pk or plan.coin_units_per_coin != COIN_HUNDREDTHS
            or plan.paid_amount != paid_amount or plan.shop_income != paid_amount - provider_income):
        raise SettlementError('缺少原百分位分账快照')
    original = list(plan.shares.all()[:2])
    if (len(original) != 1 or original[0].version or original[0].handoff_id or original[0].transfer_event_id
            or original[0].commission_type != 'PERCENT'
            or (original[0].assignment_id, original[0].provider_id, original[0].provider_account_id,
                original[0].provider_business_cycle, original[0].settlement_base, original[0].commission_rate,
                original[0].provider_income) != (assignment.pk, assignment.provider_id, assignment.provider_account_id,
                    assignment.provider_business_cycle, paid_amount, assignment.commission_rate, provider_income)):
        raise SettlementError('预约小时单原席位百分位分账待核对')
    payment = plan.payment
    if (not _valid_credit(payment, order_id=order.pk, amount=-paid_amount, kind=Transaction.TxType.PAY, units=COIN_HUNDREDTHS)
            or (payment.wallet.account_id, payment.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or payment.created_at > order.in_service_at
            or order.transactions.filter(tx_type=Transaction.TxType.PAY).exclude(pk=payment.pk).exists()):
        raise SettlementError('原付款金额、钱包或时间待核对')
    try:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        if snapshot.coin_units_per_coin != COIN_HUNDREDTHS:
            raise SettlementError('原预约付款凭证单位待核对')
        sources = verified_sources(order, snapshot, lock=False)
    except ValidationError as exc:
        raise SettlementError('原预约付款来源待核对') from exc
    prefix = 0
    for row in sources:
        if row.kind != 'PREPAID' or row.refunded_amount != min(row.amount, max(0, returned - prefix)):
            raise SettlementError('原预约本金及已退来源待核对')
        prefix += row.amount
    baseline = Basis(reservation, assignment, stints[0], payment, reservation.duration_minutes * 60, plan.pk, original[0].pk)
    if agreement and (agreement.reservation_id, agreement.assignment_id, agreement.work_stint_id,
                      agreement.payment_id, agreement.purchased_seconds) != (
            reservation.pk, assignment.pk, stints[0].pk, payment.pk, baseline.purchased_seconds):
        raise SettlementError('原预约提前完成凭证待核对')
    return baseline


@dataclass(frozen=True)
class DualHourlySeatBasis:
    seat_number: int
    provider_account_id: int
    provider_business_cycle: int
    payment_id: int
    purchased_seconds: int
    original_amount: int
    paid_amount: int
    commission_rate: int
    coin_units_per_coin: int
    assignment_id: int
    provider_id: int
    shared_coupon: dict | None = None

    def amounts(self, billable, *, units=None):
        scale = convert_coin_units(1, self.coin_units_per_coin, units or self.coin_units_per_coin)
        if self.shared_coupon is None:
            return hourly_seat_amounts(self.paid_amount * scale, purchased_seconds=self.purchased_seconds,
                                       billable_seconds=billable, commission_rate=self.commission_rate)
        return shared_coupon_seat_amounts(self.paid_amount, original=self.original_amount,
                                          purchased_seconds=self.purchased_seconds, billable_seconds=billable,
                                          commission_rate=self.commission_rate, coupon=self.shared_coupon, scale=scale)


def read_dual_hourly_seat_basis(order, seat_number):
    """Read a paid reservation's original seat without authorizing a refund."""
    if type(seat_number) is not int or seat_number not in (1, 2):
        raise SettlementError('提前完成席位无效')
    if order.payment_status != Order.PaymentStatus.PAID:
        raise SettlementError('原双陪小时单付款或优惠范围待核对')
    return _dual_hourly_bases(order)[seat_number]


def _dual_hourly_bases(order, *, lock=False):
    from .models import ReservationSeat

    if (order.required_provider_count != 2 or order.escort_mode != Order.EscortMode.DOUBLE
            or order.price_unit_snapshot not in HOURLY_UNITS
            or not 0 < order.amount == order.original_amount - order.coupon_discount or order.is_gift_snapshot
            or order.source_order_id or order.inviter_commission or order.boss_discount
            or order.promo_discount or order.funding_terms is not None
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()):
        raise SettlementError('原双陪小时单付款或优惠范围待核对')
    reservation = Reservation.objects.filter(order=order, status=Reservation.Status.CONVERTED).first()
    if (not reservation or reservation.required_provider_count != 2 or reservation.service_id != order.service_id
            or reservation.duration_minutes <= 0 or reservation.duration_minutes % 60
            or reservation.end_time - reservation.start_time != timedelta(minutes=reservation.duration_minutes)
            or (reservation.customer_id, reservation.customer_account_id, reservation.customer_business_cycle)
               != (order.customer_id, order.customer_account_id, order.business_cycle)):
        raise SettlementError('原双陪预约归属待核对')
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet')[:2])
    if len(payments) != 1:
        raise SettlementError('原双陪付款凭证不唯一')
    payment = payments[0]
    if (payment.coin_units_per_coin != LEGACY_COIN_UNITS
            or not order.customer_account_id
            or not _valid_credit(payment, order_id=order.pk, amount=-order.amount,
                                 kind=Transaction.TxType.PAY, units=LEGACY_COIN_UNITS)
            or (payment.wallet.account_id, payment.wallet.user_id) != (order.customer_account_id, order.customer_id)):
        raise SettlementError('原双陪付款金额、归属或单位待核对')
    seats = list(reservation.seats.all())
    shares = list(order.providers.all()[:3])
    assignments = {row.provider_account_id: row for row in shares}
    if (len(seats) != 2 or len(shares) != 2 or len(assignments) != 2 or {row.number for row in seats} != {1, 2}
            or set(assignments) != {seat.provider_account_id for seat in seats}
            or sum(row.settlement_base for row in assignments.values()) != order.amount):
        raise SettlementError('原双陪席位付款份额待核对')
    coupon = None
    if order.coupon_discount:
        from .dual_hourly_coupon import verified
        coupon = verified(order, payment, reservation, seats, assignments, lock=lock)
    bases = {}
    for seat in seats:
        row = assignments[seat.provider_account_id]
        if (seat.status != ReservationSeat.Status.CONFIRMED or not seat.provider_account_id
                or not seat.provider_id or not seat.provider_business_cycle or not seat.confirmed_at
                or row.provider_id != seat.provider_id or row.provider_business_cycle != seat.provider_business_cycle
                or row.released_at or row.commission_type != 'PERCENT' or not row.settlement_base
                or row.provider_income != compute_provider_income(row.settlement_base, commission_rate=row.commission_rate)):
            raise SettlementError('原双陪席位、陪玩或原抽成待核对')
        bases[seat.number] = DualHourlySeatBasis(seat.number, seat.provider_account_id, seat.provider_business_cycle,
            payment.pk, reservation.duration_minutes * 60,
            coupon['seats'][seat.number - 1]['original'] if coupon else row.settlement_base, row.settlement_base,
            row.commission_rate, payment.coin_units_per_coin, row.pk, row.provider_id, coupon)
    return bases


def preview_dual_hourly_seat(order_id, seat_number, *, actor, actual_seconds):
    """Internal trial calculation, not joint confirmation or permission to write."""
    store = current_store()
    if actor is None or store is None or actor._state.db != store.database_alias:
        raise PermissionDenied('无法核验本店订单身份')
    if actor.account_type not in ('BOSS', 'PROVIDER'):
        raise PermissionDenied('仅本单老板或目标席陪玩可试算')
    if type(seat_number) is not int or seat_number not in (1, 2):
        raise ValidationError('提前完成席位无效')
    orders = Order.objects.filter(pk=order_id)
    if actor.account_type == 'BOSS':
        orders = orders.filter(customer_account_id=actor.pk)
    else:
        orders = orders.filter(reservation__seats__number=seat_number,
                               reservation__seats__provider_account_id=actor.pk)
    order = orders.first()
    if order is None:
        raise PermissionDenied('仅本单老板或目标席陪玩可试算')
    if (order.status != Order.Status.IN_SERVICE or not order.in_service_at or order.settled_at
            or order.refund_records.exists() or order.addon_intents.filter(payment__isnull=False).exists()):
        raise SettlementError('该订单不在可试算服务范围')
    basis = read_dual_hourly_seat_basis(order, seat_number)
    if actor.account_type == 'PROVIDER' and basis.provider_account_id != actor.pk:
        raise PermissionDenied('仅本单老板或目标席陪玩可试算')
    _participant_cycle(order, basis, actor)
    if order.provider_completion_facts.filter(provider_account_id=basis.provider_account_id).exists():
        raise SettlementError('该席服务已结束')
    # Until per-seat start proof is wired in, the team start is a conservative bound.
    if (type(actual_seconds) is not int or actual_seconds <= 0
            or actual_seconds > (now() - order.in_service_at) // timedelta(seconds=1)):
        raise ValidationError('试算时长超出可核对的服务时长')
    billable = early_completion_seconds(basis.purchased_seconds, actual_seconds,
                                        threshold_seconds=current_rules()['threshold_seconds'])
    return basis.amounts(billable)


def _confirmation_data(row):
    if row is None:
        return None
    return {'id': row.pk, 'account_id': row.actor_id, 'business_cycle': row.business_cycle,
            'actual_seconds': row.actual_seconds, 'confirmed_at': row.confirmed_at.isoformat()}


def _latest_confirmations(agreement):
    return {party: agreement.confirmations.filter(party=party).order_by('-pk').first()
            for party in ('BOSS', 'PROVIDER')}


def _agreed_confirmations(agreement):
    confirmations = _latest_confirmations(agreement)
    boss, provider = confirmations['BOSS'], confirmations['PROVIDER']
    return confirmations if boss and provider and boss.actual_seconds == provider.actual_seconds else None


@dataclass(frozen=True)
class HourlySeatAmounts:
    refund_amount: int
    provider_income: int
    shop_income: int


def hourly_seat_amounts(original_paid, *, purchased_seconds, billable_seconds, commission_rate):
    """Price one undiscounted percentage-commission seat in the original wallet unit.

    Inputs are the selected seat's original payment share and proven billed
    duration, never the order total. This does not confirm or post a refund.
    """
    if (type(original_paid) is not int or original_paid <= 0
            or type(purchased_seconds) is not int or purchased_seconds <= 0 or purchased_seconds % HOUR_SECONDS
            or type(billable_seconds) is not int or not 0 < billable_seconds <= purchased_seconds
            or billable_seconds % (HOUR_SECONDS // 2)
            or type(commission_rate) is not int or not 0 <= commission_rate <= 100):
        raise SettlementError('原席位付款、计费时长或抽成比例待核对')
    refund = original_paid * (purchased_seconds - billable_seconds) // purchased_seconds
    retained = original_paid - refund
    provider_income = compute_provider_income(retained, commission_rate=commission_rate)
    return HourlySeatAmounts(refund, provider_income, retained - provider_income)


def shared_coupon_seat_amounts(paid, *, original, purchased_seconds, billable_seconds, commission_rate, coupon, scale):
    paid *= scale
    original *= scale
    prorated = hourly_seat_amounts(paid, purchased_seconds=purchased_seconds,
                                  billable_seconds=billable_seconds, commission_rate=commission_rate)
    unused = original * (purchased_seconds - billable_seconds) // purchased_seconds
    retained = original - unused
    if coupon['original'] * scale - unused >= coupon['threshold'] * scale:
        retained = max(0, retained - (original - paid))
    if retained > paid:
        return prorated
    income = compute_provider_income(retained, commission_rate=commission_rate)
    return HourlySeatAmounts(paid - retained, income, retained - income)


def _state(order, baseline, agreement, *, rules=None, confirmations=None):
    if agreement:
        rules = {'threshold_seconds': agreement.threshold_seconds, 'version': agreement.threshold_version}
    data = {'order_id': order.pk, 'state': 'AWAITING_CONFIRMATIONS', 'purchased_seconds': baseline.purchased_seconds,
            'threshold_seconds': rules['threshold_seconds'], 'threshold_version': rules['version'],
            'boss_confirmation': None, 'provider_confirmation': None, 'agreed_seconds': None, 'billable_seconds': None,
            'refund_amount': None, 'refund_coins': None, 'coin_units_per_coin': COIN_HUNDREDTHS}
    if not agreement:
        return data
    confirmations = confirmations if confirmations is not None else _latest_confirmations(agreement)
    durations = []
    for party, actor, cycle in (('BOSS', order.customer_account_id, order.business_cycle),
                               ('PROVIDER', baseline.assignment.provider_account_id, baseline.assignment.provider_business_cycle)):
        row = confirmations[party]
        if row and (row.actor_id != actor or row.business_cycle != cycle
                    or row.confirmed_at < baseline.stint.started_at + timedelta(seconds=row.actual_seconds)
                    or (agreement.applied_at and row.confirmed_at > agreement.applied_at)):
            raise SettlementError('实际服务时长的确认人、周期或时间待核对')
        data[f'{party.lower()}_confirmation'] = _confirmation_data(row)
        if row:
            durations.append(row.actual_seconds)
    if not durations:
        raise SettlementError('小时单确认凭证缺失')
    if len(durations) == 1:
        data['state'] = 'AWAITING_OTHER_PARTY'
    elif durations[0] != durations[1]:
        data['state'] = 'DISAGREEMENT'
    else:
        actual = durations[0]
        try:
            billable = early_completion_seconds(
                baseline.purchased_seconds, actual, threshold_seconds=agreement.threshold_seconds)
        except ValidationError as exc:
            raise SettlementError('预约小时单购买时长或取整门槛待核对') from exc
        refund_amount = -baseline.payment.amount * (baseline.purchased_seconds - billable) // baseline.purchased_seconds
        data.update(state='APPLIED' if agreement.applied_at else 'AGREED', billable_seconds=billable,
                    agreed_seconds=actual, refund_amount=refund_amount, refund_coins=refund_amount // COIN_HUNDREDTHS)
    return data


def _open_basis(order, agreement=None, *, completing=False):
    if order.settled_at or (not completing and (order.status != Order.Status.IN_SERVICE or order.completed_at)):
        raise SettlementError('仅正在履约的预约小时单可确认提前完成')
    if (order.payment_status != Order.PaymentStatus.PAID or order.refund_records.exists()
            or order.aftersales.filter(status='OPEN').exists()
            or order.transactions.filter(status=Transaction.Status.SUCCESS).filter(
                Q(tx_type__in=[Transaction.TxType.REFUND, Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME])
                | Q(reversal_of__isnull=False)).exists()):
        raise SettlementError('本单已有资金变动或售后，须先核对')
    baseline = _basis(order, agreement=agreement)
    from .precise_settlement import verify_plan
    verify_plan(order, order.precise_settlement, [baseline.assignment])
    require_cash_deposit(baseline.assignment, lock=completing)
    return baseline


def require_cash_deposit(assignment, *, lock=False):
    from users.models import EscortProfile
    from wallet.deposit_amounts import precise_cash_deposit_ready
    profiles = EscortProfile.objects.filter(user_id=assignment.provider_id, account_id=assignment.provider_account_id)
    if lock:
        profiles = profiles.select_for_update()
    if not precise_cash_deposit_ready(profiles.first()):
        raise SettlementError('预约小时单陪玩的现金押金待核对')


def _refund_effects(baseline, data):
    rate = baseline.assignment.commission_rate
    effects = {'wallet_coin_units_per_coin': COIN_HUNDREDTHS, 'hourly_completion_version': 2 if rate else 1}
    if rate:
        retained = -baseline.payment.amount - data['refund_amount']
        provider_income = compute_provider_income(retained, commission_rate=rate)
        effects['hourly_retained_split'] = {
            'plan_id': baseline.plan_id, 'share_id': baseline.share_id, 'commission_rate': rate,
            'boss_confirmation_id': data['boss_confirmation']['id'],
            'provider_confirmation_id': data['provider_confirmation']['id'],
            'retained_amount': retained, 'provider_income': provider_income, 'shop_income': retained - provider_income,
        }
    return effects


def verify_applied(order, agreement):
    refund = agreement.refund
    returned = refund.customer_transaction.amount if refund and refund.customer_transaction_id else 0
    baseline = _basis(order, agreement=agreement, returned=returned)
    data = _state(order, baseline, agreement)
    if (data['state'] != 'APPLIED' or returned != data['refund_amount'] or not order.completed_at
            or agreement.applied_at != order.completed_at or order.status != Order.Status.COMPLETED):
        raise SettlementError('预约小时单提前完成的时长或退款凭证待核对')
    if returned:
        tx = refund.customer_transaction
        effects = _refund_effects(baseline, data)
        if (order.payment_status != Order.PaymentStatus.PARTIALLY_REFUNDED or order.refunded_at != agreement.applied_at
                or refund.order_id != order.pk or refund.recovered_amount or refund.negotiated_allocation
                or not isinstance(refund.benefit_effects, dict)
                or any(refund.benefit_effects.get(key) != value for key, value in effects.items())
                or refund.amount != convert_coin_units(returned, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
                or refund.created_at != agreement.applied_at
                or (refund.operator_id, refund.operator_account_id) != (
                    baseline.assignment.provider_id, baseline.assignment.provider_account_id)
                or order.refund_records.exclude(pk=refund.pk).exists()
                or not _valid_credit(tx, order_id=order.pk, amount=returned, kind=Transaction.TxType.REFUND, units=COIN_HUNDREDTHS)
                or (tx.operator_id, tx.operator_account_id) != (refund.operator_id, refund.operator_account_id)
                or tx.wallet_id != baseline.payment.wallet_id or tx.pk <= baseline.payment.pk
                or tx.created_at < refund.created_at):
            raise SettlementError('预约小时单原路退差额流水待核对')
    elif refund or order.refunded_at or order.payment_status != Order.PaymentStatus.PAID or order.refund_records.exists():
        raise SettlementError('预约小时单应无退款')
    refund_ids = [refund.customer_transaction_id] if refund else []
    if order.transactions.filter(status=Transaction.Status.SUCCESS).filter(
            Q(tx_type=Transaction.TxType.REFUND) | Q(reversal_of__isnull=False)).exclude(pk__in=refund_ids).exists():
        raise SettlementError('预约小时单存在未核对的退款或冲正流水')
    return baseline, data


def posted_return(order):
    """Use only the applied receipt, with its original principal and cash event."""
    agreement = EarlyCompletionHours.objects.filter(order=order, applied_at__isnull=False).select_related(
        'refund__customer_transaction').first()
    return verify_applied(order, agreement) if agreement else None


def has_posted_return(order):
    return EarlyCompletionHours.objects.filter(order=order, refund__isnull=False, applied_at__isnull=False).exists()


def is_hourly_refund(refund):
    return (isinstance(refund.benefit_effects, dict) and 'hourly_completion_version' in refund.benefit_effects
            or hasattr(refund, 'hourly_completion'))


def verify_completion_receipt(order):
    agreement = EarlyCompletionHours.objects.filter(order=order).first()
    if agreement and agreement.applied_at:
        verify_applied(order, agreement)
        return True
    if ((agreement and _agreed_confirmations(agreement))
            or order.refund_records.filter(benefit_effects__has_key='hourly_completion_version').exists()):
        raise SettlementError('原预约结单缺少提前完成的执行凭证')
    return False


def require_provider_completion(order):
    if waits_for_dual_hourly_refund(order):
        from .state_machine import IllegalTransitionError
        raise IllegalTransitionError('双陪提前完成退款待核对，暂不能完成整单')
    agreement = EarlyCompletionHours.objects.filter(order=order).first()
    if agreement and _agreed_confirmations(agreement):
        from .state_machine import IllegalTransitionError
        raise IllegalTransitionError('双方已确认提前完成时长，请由本单陪玩提交结单凭证')


def verify_refund(order, refund):
    agreement = EarlyCompletionHours.objects.filter(order=order, refund=refund).first()
    if not agreement:
        raise SettlementError('原预约小时单退款缺少执行凭证')
    verify_applied(order, agreement)
    return agreement.refund.customer_transaction


def _summary(order, agreement):
    if agreement and agreement.applied_at:
        return verify_applied(order, agreement)[1]
    if agreement and order.status == Order.Status.COMPLETED:
        state = _state(order, _basis(order, agreement=agreement), agreement)
        if state['state'] == 'AGREED':
            raise SettlementError('已完成的小时单缺少双方协议的入账凭证')
        return {**state, 'state': 'CLOSED_WITHOUT_AGREEMENT'}
    baseline = _open_basis(order, agreement)
    return _state(order, baseline, agreement, rules=current_rules() if not agreement else None)


def detail_summary(order, account=None):
    if order.price_unit_snapshot not in HOURLY_UNITS:
        return None
    if account and (account.account_type, account.pk) not in (
            ('BOSS', order.customer_account_id), ('PROVIDER', order.provider_account_id)):
        return None
    agreement = EarlyCompletionHours.objects.filter(order=order).first()
    if not agreement and (not settings.EARLY_COMPLETION_HOURS_ENABLED or order.status != Order.Status.IN_SERVICE):
        return None
    try:
        if account:
            _participant_cycle(order, _assignment(order), account)
        return _summary(order, agreement)
    except PermissionDenied:
        return None
    except (SettlementError, EarlyCompletionConflict, ValidationError):
        return {'state': 'REVIEW'} if agreement else None


def apply_locked(order, *, operator, actor):
    """Complete an agreed return under the transition's order and money locks."""
    agreement = EarlyCompletionHours.objects.filter(order=order).first()
    if not agreement:
        return
    confirmations = _agreed_confirmations(agreement)
    if not confirmations:
        return
    baseline = _open_basis(order, agreement, completing=True)
    if agreement.applied_at or baseline.assignment.provider_account_id != actor.pk:
        raise SettlementError('提前完成只能由本单陪玩本人提交结单凭证')
    accounts = {row.pk: (row.account_type, row.business_cycle) for row in ClubAccount.objects.select_for_update()
        .filter(pk__in=[order.customer_account_id, actor.pk], is_active=True, can_login=True,
                license_membership_active=True).order_by('pk')}
    if (accounts.get(order.customer_account_id) != ('BOSS', order.business_cycle)
            or accounts.get(actor.pk) != ('PROVIDER', baseline.assignment.provider_business_cycle)
            or actor.business_cycle != baseline.assignment.provider_business_cycle):
        raise SettlementError('本单双方门店账号周期已变化，提前完成凭证待核对')
    data = _state(order, baseline, agreement, confirmations=confirmations)
    if data['state'] != 'AGREED':
        raise SettlementError('提前完成须由老板和陪玩确认同一实际时长')
    for field in ('boss_confirmation', 'provider_confirmation'):
        if datetime.fromisoformat(data[field]['confirmed_at']) > order.completed_at:
            raise SettlementError('提前完成时间早于双方确认，须先核对')
    agreement.applied_at = order.completed_at
    returned = data['refund_amount']
    if returned:
        from common.logging_utils import new_trace_id
        from engagement.default_funding_refunds import refund_default_sources
        from wallet.notifier import notify_wallet_update
        from .services import _credit_wallet
        reason = '预约小时单提前完成退差额'
        refund = OrderRefund.objects.create(order=order,
            amount=convert_coin_units(returned, COIN_HUNDREDTHS, LEGACY_COIN_UNITS),
            reason=reason, operator=operator, operator_account=actor, created_at=order.completed_at,
            benefit_effects=_refund_effects(baseline, data))
        refund_default_sources(order, refund.amount, wallet_units=COIN_HUNDREDTHS)
        credit = _credit_wallet(order=order, amount=returned, tx_type=Transaction.TxType.REFUND,
            remark=f'{reason}：{order.order_no}', event='order.refund.hourly_completion', trace_id=new_trace_id(),
            user_id=order.customer_id, account_id=order.customer_account_id,
            coin_units_per_coin=COIN_HUNDREDTHS,
            operator=operator, operator_account=actor)
        refund.customer_transaction = credit
        refund.save(update_fields=['customer_transaction'])
        agreement.refund = refund
        order.payment_status = Order.PaymentStatus.PARTIALLY_REFUNDED
        order.refunded_at = order.completed_at
        order.save(update_fields=['payment_status', 'refunded_at'])
        transaction.on_commit(lambda: notify_wallet_update(credit.wallet), robust=True)
    agreement.save(update_fields=['applied_at', 'refund'])
    verify_applied(order, agreement)
    if returned:
        from .refunds import schedule_refund_notices
        schedule_refund_notices(order, refund.amount, partial=True)


def _replay_confirmation(order, actor, cycle, actual, receipt, fingerprint):
    body = receipt.response
    if (receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint or not isinstance(body, dict)
            or not isinstance(body.get('result'), dict) or body['result'].get('order_id') != order.pk
            or type(body.get('confirmation_id')) is not int):
        raise EarlyCompletionConflict('请求编号已用于其他时长确认或业务')
    result = body['result']
    row = EarlyCompletionHoursConfirmation.objects.filter(pk=body['confirmation_id'], agreement__order=order,
        actor=actor, party=actor.account_type, business_cycle=cycle, actual_seconds=actual).first()
    if not row or result.get(f'{actor.account_type.lower()}_confirmation') != _confirmation_data(row):
        raise EarlyCompletionConflict('本次提前完成的原确认凭证待核对')
    for party in ('BOSS', 'PROVIDER'):
        saved = result.get(f'{party.lower()}_confirmation')
        if saved is not None and party != actor.account_type:
            other = row.agreement.confirmations.filter(pk=saved.get('id'), party=party).first() if isinstance(saved, dict) else None
            if not other or _confirmation_data(other) != saved:
                raise EarlyCompletionConflict('对方当时的提前完成凭证待核对')
    return _body(result, status=201)


class HoursConfirmationInput(serializers.Serializer):
    actual_seconds = serializers.IntegerField(min_value=1, max_value=2147483647)
    client_request_id = serializers.CharField(max_length=64)


class EarlyCompletionHoursView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, order_id):
        with transaction.atomic():
            order = get_object_or_404(_visible_orders(request).select_for_update(), pk=order_id)
            assignment = _assignment(order)
            _participant_cycle(order, assignment, request.account)
            agreement = EarlyCompletionHours.objects.filter(order=order).first()
            try:
                if not agreement:
                    self._require_enabled()
                data = _summary(order, agreement)
            except SettlementError as exc:
                raise EarlyCompletionConflict(str(exc)) from exc
            return _body(data)

    @api_lock_conflict
    @transaction.atomic
    def post(self, request, order_id):
        order = get_object_or_404(_visible_orders(request).select_for_update(), pk=order_id)
        actor = request.account
        serializer = HoursConfirmationInput(data=request.data)
        if (not isinstance(request.data, dict) or set(request.data) != set(serializer.fields)
                or type(request.data['actual_seconds']) is not int):
            raise ValidationError('请提交实际服务的整数秒数及请求编号')
        serializer.is_valid(raise_exception=True)
        actual = serializer.validated_data['actual_seconds']
        key = normalize_request_id(serializer.validated_data['client_request_id'])
        if key.startswith(DERIVED_KEY_PREFIX):
            raise ValidationError('请求编号不可使用服务端保留前缀')
        assignment = _assignment(order)
        cycle = _participant_cycle(order, assignment, actor, lock=True)
        fingerprint = sha256(f'{order.pk}:{assignment.pk}:{cycle}:{actor.account_type}:{actual}'.encode()).hexdigest()
        receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
        if receipt:
            return _replay_confirmation(order, actor, cycle, actual, receipt, fingerprint)
        agreement = EarlyCompletionHours.objects.filter(order=order).first()
        if agreement is None:
            self._require_enabled()
        try:
            baseline = _open_basis(order, agreement)
            if agreement and _state(order, baseline, agreement)['state'] == 'AGREED':
                raise SettlementError('双方已经确认同一服务时长，请查看原凭证')
            confirmed_at = now()
            if confirmed_at - baseline.stint.started_at < timedelta(seconds=actual):
                raise ValidationError('实际时长不能超过从本人入队起已过的秒数')
            if not claim_idempotency_key(account=actor, request_id=key, scope=SCOPE):
                raise SettlementError('请求编号已用于其他业务')
            if agreement is None:
                rules = current_rules()
                agreement = EarlyCompletionHours.objects.create(order=order, reservation=baseline.reservation,
                    assignment=assignment, work_stint=baseline.stint, payment=baseline.payment,
                    purchased_seconds=baseline.purchased_seconds, threshold_seconds=rules['threshold_seconds'],
                    threshold_version=rules['version'])
            confirmation = EarlyCompletionHoursConfirmation.objects.create(agreement=agreement, actor=actor, party=actor.account_type,
                business_cycle=cycle, actual_seconds=actual, confirmed_at=confirmed_at)
            data = _state(order, baseline, agreement)
        except SettlementError as exc:
            raise EarlyCompletionConflict(str(exc)) from exc
        IdempotencyKey.objects.filter(account=actor, request_id=key, scope=SCOPE).update(
            request_fingerprint=fingerprint, response={'result': data, 'confirmation_id': confirmation.pk})
        return _body(data, status=201)

    @staticmethod
    def _require_enabled():
        if not settings.EARLY_COMPLETION_HOURS_ENABLED:
            raise NotFound('预约小时单提前完成尚未开放')


@transaction.atomic
def confirm_dual_hourly_seat(order_id, seat_number, *, actor, actual_seconds):
    """Record an internal confirmation without ending service or moving money."""
    from wallet.settlement_clocks import sample

    store = current_store()
    if actor is None or store is None or actor._state.db != store.database_alias:
        raise PermissionDenied('无法核验本店订单身份')
    if actor.account_type not in ('BOSS', 'PROVIDER'):
        raise PermissionDenied('仅本单老板或目标席陪玩可确认')
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if order is None:
        raise PermissionDenied('仅本单老板或目标席陪玩可确认')
    preview_dual_hourly_seat(order_id, seat_number, actor=actor, actual_seconds=actual_seconds)
    basis = read_dual_hourly_seat_basis(order, seat_number)
    cycle = _participant_cycle(order, basis, actor, lock=True)
    return _record_dual_hourly_confirmation(order, basis, actor, cycle, actual_seconds, sample(fresh=True).at)


def _record_dual_hourly_confirmation(order, basis, actor, cycle, actual_seconds, confirmed_at, *, rules=None):
    from .early_completion_models import DualHourlyConfirmation

    seat = order.reservation.seats.get(number=basis.seat_number, provider_account_id=basis.provider_account_id)
    values = dict(payment_id=basis.payment_id, original_paid=basis.paid_amount,
                  commission_rate=basis.commission_rate, coin_units_per_coin=basis.coin_units_per_coin,
                  purchased_seconds=basis.purchased_seconds, actual_seconds=actual_seconds)
    agreement = DualHourlyAgreement.objects.filter(order=order, seat=seat).first()
    if agreement is None:
        rules = rules if rules is not None else current_rules()
        agreement = DualHourlyAgreement(order=order, seat=seat, **values,
            threshold_seconds=rules['threshold_seconds'], threshold_version=rules['version'])
        agreement.full_clean()
        agreement.save()
    elif any(getattr(agreement, field) != value for field, value in values.items()):
        raise EarlyCompletionConflict('该席已记录不同确认时长，或原付款依据需要核对')
    prior = agreement.confirmations.filter(party=actor.account_type).first()
    if prior:
        if prior.actor_id != actor.pk or prior.business_cycle != cycle:
            raise EarlyCompletionConflict('原确认人或账号周期待核对')
        return prior
    confirmation = DualHourlyConfirmation(agreement=agreement, actor=actor, party=actor.account_type,
                                           business_cycle=cycle, confirmed_at=confirmed_at)
    confirmation.full_clean()
    confirmation.save()
    return confirmation


@dataclass(frozen=True)
class DualHourlyPrincipalPlan:
    payment_id: int
    source_id: int
    lot_id: int
    seat_number: int
    refund_amount: int
    coin_units_per_coin: int


@transaction.atomic
def plan_dual_hourly_seat_principal(order_id, seat_number):
    """Read approved, uniquely provable principal; does not execute refunds."""
    if current_store() is None:
        raise PermissionDenied('无法核验本店订单身份')
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order:
        raise SettlementError('该订单不在可核对的单席退款范围')
    basis = read_dual_hourly_seat_basis(order, seat_number)
    plan, _, _, _ = _dual_hourly_principal(order, basis, lock=True)
    return plan


def _require_dual_hourly_principal_scope(order, refund):
    expected_status = Order.PaymentStatus.PARTIALLY_REFUNDED if refund else Order.PaymentStatus.PAID
    statuses = (Order.Status.IN_SERVICE, Order.Status.COMPLETED) if refund else (Order.Status.IN_SERVICE,)
    refund_ids = {refund.pk} if refund else set()
    credit_ids = {refund.customer_transaction_id} if refund else set()
    if (order.status not in statuses or order.payment_status != expected_status or not order.in_service_at
            or (not refund and order.settled_at) or set(order.refund_records.values_list('pk', flat=True)) != refund_ids
            or set(order.transactions.filter(tx_type='REFUND').values_list('pk', flat=True)) != credit_ids
            or order.addon_intents.filter(payment__isnull=False).exists()):
        raise SettlementError('该订单不在可核对的单席退款范围')


def _dual_hourly_original_source(order, basis, *, refund=None, lock=False):
    from engagement.models import DefaultPaymentPointsSnapshot

    payments = Transaction.objects.select_related('wallet')
    snapshots = DefaultPaymentPointsSnapshot.objects.filter(order=order)
    if lock:
        payments = payments.select_for_update()
        snapshots = snapshots.select_for_update()
    payment = payments.get(pk=basis.payment_id)
    snapshot = snapshots.first()
    try:
        verified = verify_default_principal_posting(order, payment.wallet)
        if not snapshot or snapshot.pk != verified.pk or snapshot.coin_units_per_coin != basis.coin_units_per_coin:
            raise ValidationError('原付款单位待核对')
        sources = verified_sources(order, snapshot, lock=lock)
    except ValidationError as exc:
        raise SettlementError('原付款来源不完整，不能预排单席退款') from exc
    if (len(sources) != 1 or sources[0].kind != 'PREPAID'
            or sources[0].refunded_amount != (refund.amount if refund else 0)
            or sources[0].amount != -payment.amount
            or (not refund and payment.wallet.coin_units_per_coin != basis.coin_units_per_coin)):
        raise SettlementError('该席原付款并非单一未退款本金来源，不能预排单席退款')
    return payment, sources[0]


def _require_dual_hourly_agreement(agreement, basis, refund=None):
    if (not agreement or agreement.seat.provider_account_id != basis.provider_account_id
            or agreement.refund_id != (refund.pk if refund else None)
            or (agreement.payment_id, agreement.original_paid, agreement.commission_rate,
                agreement.coin_units_per_coin, agreement.purchased_seconds) !=
               (basis.payment_id, basis.paid_amount, basis.commission_rate,
                basis.coin_units_per_coin, basis.purchased_seconds)):
        raise SettlementError('该席双方确认或原付款依据待核对')


def _dual_hourly_principal(order, basis, *, refund=None, lock=False):
    from django.core.exceptions import ValidationError as ModelValidationError

    _require_dual_hourly_principal_scope(order, refund)
    agreement = DualHourlyAgreement.objects.filter(order=order, seat__number=basis.seat_number).first()
    _require_dual_hourly_agreement(agreement, basis, refund)
    confirmations = list(agreement.confirmations.select_related('actor'))
    if len(confirmations) != 2 or {row.party for row in confirmations} != {'BOSS', 'PROVIDER'}:
        raise SettlementError('该席需要老板与目标陪玩双方确认')
    try:
        agreement.clean()
        for row in confirmations:
            if not refund:
                row.clean()
            else:
                # An applied receipt keeps the original participants even after a later account cycle.
                expected = ((order.customer_account_id, order.business_cycle) if row.party == 'BOSS'
                            else (basis.provider_account_id, basis.provider_business_cycle))
                if (row.actor_id, row.business_cycle) != expected or row.actor.account_type != row.party:
                    raise ModelValidationError('原确认身份与订单不一致')
    except ModelValidationError as exc:
        raise SettlementError('该席原确认身份或订单依据待核对') from exc

    payment, source = _dual_hourly_original_source(order, basis, refund=refund, lock=lock)
    billable = early_completion_seconds(basis.purchased_seconds, agreement.actual_seconds,
                                        threshold_seconds=agreement.threshold_seconds)
    quote = basis.amounts(billable)
    if not 0 < quote.refund_amount <= basis.paid_amount <= source.amount:
        raise SettlementError('该席没有可核的退款额度')
    return (DualHourlyPrincipalPlan(payment.pk, source.pk, source.allocation.lot_id, basis.seat_number,
                                    quote.refund_amount, basis.coin_units_per_coin), agreement, confirmations, source)


@transaction.atomic
def prepare_dual_hourly_seat_refund(order_id, seat_number):
    """Persist readiness of the exact source, not a financial or completion event."""
    from wallet.settlement_clocks import sample

    # The outer transaction keeps the plan's existing order and source locks.
    plan = plan_dual_hourly_seat_principal(order_id, seat_number)
    agreement = DualHourlyAgreement.objects.select_for_update().get(order_id=order_id, seat__number=seat_number)
    if agreement.ready_at is not None:
        if (agreement.ready_source_id, agreement.ready_amount) != (plan.source_id, plan.refund_amount):
            raise SettlementError('该席原退款准备记录与目前凭证不一致')
        return agreement
    agreement.ready_source_id = plan.source_id
    agreement.ready_amount = plan.refund_amount
    agreement.ready_at = sample(fresh=True).at
    if agreement.confirmations.filter(confirmed_at__gt=agreement.ready_at).exists():
        raise SettlementError('门店时钟早于双方确认时间，须先核对')
    agreement.save(update_fields=['ready_source', 'ready_amount', 'ready_at'])
    return agreement


def waits_for_dual_hourly_refund(order):
    return (order.escort_mode == Order.EscortMode.DOUBLE and order.price_unit_snapshot in HOURLY_UNITS
            and order.payment_status == Order.PaymentStatus.PAID
            and order.dual_hourly_agreements.filter(ready_at__isnull=False, refund__isnull=True).exists())


@dataclass(frozen=True)
class DualHourlySettlementPlan:
    principal: DualHourlyPrincipalPlan
    affected_provider_account_id: int
    affected_provider_income: int
    affected_shop_income: int
    other_provider_account_id: int
    other_provider_income: int
    other_shop_income: int
    original_payment_amount: int
    billable_seconds: int

    @property
    def shop_income(self):
        return self.affected_shop_income + self.other_shop_income


@transaction.atomic
def plan_dual_hourly_seat_settlement(order_id, seat_number):
    """Plan retained income for both seats without writing balances or assessing a platform fee."""
    # The outer transaction retains the already-verified original-source and order locks.
    principal = plan_dual_hourly_seat_principal(order_id, seat_number)
    order = Order.objects.get(pk=order_id)
    agreement = DualHourlyAgreement.objects.get(order=order, seat__number=seat_number)
    bases = _dual_hourly_bases(order)
    return _dual_hourly_settlement(order, principal, agreement, bases)


def _dual_hourly_settlement(order, principal, agreement, bases):
    if (agreement.ready_at is None or (agreement.ready_source_id, agreement.ready_amount)
            != (principal.source_id, principal.refund_amount)):
        raise SettlementError('该席退款准备凭证待核对')

    affected = bases[principal.seat_number]
    other = bases[3 - principal.seat_number]
    billable = early_completion_seconds(affected.purchased_seconds, agreement.actual_seconds,
                                        threshold_seconds=agreement.threshold_seconds)
    first = affected.amounts(billable)
    untouched_income = compute_provider_income(other.paid_amount, commission_rate=other.commission_rate)
    untouched_shop = other.paid_amount - untouched_income
    original_shop = (affected.paid_amount - compute_provider_income(affected.paid_amount,
                                                                   commission_rate=affected.commission_rate)
                     + untouched_shop)
    if (first.refund_amount != principal.refund_amount or original_shop != order.shop_income
            or order.provider_income != order.amount - original_shop
            or first.provider_income + first.shop_income + principal.refund_amount != affected.paid_amount
            or first.provider_income + first.shop_income + untouched_income + untouched_shop
               + principal.refund_amount != order.amount):
        raise SettlementError('双陪退款、陪玩收入及门店留存与原付款不符')
    return DualHourlySettlementPlan(principal, affected.provider_account_id, first.provider_income,
                                    first.shop_income, other.provider_account_id, untouched_income,
                                    untouched_shop, order.amount, billable)


@dataclass(frozen=True)
class DualHourlyRefundEvidence:
    settlement: DualHourlySettlementPlan
    original_coin_hundredths: int
    net_original_coin_hundredths: int
    fee_coin_hundredths: int


def _require_dual_hourly_cash_order(order, bases):
    from .models import OrderPrestartHandoff, OrderTransferSeatEvent

    if (order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL or order.service_clock_version is None
            or order.service_aftersale_hours is None or order.service_freeze_hours is None
            or order.service_deposit_percent is None or not 0 <= order.service_deposit_percent <= 100
            or (order.room_required_snapshot and not order.coupon_discount)
            or order.experience_kind or not order.requires_boss_selection
            or order.inviter_id or order.inviter_account_id or order.commission_allocation_pending or order.promotion_id
            or (not order.coupon_discount and order.used_coupons.exists())
            or hasattr(order, 'points_redemption') or hasattr(order, 'precise_settlement')
            or OrderTransferSeatEvent.objects.filter(seat__order=order).exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()):
        raise SettlementError('该订单不在可执行的双陪小时提前完成范围')

    if order.coupon_discount and order.room_required_snapshot != hasattr(order, 'room'):
        raise SettlementError('原订单的房间归属待核对')
    if (not order.coupon_discount and [bases[number].original_amount for number in (1, 2)]
            != split_settlement_bases(order.original_amount, 2)):
        raise SettlementError('原双陪席位原价份额待核对')
    original_income = sum(compute_provider_income(basis.paid_amount, commission_rate=basis.commission_rate)
                          for basis in bases.values())
    if (order.provider_income, order.shop_income) != (original_income, order.amount - original_income):
        raise SettlementError('双陪陪玩收入及门店留存与原付款不符')


def _require_unsettled_dual_hourly_order(order):
    if order.room_required_snapshot and (not hasattr(order, 'room') or order.room.objections.filter(status='OPEN').exists()
            or order.room.completion_requests.filter(status__in=['PENDING', 'VERIFIED']).exclude(
                confirmation__status='INVALIDATED').exists()):
        raise SettlementError('房间正在处理异议或结单申请，须先核对')
    if (order.completed_at or order.refunded_at or order.platform_service_fees.exists()
            or order.providers.filter(settled_at__isnull=False).exists()
            or order.aftersales.filter(status='OPEN').exists() or order.transactions.filter(
                Q(tx_type__in=['INCOME', 'SHOP_INCOME']) | Q(reversal_of__isnull=False)).exists()):
        raise SettlementError('本单已有结算、资金变动或售后，须先核对')


def _require_exact_dual_hourly_amounts(affected, billable_seconds, quote):
    exact = affected.amounts(billable_seconds, units=COIN_HUNDREDTHS)
    if (exact.refund_amount, exact.provider_income, exact.shop_income) != tuple(
            convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) for amount in (
                quote.refund_amount, quote.provider_income, quote.shop_income)):
        raise SettlementError('该席退款或原抽成重算结果超出十分位钱包精度')


def _dual_hourly_recharge(order, payment, source, units, *, refund=None):
    from wallet.closure_return_sources import _record_for_lot

    lot = source.allocation.lot
    recharge_evidence, _ = _record_for_lot(
        order.customer_account, lot, order.business_cycle, refund_observed_after=None)
    recharge = recharge_evidence[0] if recharge_evidence else None
    if (not recharge or recharge.recharge_tx.wallet_id != payment.wallet_id
            or recharge.recharge_tx.coin_units_per_coin != units
            or recharge.amount < source.amount or not recharge.recharge_tx.created_at <= payment.created_at <= order.in_service_at
            or (not refund and lot.coin_units_per_coin != units)):
        raise SettlementError('该席退款缺少唯一原充值本金凭证')
    if not refund and hasattr(recharge, 'wechat_receipt'):
        raise SettlementError('该席缺少本次支持的线下原充值凭证')
    return recharge


def _dual_hourly_stint(order, affected, payment):
    stints = list(order.work_stints.filter(account_id=affected.provider_account_id)[:2])
    if (len(stints) != 1 or not stints[0].started_at or not stints[0].entry_image
            or stints[0].incoming_id or stints[0].released_at or stints[0].started_at < payment.created_at):
        raise SettlementError('该席入队凭证待核对')
    return stints[0]


def _dual_hourly_original_fee_basis(order, units):
    from .platform_service_fee import _original_order_basis

    original = _original_order_basis(order)
    if original != convert_coin_units(order.original_amount, units, COIN_HUNDREDTHS):
        raise SettlementError('平台服务费的优惠前原价待核对')
    return original


def _dual_hourly_fee_amounts(order, refund_amount, units):
    from .platform_service_fee import fee_hundredths

    original = _dual_hourly_original_fee_basis(order, units)
    net = original - convert_coin_units(refund_amount, units, COIN_HUNDREDTHS)
    try:
        fee = fee_hundredths(net)
    except ValueError as exc:
        raise SettlementError('平台服务费的优惠前原价净额精度待核对') from exc
    return original, net, fee


def verify_dual_hourly_confirmation_scope(order, bases, seat_number, *, at, actual_seconds=None, agreement=None,
                                         lock=False):
    """Stop before promising a refund if the original service or money cannot be verified."""
    _require_dual_hourly_cash_order(order, bases)
    _require_unsettled_dual_hourly_order(order)
    _require_dual_hourly_principal_scope(order, None)
    if order.dual_hourly_agreements.exclude(seat__number=seat_number).exists():
        raise SettlementError('本单已选择另一个提前完成席位')
    affected = bases[seat_number]
    if agreement:
        _require_dual_hourly_agreement(agreement, affected)
    payment, source = _dual_hourly_original_source(order, affected, lock=lock)
    _dual_hourly_recharge(order, payment, source, affected.coin_units_per_coin)
    if not payment.wallet.is_active:
        raise SettlementError('原付款钱包待核对')
    stint = _dual_hourly_stint(order, affected, payment)
    if (actual_seconds is not None or not (agreement and agreement.ready_at)) and (
            stint.completed_at or order.provider_completion_facts.filter(
                provider_account_id=affected.provider_account_id).exists()):
        raise SettlementError('该席服务已结束，须在结单前确认')
    if actual_seconds is None and agreement is None:
        _dual_hourly_original_fee_basis(order, affected.coin_units_per_coin)
        return None
    actual = agreement.actual_seconds if actual_seconds is None else actual_seconds
    if actual > (at - max(stint.started_at, order.in_service_at)) // timedelta(seconds=1):
        raise ValidationError('实际时长不能超过从本人入队且订单开始服务起已过的秒数')
    rules = current_rules() if agreement is None else {
        'threshold_seconds': agreement.threshold_seconds, 'version': agreement.threshold_version,
    }
    billable = early_completion_seconds(affected.purchased_seconds, actual, threshold_seconds=rules['threshold_seconds'])
    quote = affected.amounts(billable)
    if not 0 < quote.refund_amount <= affected.paid_amount <= source.amount:
        raise SettlementError('该席没有可核的退款额度')
    _require_exact_dual_hourly_amounts(affected, billable, quote)
    _dual_hourly_fee_amounts(order, quote.refund_amount, affected.coin_units_per_coin)
    if agreement and agreement.ready_at and (agreement.ready_source_id, agreement.ready_amount) != (source.pk, quote.refund_amount):
        raise SettlementError('该席原退款准备记录与目前凭证不一致')
    return rules


def _dual_hourly_refund_evidence(order, bases, seat_number, *, refund=None, lock=False):
    from .platform_service_fee import RATE_BPS

    _require_dual_hourly_cash_order(order, bases)
    affected = bases[seat_number]
    principal, agreement, confirmations, source = _dual_hourly_principal(order, affected, refund=refund, lock=lock)
    settlement = _dual_hourly_settlement(order, principal, agreement, bases)
    quote = HourlySeatAmounts(principal.refund_amount, settlement.affected_provider_income, settlement.affected_shop_income)
    _require_exact_dual_hourly_amounts(affected, settlement.billable_seconds, quote)
    payment = agreement.payment
    lot = source.allocation.lot
    recharge = _dual_hourly_recharge(order, payment, source, principal.coin_units_per_coin, refund=refund)

    stint = _dual_hourly_stint(order, affected, payment)
    facts = list(order.provider_completion_facts.filter(provider_account_id=affected.provider_account_id)
                 .select_related('segment')[:2])
    if len(facts) != 1:
        raise SettlementError('该席结单凭证待核对')
    fact = facts[0]
    segment = fact.segment
    started = stint.started_at
    if (not fact.evidence or fact.completed_at != stint.completed_at
            or (segment and (segment.original_share != affected.original_amount or segment.released_at
                             or segment.attribution.order_id != order.pk or segment.provider_account_id != stint.account_id
                             or segment.started_at != started or segment.completion_image.name != fact.evidence))
            or not all(max(started, order.in_service_at) + timedelta(seconds=agreement.actual_seconds)
                       <= row.confirmed_at <= min(agreement.ready_at, fact.completed_at) for row in confirmations)
            or (not refund and not order.provider_reports.filter(provider_account_id=affected.provider_account_id,
                provider_id=affected.provider_id, amount=affected.paid_amount, commission_rate=affected.commission_rate,
                completion_image=fact.evidence).exists())):
        raise SettlementError('该席实际时长、双方确认时间或结单凭证待核对')

    original, net, fee = _dual_hourly_fee_amounts(order, principal.refund_amount, principal.coin_units_per_coin)

    proof = {DUAL_REFUND_PROOF: {
        'agreement_id': agreement.pk, 'seat_number': seat_number, 'payment_id': payment.pk,
        'source_id': source.pk, 'lot_id': lot.pk, 'recharge_id': recharge.pk,
        'completion_fact_id': fact.pk, 'work_stint_id': stint.pk,
        'confirmation_ids': {row.party: row.pk for row in confirmations},
        'actual_seconds': agreement.actual_seconds, 'threshold_seconds': agreement.threshold_seconds,
        'threshold_version': agreement.threshold_version,
        'coin_units_per_coin': principal.coin_units_per_coin, 'billable_seconds': settlement.billable_seconds,
        'affected_assignment_id': affected.assignment_id, 'other_assignment_id': bases[3 - seat_number].assignment_id,
        'affected_provider_income': settlement.affected_provider_income, 'other_provider_income': settlement.other_provider_income,
        'affected_shop_income': settlement.affected_shop_income, 'other_shop_income': settlement.other_shop_income,
        'original_coin_hundredths': original, 'net_original_coin_hundredths': net,
        'fee_rate_bps': RATE_BPS, 'fee_coin_hundredths': fee,
    }}
    if affected.shared_coupon:
        from .precise_discount import coupon_outcome
        other = bases[3 - seat_number]
        proof[DUAL_REFUND_PROOF]['shared_coupon'] = {
            'threshold': affected.shared_coupon['threshold'],
            'affected_original': affected.original_amount, 'affected_paid': affected.paid_amount,
            'other_original': other.original_amount, 'other_paid': other.paid_amount,
        }
        proof['order_coupon_results'] = coupon_outcome(affected.shared_coupon['coupon'], full=False)
    return DualHourlyRefundEvidence(settlement, original, net, fee), agreement, fact, proof


def applied_dual_hourly_refund(order):
    """Find the linked refund candidate. Callers must verify it before use."""
    if (order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED
            and order.escort_mode == Order.EscortMode.DOUBLE and order.price_unit_snapshot in HOURLY_UNITS):
        return order.refund_records.filter(dual_hourly_completion__isnull=False).first()
    return None


def verify_dual_hourly_refund(order, refund):
    """Rebuild the applied seat's source, retained split and fee basis from store records."""
    store = current_store()
    if (not store or order._state.db != store.database_alias or refund._state.db != store.database_alias
            or refund.order_id != order.pk):
        raise SettlementError('该席退款不属于本店订单')
    agreement = DualHourlyAgreement.objects.filter(order=order, refund=refund).first()
    if not agreement or agreement.seat.number not in (1, 2):
        raise SettlementError('该席提前完成缺少退款执行凭证')
    bases = _dual_hourly_bases(order)
    affected = bases[agreement.seat.number]
    evidence, _, fact, proof = _dual_hourly_refund_evidence(order, bases, agreement.seat.number, refund=refund)
    credit = refund.customer_transaction
    principal = evidence.settlement.principal
    if (refund.amount != principal.refund_amount or refund.benefit_effects != proof
            or refund.recovered_amount or refund.negotiated_allocation
            or not _valid_credit(credit, order_id=order.pk, amount=refund.amount, kind=Transaction.TxType.REFUND,
                                 units=principal.coin_units_per_coin)
            or credit.wallet_id != agreement.payment.wallet_id or credit.pk <= principal.payment_id
            or (refund.operator_id, refund.operator_account_id) != (affected.provider_id, affected.provider_account_id)
            or (credit.operator_id, credit.operator_account_id) != (refund.operator_id, refund.operator_account_id)
            or not fact.completed_at <= refund.created_at == credit.created_at == order.refunded_at):
        raise SettlementError('该席提前完成退款与实际返款流水不符')
    return evidence


def dual_hourly_fee_basis(payment, settled_at, gross, refund):
    """Return the net original fee basis only after both shares actually post."""
    from engagement.confirmation import aftersale_deadline
    from wallet.models import ProviderReport
    from wallet.settlement_clocks import require_clock
    from .service_settlement import verify_legacy_service_reports
    from .services import missing_report_evidence

    store = current_store()
    if not store or payment._state.db != store.database_alias or refund._state.db != store.database_alias:
        raise SettlementError('双陪小时单的原付款或退款不属于本店')
    order = payment.order
    if not order or order.status != Order.Status.COMPLETED or not settled_at or order.settled_at != settled_at:
        raise SettlementError('双陪小时单的实际收益尚待核对')
    evidence = verify_dual_hourly_refund(order, refund)
    split = evidence.settlement
    if (payment.pk != split.principal.payment_id or gross != evidence.original_coin_hundredths
            or refund.customer_transaction.created_at > settled_at):
        raise SettlementError('双陪小时单的平台服务费原付款或返款时点待核对')
    verify_legacy_service_reports(order, require_clock(), require_approved=True, require_chain=True)

    by_account = {row.provider_account_id: row for row in order.providers.all()}
    deadline = aftersale_deadline(order)
    expected = {}
    for account_id, amount in ((split.affected_provider_account_id, split.affected_provider_income),
                               (split.other_provider_account_id, split.other_provider_income)):
        row = by_account[account_id]
        report = order.provider_reports.filter(provider_account_id=account_id, provider_id=row.provider_id).first()
        if (not row.settled_at or not deadline or not deadline <= row.settled_at <= settled_at
                or not report or report.status != ProviderReport.Status.APPROVED or missing_report_evidence(report)
                or (report.amount, report.commission_rate, report.payout_amount)
                   != (row.settlement_base, row.commission_rate, row.provider_income)
                or not report.submitted_at or not report.audited_at or not (report.auditor_id or report.auditor_account_id)
                or not order.completed_at <= report.submitted_at <= report.audited_at <= row.settled_at
                or report.submitted_at + timedelta(hours=order.service_freeze_hours) > row.settled_at):
            raise SettlementError('双陪小时单的逐席收益入账时点待核对')
        if amount:
            expected[(Transaction.TxType.INCOME, account_id)] = (amount, row.provider_id, row.settled_at)
    if split.shop_income:
        expected[(Transaction.TxType.SHOP_INCOME, None)] = (split.shop_income, None, settled_at)

    credits = order.transactions.filter(tx_type__in=[Transaction.TxType.INCOME, Transaction.TxType.SHOP_INCOME])
    for tx in credits.select_related('wallet__user'):
        terms = expected.pop((tx.tx_type, tx.wallet.account_id), None)
        if (not terms or not _valid_credit(tx, order_id=order.pk, amount=terms[0], kind=tx.tx_type,
                                          units=split.principal.coin_units_per_coin)
                or tx.created_at != terms[2] or (tx.tx_type == Transaction.TxType.INCOME and tx.wallet.user_id != terms[1])
                or (tx.tx_type == Transaction.TxType.SHOP_INCOME
                    and (not tx.wallet.user_id or tx.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME))):
            raise SettlementError('双陪小时单的实际陪玩或门店收益流水待核对')
    if expected:
        raise SettlementError('双陪小时单缺少实际收益流水')
    return evidence.net_original_coin_hundredths


def apply_dual_hourly_seat_refund(order_id, seat_number, *, actor, client_request_id):
    """Internal application after the selected provider has submitted their own completion evidence."""
    from club_accounts.models import LegacyAccountMap
    from common.logging_utils import new_trace_id
    from engagement.default_funding_refunds import refund_default_sources
    from site_messages.order_refund_notice import record
    from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
    from wallet.notifier import notify_wallet_update
    from wallet.services import get_wallet
    from wallet.settlement_clocks import sample
    from .financial_lock import lock_order_money
    from .notifier import notify_order_update
    from .services import _credit_wallet
    from .team_fulfillment import complete_team_fulfillment, dual_hourly_other_completion_matches

    store = current_store()
    if not store or not actor or actor._state.db != store.database_alias or actor.account_type != 'PROVIDER':
        raise PermissionDenied('仅本店目标席陪玩可办理提前完成退款')
    if type(seat_number) is not int or seat_number not in (1, 2):
        raise ValidationError('提前完成席位无效')
    key = normalize_request_id(client_request_id)
    if (not isinstance(client_request_id, str) or not key or key != client_request_id.strip()
            or key.startswith(DERIVED_KEY_PREFIX)):
        raise ValidationError('请提交有效的提前完成请求编号')

    with transaction.atomic():
        pause = None
        try:
            admit_wallet_write()
        except WalletBookWritePaused as exc:
            pause = exc
        if pause is None and settings.PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED:
            from console.payroll_event_barrier import lock_payment_refund_events
            lock_payment_refund_events()
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if order:
            from .early_completion_models import TransferredHourlyAgreement

            agreement = TransferredHourlyAgreement.objects.filter(order=order).select_related(
                'transfer__next_segment', 'transfer__previous_segment').first()
            if agreement:
                from .dual_hourly_transfer_refund import apply_locked

                return apply_locked(order, agreement, seat_number, actor, key, pause=pause)
        if not order or not Reservation.objects.filter(order=order, seats__number=seat_number,
                                                       seats__provider_account=actor).exists():
            raise PermissionDenied('仅本店目标席陪玩可办理提前完成退款')
        bases = _dual_hourly_bases(order)
        affected = bases[seat_number]
        cycle = _participant_cycle(order, affected, actor)
        fingerprint = sha256(f'{order.pk}:{seat_number}:{cycle}'.encode()).hexdigest()
        receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
        if receipt:
            if (receipt.request_id != key or receipt.scope != DUAL_REFUND_SCOPE
                    or receipt.request_fingerprint != fingerprint or not isinstance(receipt.response, dict)
                    or type(receipt.response.get('refund_id')) is not int):
                raise EarlyCompletionConflict('请求编号已用于其他操作或席位')
            refund = order.refund_records.filter(pk=receipt.response['refund_id'], client_request_id=key,
                                                 request_fingerprint=fingerprint).first()
            if not refund:
                raise SettlementError('原单席退款回执待核对')
            verify_dual_hourly_refund(order, refund)
            return refund
        if pause is not None:
            raise pause
        if order.dual_hourly_agreements.filter(refund__isnull=False).exists():
            raise EarlyCompletionConflict('已办理单席提前完成，请按原请求编号查看')
        if not settings.EARLY_COMPLETION_HOURS_ENABLED:
            raise SettlementError('预约小时单提前完成尚未开放')
        if not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
            raise SettlementError('平台服务费尚未就绪或原费单待核对')
        _require_unsettled_dual_hourly_order(order)
        lock_order_money()
        wallet = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id,
                            for_update=True, create=False, bind_missing=False)
        accounts = dict(ClubAccount.objects.select_for_update().filter(
            pk__in=[actor.pk, order.customer_account_id]).order_by('pk').values_list('pk', 'business_cycle'))
        if (not wallet or not wallet.is_active or accounts != {actor.pk: cycle, order.customer_account_id: order.business_cycle}
                or not LegacyAccountMap.objects.filter(account=actor, legacy_user_id=affected.provider_id).exists()):
            raise SettlementError('原钱包或退款双方账号待核对')
        if affected.shared_coupon:
            bases = _dual_hourly_bases(order, lock=True)
        evidence, agreement, fact, proof = _dual_hourly_refund_evidence(order, bases, seat_number, lock=True)
        clock = sample(fresh=True)
        principal = evidence.settlement.principal
        if wallet.balance + principal.refund_amount > coin_amount_limit(principal.coin_units_per_coin):
            raise SettlementError('该席退款超过原钱包的余额上限')
        if fact.completed_at > clock.at or agreement.ready_at > clock.at:
            raise SettlementError('该席退款早于确认、就绪或结单时间')
        if not claim_idempotency_key(account=actor, request_id=key, scope=DUAL_REFUND_SCOPE):
            raise EarlyCompletionConflict('请求编号已用于其他操作或席位')

        reason = '双陪小时预约按席提前完成退差额'
        refund = OrderRefund.objects.create(order=order, amount=principal.refund_amount, reason=reason,
            operator_id=affected.provider_id, operator_account=actor, created_at=clock.at,
            client_request_id=key, request_fingerprint=fingerprint, benefit_effects=proof)
        refund_default_sources(order, refund.amount, wallet_units=principal.coin_units_per_coin)
        credit = _credit_wallet(order=order, amount=refund.amount, tx_type=Transaction.TxType.REFUND,
            remark=f'{reason}：{order.order_no}', event=DUAL_REFUND_SCOPE, trace_id=new_trace_id(),
            user_id=order.customer_id, account_id=order.customer_account_id, coin_units_per_coin=principal.coin_units_per_coin,
            posting_clock=clock, operator=refund.operator, operator_account=actor)
        refund.customer_transaction = credit
        refund.save(update_fields=['customer_transaction'])
        agreement.refund = refund
        agreement.save(update_fields=['refund'])
        order.payment_status = Order.PaymentStatus.PARTIALLY_REFUNDED
        order.refunded_at = clock.at
        order.save(update_fields=['payment_status', 'refunded_at'])
        verify_dual_hourly_refund(order, refund)
        saved = IdempotencyKey.objects.filter(account=actor, request_id=key, scope=DUAL_REFUND_SCOPE).update(
            request_fingerprint=fingerprint, response={'refund_id': refund.pk})
        if saved != 1:
            raise SettlementError('原单席退款回执待核对')
        if (not order.room_required_snapshot
                and dual_hourly_other_completion_matches(order, evidence.settlement.other_provider_account_id)):
            order = complete_team_fulfillment(order, operator=refund.operator, operator_account=actor)
        if affected.shared_coupon or order.status == Order.Status.COMPLETED:
            transaction.on_commit(lambda: notify_order_update(order), robust=True)
        transaction.on_commit(lambda: notify_wallet_update(credit.wallet), robust=True)
        refund_coins = refund.amount // LEGACY_COIN_UNITS
        record((refund, refund.amount, credit.pk), account_id=order.customer_account_id,
               legacy_user_id=order.customer_id, cycle=order.business_cycle, can_open_order=True,
               title='订单部分退款', preview=f'订单「{order.order_no}」已退还 {refund_coins} {current_currency_name()}至余额。')
        return refund
