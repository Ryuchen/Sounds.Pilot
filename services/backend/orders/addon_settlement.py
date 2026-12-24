"""Settlement of paid add-ons with their service order's funding and clocks."""
from django.conf import settings
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from .addon_funding import CombinedAddonFunding, include_paid_addons
from .models import OrderAddonPayment, OrderAddonSettlement
from .points_funding_plan import PointsFundingPlanError
from .settlement import SettlementError
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


def enabled(order=None):
    from .ordinary_addon_production import eligible as ordinary_addon_eligible
    from .negotiation_zero import ordinary_funding_enabled
    from .points_business_access import permits
    from .ordinary_transfer_capability import permits as ordinary_transfer_permits
    from .ordinary_funding_continuation import addon_settlement_active
    return bool((order is not None and any(permits(order, phase=phase, kind='addon') for phase in ('funding', 'settlement')))
                or (order is not None and permits(order, phase='settlement', kind='transfer'))
                or getattr(settings, 'ADDON_SETTLEMENT_INTERNAL_TESTING', False)
                or (order is not None and addon_settlement_active(order))
                or (order is not None and (ordinary_addon_eligible(order) or ordinary_funding_enabled(order)
                    or ordinary_transfer_permits(order, allow_addon_refund=True, allow_addon_handover=True))))


def has_paid_addons(order):
    return OrderAddonPayment.objects.filter(intent__order=order).exists()


def combined_terms(order, main_plan):
    if not has_paid_addons(order):
        return None
    if not enabled(order):
        raise SettlementError('加购收益结算尚未开放')
    try:
        combined = main_plan if isinstance(main_plan, CombinedAddonFunding) else include_paid_addons(order, main_plan)
    except (PointsFundingPlanError, ValidationError) as exc:
        raise SettlementError(str(exc)) from exc
    if not isinstance(combined, CombinedAddonFunding):
        raise SettlementError('加购资金计划不存在')
    payments = OrderAddonPayment.objects.filter(pk__in=combined.addon_payment_ids).select_related('intent__segment__attribution')
    if any(payment.intent.segment.attribution.order_id != order.pk for payment in payments):
        raise SettlementError('加购履约归属不属于主单')
    if any(payment.inviter_id != order.inviter_account_id for payment in payments):
        raise SettlementError('加购推荐人归属待核对')
    return combined


def settlement_facts(main, combined):
    """All cash sources and destinations, in settlement field order."""
    if combined is None:
        return (main.customer_coin_units, main.principal_units, 0, main.gift_units,
                main.compensation_units, main.additional_store_funding_units,
                main.provider_income_units, main.inviter_income_units, main.store_income_units)
    main_provider_income = main.provider_income_units - sum(amount for _, amount in combined.main_deductions)
    if combined.wallet_main_pending_deduction:
        from .points_native_addon import legacy_income_projection

        main_provider_income = legacy_income_projection(
            main.wallet_provider_income - combined.wallet_main_pending_deduction)
    return (main.customer_coin_units + combined.addon_paid_units,
            main.principal_units + combined.addon_principal_units,
            combined.addon_provider_recovery_units,
            main.gift_units + combined.addon_gift_units,
            main.compensation_units + combined.addon_compensation_units,
            combined.additional_store_funding_units,
            main_provider_income + combined.addon_provider_income_units,
            main.inviter_income_units + combined.addon_inviter_income_units,
            combined.store_income_units)


def _addon_amounts(part, legacy_units):
    if part.wallet_income is not None:
        return part.wallet_income, COIN_HUNDREDTHS, part.wallet_income
    amount = part.provider_income_units
    return amount, legacy_units, convert_coin_units(amount, LEGACY_COIN_UNITS, legacy_units)


def verify_addon_records(order, settlement, parts, persons, *, segment_ids=None):
    """跨结算版本的调用方需自行核对各版付款与履约段的并集。"""
    rows = _verified_addon_rows(order, settlement, parts, persons, segment_ids=segment_ids)
    return {(row.payment_id, row.segment_id) for row in rows}


