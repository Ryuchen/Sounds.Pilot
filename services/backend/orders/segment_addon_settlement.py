"""Release add-on earnings with the corresponding transferred service segments."""
from django.conf import settings
from django.db.models import Exists, OuterRef, Q

from .models import OrderAddonSettlement, OrderSegmentAddonSettlement, OrderSegmentReport
from .settlement import SettlementError
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.settlement_clocks import (ClockConflict, receipt, record,
                                      require_clock, verify_observation)


def segment_earnings(shares):
    """同一陪玩多次接回同一笔加购时，只合并同付款、同履约段的收益。保留凭证顺序。"""
    merged = {}
    for payment_id, share in shares:
        key = payment_id, share['segment_id'], share['provider_id']
        merged[key] = merged.get(key, 0) + share['income']
    return [{'payment_id': payment, 'segment_id': segment, 'provider_account_id': provider,
             'provider_income_units': amount} for (payment, segment, provider), amount in merged.items()]


def ordinary_parts_locked(order, endings):
    from rest_framework.exceptions import ValidationError
    from .addon_completion import verify_accepted
    from .addon_handover import assert_no_pending_handover, current_responsibilities
    from .models import OrderAddonPayment

    shares = []
    for payment in OrderAddonPayment.objects.select_for_update().filter(intent__order=order).order_by('pk'):
        try:
            assert_no_pending_handover(payment)
            _, responsibilities = current_responsibilities(payment, lock=True)
            for part in responsibilities:
                if part['is_current'] and part['segment_id'] in endings:
                    execution = endings[part['segment_id']]
                    if not execution:
                        raise ValidationError('加购负责人终止凭证缺失')
                    verify_accepted(order, payment, execution, part)
                shares.append((payment.pk, part))
        except ValidationError as exc:
            raise SettlementError('加购完成或交接尚未确认') from exc
    # 普通单的既有清单按键排序，积分单按付款历史与交接顺序留证。
    return sorted(segment_earnings(shares), key=lambda row: (
        row['payment_id'], row['segment_id'], row['provider_account_id']))


def _parts(manifest):
    funding = manifest.plan.get('points_funding') or manifest.plan.get('ordinary_transfer_funding') or {}
    return funding.get('addons', [])


def enabled():
    from .addon_settlement import enabled as addon_enabled
    return bool(getattr(settings, 'ADDON_SEGMENT_SETTLEMENT_INTERNAL_TESTING', False) and addon_enabled())