def verified_paid_addons(order, settlement, parts, persons, *, segment_ids=None,
                         legacy_posting_units=LEGACY_COIN_UNITS, pre_cutover_segment_id=None,
                         incomplete='已结算陪玩的加购收益凭证不完整'):
    rows = _verified_addon_rows(order, settlement, parts, persons, segment_ids=segment_ids,
        legacy_posting_units=legacy_posting_units, pre_cutover_segment_id=pre_cutover_segment_id)
    segments = {person.segment_id for person in persons}
    expected = {(part.payment_id, part.segment_id) for part in parts if part.segment_id in segments}
    if {(row.payment_id, row.segment_id) for row in rows} != expected:
        raise SettlementError(incomplete)
    return rows


def _verified_addon_rows(order, settlement, parts, persons, *, segment_ids=None,
                         legacy_posting_units=LEGACY_COIN_UNITS, pre_cutover_segment_id=None):
    """Already posted earnings must still equal the current payment facts."""
    expected = {(part.payment_id, part.segment_id): part for part in parts}
    if len(expected) != len(parts):
        raise SettlementError('加购履约段重复')
    query = settlement.addon_settlements.select_for_update().select_related(
        'payment__intent', 'report', 'income_transaction__wallet')
    if segment_ids is not None:
        query = query.filter(segment_id__in=segment_ids)
    rows = list(query)
    main_by_report = {person.report_id: person for person in persons}
    for row in rows:
        part, tx = expected.get((row.payment_id, row.segment_id)), row.income_transaction
        if not part:
            raise SettlementError('已结算加购缺少原付款和履约段')
        legacy_units = LEGACY_COIN_UNITS if row.segment_id == pre_cutover_segment_id else legacy_posting_units
        amount, units, credit_amount = _addon_amounts(part, legacy_units)
        if (row.payment.intent.order_id != order.pk or row.amount != amount or row.report_id not in main_by_report
                or row.report.order_id != order.pk or row.report.provider_account_id != part.provider_account_id
                or main_by_report[row.report_id].segment_id != part.segment_id
                or main_by_report[row.report_id].settled_at != row.settled_at):
            raise SettlementError('已结算加购收益已变化，请核对')
        if row.amount:
            if (not tx or tx.order_id != order.pk or tx.wallet.account_id != part.provider_account_id
                    or tx.wallet.user_id != row.report.provider_id or tx.coin_units_per_coin != units
                    or tx.tx_type != Transaction.TxType.INCOME or tx.status != Transaction.Status.SUCCESS
                    or tx.remark != f'订单收入：{order.order_no} 加购 {part.payment_id}'
                    or tx.amount != credit_amount or tx.balance_after != tx.balance_before + tx.amount
                    or (units == COIN_HUNDREDTHS and not row.payment.paid_at <= row.settled_at <= tx.created_at)
                    or tx.reversal_of_id or tx.reversals.exists()):
                raise SettlementError('加购收益流水待核对')
            if part.wallet_income is None and units == COIN_HUNDREDTHS:
                from wallet.models import RefundDepositIncomeApplication

                if RefundDepositIncomeApplication.objects.filter(source_transaction=tx).exists():
                    raise SettlementError('跨单位加购收入存在未授权的押金补差')
        elif tx:
            raise SettlementError('零收益加购不应产生收入流水')
    return rows


def check_refund_recovery(profile, error):
    from wallet.models import RefundDepositDeficit, RefundDepositRecoveryPermit
    from wallet.refund_deposit import enabled as deficit_enabled
    from wallet.refund_recovery_order import tracking_enabled

    gap = RefundDepositDeficit.objects.filter(profile=profile, remaining__gt=0).exists()
    permit = RefundDepositRecoveryPermit.objects.filter(profile=profile, closed_at__isnull=True).exists()
    if ((gap or permit) and not deficit_enabled()) or (permit and not tracking_enabled()):
        raise SettlementError(error)
    return permit


def credit_earnings(order, profile, amount, units, *, remark, event, trace_id, converted=False):
    """已过冻结期。旧收益换算后只通知到账，不重做押金扣收。"""
    from .services import _credit_wallet
    from wallet.income import hold_provider_income

    income = _credit_wallet(order=order, amount=amount, tx_type=Transaction.TxType.INCOME,
        coin_units_per_coin=units, remark=remark, event=event, trace_id=trace_id,
        user_id=profile.user_id, account_id=profile.account_id)
    if income:
        if converted:
            from wallet.notifier import notify_wallet_update
            transaction.on_commit(lambda wallet=income.wallet: notify_wallet_update(wallet), robust=True)
        else:
            hold_provider_income(income, profile=profile, hold_hours=0, deposit_percent=order.service_deposit_percent,
                                 apply_without_hold=True, allow_precise_earnings_deposit=units == COIN_HUNDREDTHS)
    return income


def settle_refunded_person(order, settlement, parts, *, snapshot, assignment, report, profile,
                           amount, now, event, trace_id, units=LEGACY_COIN_UNITS):
    """退款后的主单收益与该席位加购同事务记账。金额按原单位存证。"""
    from .models import OrderPointsRefundSettlement
    if (assignment.settled_at or assignment.order_id != order.pk or report.order_id != order.pk
            or (assignment.provider_id, assignment.provider_account_id) != (profile.user_id, profile.account_id)
            or (report.provider_id, report.provider_account_id) != (profile.user_id, profile.account_id)):
        raise SettlementError('陪玩结算状态或报单归属待核对')
    income = credit_earnings(order, profile, convert_coin_units(amount, LEGACY_COIN_UNITS, units), units,
        remark=f'订单收入：{order.order_no}', event=event, trace_id=trace_id, converted=units == COIN_HUNDREDTHS)
    person = settlement.persons.model.objects.create(settlement=settlement, segment=snapshot.segment,
        report=report, income_transaction=income, amount=amount, settled_at=now)
    if parts:
        settle_person_addons(order, settlement, parts, snapshot=snapshot, assignment=assignment, report=report,
                             profile=profile, now=now, trace_id=trace_id, legacy_posting_units=units)
    assignment.settled_at = now
    assignment.save(update_fields=['settled_at'])
    if not amount and isinstance(settlement, OrderPointsRefundSettlement):
        from wallet.refund_recovery_order import close_for_zero_points_refund
        close_for_zero_points_refund(profile, person)
    return person


def settle_person_addons(order, settlement, parts, *, snapshot, assignment, report, profile, now, trace_id,
                        legacy_posting_units=LEGACY_COIN_UNITS):
    """Pay the person's add-ons only after the same report and clocks mature."""
    from .models import OrderPointsRefundSettlement
    parent = ({'refund_settlement': settlement} if isinstance(settlement, OrderPointsRefundSettlement)
              else {'order_settlement': settlement})
    if (assignment.provider_id, assignment.provider_account_id) != (profile.user_id, profile.account_id):
        raise SettlementError('加购陪玩档案归属待核对')
    settled = set(settlement.addon_settlements.values_list('payment_id', 'segment_id'))
    for part in parts:
        if part.provider_account_id != assignment.provider_account_id or (part.payment_id, part.segment_id) in settled:
            continue
        if part.segment_id != snapshot.segment_id:
            raise SettlementError('加购履约段与陪玩报单不一致')
        amount, units, credit_amount = _addon_amounts(part, legacy_posting_units)
        income = credit_earnings(order, profile, credit_amount, units,
            remark=f'订单收入：{order.order_no} 加购 {part.payment_id}', event='order.addon_settle.provider',
            trace_id=trace_id, converted=part.wallet_income is None and units == COIN_HUNDREDTHS)
        OrderAddonSettlement.objects.create(payment_id=part.payment_id, segment_id=part.segment_id, **parent,
            report=report, amount=amount, income_transaction=income, settled_at=now)