def validate_records(order, manifest, people, known, *, clock=None, prior=None, account_id=None, postings=None):
    clock = require_clock(clock)
    from .segment_settlement import _valid_tx

    parts = _parts(manifest)
    expected = {(p['payment_id'], p['segment_id']): p for p in parts}
    if len(expected) != len(parts):
        raise SettlementError('加购履约段重复')
    query = manifest.addon_settlements.select_for_update().select_related(
        'segment', 'report', 'payment__intent', 'income_transaction__wallet')
    if account_id is not None:
        query = query.filter(segment__provider_account_id=account_id)
    ordinary = OrderAddonSettlement.objects.filter(payment_id=OuterRef('payment_id'), segment_id=OuterRef('segment_id'))
    rows = list(query.annotate(has_ordinary=Exists(ordinary)))
    from wallet.models import SettlementClockEvidence

    clocks = {(item.subject_type, item.subject_id): item for item in SettlementClockEvidence.objects.filter(
        Q(subject_type='PERSON', operation='PERSON', subject_id__in=[p.pk for p in people.values()])
        | Q(subject_type='ADDON', operation='ADDON', subject_id__in=[row.pk for row in rows]), order=order)}
    deposits = set()
    for row in rows:
        part = expected.get((row.payment_id, row.segment_id))
        person = people.get(row.segment.provider_account_id)
        if (not part or not person or row.payment.intent.order_id != order.pk
                or row.report.segment_id != row.segment_id or row.segment_id not in person.segment_ids
                or part['provider_account_id'] != row.segment.provider_account_id
                or row.amount != part['provider_income_units'] or row.settled_at != person.settled_at
                or row.has_ordinary):
            raise SettlementError('加购逐段结算记录待核对')
        person_clock = clocks.get(('PERSON', person.pk))
        addon_clock = clocks.get(('ADDON', row.pk))
        verify_observation(person_clock, person.settled_at, clock)
        verify_observation(addon_clock, row.settled_at, clock)
        if (not person_clock or not addon_clock
                or person_clock.clock_evidence != addon_clock.clock_evidence):
            raise ClockConflict('加购与主单逐段结算未使用同一时钟证据')
        if row.amount:
            income = row.income_transaction
            units = COIN_HUNDREDTHS if prior is not None and person.pk not in prior else LEGACY_COIN_UNITS
            if not _valid_tx(income, order=order, account_id=person.account_id,
                    amount=convert_coin_units(row.amount, LEGACY_COIN_UNITS, units),
                    kind=Transaction.TxType.INCOME, units=units, postings=postings):
                raise SettlementError('加购逐段收益流水待核对')
            if units == COIN_HUNDREDTHS:
                from club_accounts.models import LegacyAccountMap
                from wallet.models import IncomeHold, RefundDepositIncomeApplication
                from .segment_wallet_cutover import precise_deposit_pair

                if (income.remark != f'订单收入：{order.order_no} 加购 {row.payment_id}'
                        or income.created_at < row.settled_at
                        or not LegacyAccountMap.objects.filter(account_id=person.account_id,
                            legacy_user_id=income.wallet.user_id).exists()
                        or IncomeHold.objects.filter(income_transaction=income).exists()):
                    raise SettlementError('百分位加购逐段收益的时点或归属待核对')
                application = RefundDepositIncomeApplication.objects.filter(source_transaction=income).select_related('profile').first()
                if application and (application.available_amount != income.amount or application.applied_amount
                        or application.account_id != person.account_id or application.profile.account_id != person.account_id
                        or application.profile.user_id != income.wallet.user_id or application.repayments.exists()):
                    raise SettlementError('百分位加购逐段收益的押金补差待核对')
                debit, credit = precise_deposit_pair(order, income, [row.segment_id])
                if debit:
                    deposits.update((debit.pk, credit.pk))
            elif prior is not None and person.pk in prior:
                from .segment_wallet_cutover import legacy_addon_deposit_pair

                debit, credit = legacy_addon_deposit_pair(order, manifest, income, [row.segment_id],
                    remark=f'订单收入：{order.order_no} 加购 {row.payment_id}')
                if debit:
                    deposits.update((debit.pk, credit.pk))
            known.add(row.income_transaction_id)
        elif row.income_transaction_id:
            raise SettlementError('零收益加购存在流水')
    paid = {(row.payment_id, row.segment_id) for row in rows}
    required = {key for key, part in expected.items() if part['provider_account_id'] in people}
    if paid != required:
        raise SettlementError('已结算陪玩的加购记录不完整')
    return deposits


def settle_person(order, manifest, person, profile, *, now, trace_id, units):
    from .addon_settlement import credit_earnings

    clock = require_clock(now)
    person_clock = receipt(order, 'PERSON', person.pk, 'PERSON')
    if (not person_clock or person_clock.observed_at != clock.at
            or person_clock.clock_evidence != clock.evidence):
        raise ClockConflict('逐人结算时钟证据缺失或与加购结算不一致')
    parts = _parts(manifest)
    for part in parts:
        if part['provider_account_id'] != person.account_id:
            continue
        if part['segment_id'] not in person.segment_ids:
            raise SettlementError('加购不属于陪玩的履约段')
        report = OrderSegmentReport.objects.get(segment_id=part['segment_id'])
        amount = part['provider_income_units']
        income = credit_earnings(order, profile, convert_coin_units(amount, LEGACY_COIN_UNITS, units), units,
            remark=f'订单收入：{order.order_no} 加购 {part["payment_id"]}', event='order.addon_settle.segment',
            trace_id=trace_id)
        addon = OrderSegmentAddonSettlement.objects.create(payment_id=part['payment_id'], segment_id=part['segment_id'],
            manifest=manifest, report=report, amount=amount, income_transaction=income, settled_at=clock.at)
        record(order, 'ADDON', addon.pk, 'ADDON', clock)
