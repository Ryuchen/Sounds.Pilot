"""Isolated settlement of one negotiated, points-paid service refund."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from club_accounts.models import LegacyAccountMap
from stores.db import transaction
from users.models import EscortProfile
from wallet.models import ProviderReport, Transaction
from wallet.money import LEGACY_COIN_UNITS
from common.canonical_json import digest
from .report_eligibility import report_wait_reason, segment_report_error, settlement_wait_reason
from .models import (Order, OrderPointsFundingAllocation,
                     OrderPointsRefundSettlement, OrderPointsRefundSettlementFunding,
                     OrderProvider, PointsNegotiationPosting)
from .points_checkout import require_isolated_checkout
from .points_funding_evidence import VerifiedFirstRefundFunding, verify_order_funding
from .points_funding_plan import PointsFundingPlanError
from .points_refunded_funding import partial_waiver_funding
from .settlement import SettlementError
from .addon_settlement import check_refund_recovery, settle_refunded_person


def enabled():
    from .points_business_access import permits
    if permits(phase='settlement', kind='service') or permits(phase='settlement', kind='addon'):
        return True
    if not (getattr(settings, 'SERVICE_POINTS_REFUNDED_SETTLEMENT_TESTING', False)
            and getattr(settings, 'SERVICE_POINTS_REFUNDED_FUNDING_TESTING', False)):
        return False
    try:
        require_isolated_checkout()
    except ValidationError:
        return False
    return True


def _deadline(order, posting, account_id):
    affected = account_id in posting.proposal.affected_accounts
    start = posting.accepted_at if posting.termination_in_service and affected else order.completed_at
    if not start or order.service_aftersale_hours is None:
        raise SettlementError('积分退款后的售后时限待核对')
    return start + timedelta(hours=order.service_aftersale_hours)


def _person_amount(posting, snapshot, *, report=None):
    """审核时点的报单金额和当前应付额共用同一份额，只取各自时点的加购扣减。"""
    from .addon_main_deduction import deductions_at
    if report and report.audited_at and report.audited_at < posting.created_at:
        return snapshot.income_at_entry
    account = snapshot.segment.provider_account_id
    prior = next((row.get('prior_addon_deduction', 0) for row in posting.participants
                  if row.get('account_id') == account), 0)
    share = posting.shares.filter(account_id=account).first()
    before = report.audited_at if report else None
    deduction = (prior if report and not before else
                 deductions_at(posting.proposal.case.order, before=before).get(account, 0))
    amount = (share.retained_income if share else snapshot.income_at_entry - prior) - (deduction - prior)
    if not report and (deduction < prior or amount < 0):
        raise SettlementError('加购退款后的主单个人收益待核对')
    return amount


def invalid_zero_permit(order, person, assignment):
    from wallet.models import RefundDepositRecoveryPermit
    permit = RefundDepositRecoveryPermit.objects.select_related('profile').filter(zero_points_refund_person=person).first()
    return permit is not None and (
        person.amount != 0 or permit.account_id != assignment.provider_account_id
        or permit.profile.user_id != assignment.provider_id or permit.order_id != order.pk
        or permit.close_reason != 'ZERO_POINTS_REF_SETTLED' or not permit.closed_at
        or permit.income_application_id or permit.zero_income_settlement_id or permit.zero_negotiated_share_id)


def _check_person(order, posting, person, snapshot, assignment):
    amount, report = _person_amount(posting, snapshot), person.report
    if (person.segment_id != snapshot.segment_id or person.amount != amount or assignment.settled_at != person.settled_at
            or not order.completed_at or person.settled_at < order.completed_at or person.settled_at > timezone.now()
            or _deadline(order, posting, assignment.provider_account_id) > person.settled_at
            or report_wait_reason(order, report, person.settled_at)
            or segment_report_error(order, report, assignment, snapshot, person.settled_at)
            or report.payout_amount != _person_amount(posting, snapshot, report=report)):
        raise SettlementError('积分退款后的陪玩报单或结算时限待核对')
    from .points_settlement import income_matches
    if not income_matches(order, person, assignment):
        raise SettlementError('积分退款后的陪玩收入流水待核对' if amount else '零收益不应产生陪玩收入流水')
    tx = person.income_transaction
    from wallet.models import RefundDepositRecoveryPermit
    if RefundDepositRecoveryPermit.objects.filter(account_id=assignment.provider_account_id,
            order=order, closed_at__isnull=True).exists():
        from wallet.models import IncomeHold
        pending = bool(tx and IncomeHold.objects.filter(income_transaction=tx, wallet_id=tx.wallet_id,
            released_at__isnull=True, cancelled_at__isnull=True, amount=tx.amount,
            deposit_amount=0, recovered_amount=0, priority_opening_evidence__isnull=False).exists())
        if not pending:
            raise SettlementError('退款后的补差接单机会尚未正确关闭')
    if invalid_zero_permit(order, person, assignment):
        raise SettlementError('退款后的零收益补差凭证异常')


def first_refund_locked(order):
    waiver = partial_waiver_funding(order.pk)
    funding = verify_order_funding(order.pk, allow_finalized=True, include_net_allocations=True)
    if not isinstance(funding, VerifiedFirstRefundFunding) or (waiver is not None and waiver != funding.plan):
        raise PointsFundingPlanError('首次协商退款资金版本不一致')
    return funding


def _addon_facts_from_history(order, history):
    """Match the verified history to each person's current add-on share."""
    if not history:
        return (0, 0, 0, 0, 0, 0), ()
    from .addon_funding import AddonFundingPart
    from .addon_handover import current_responsibilities
    from .models import OrderAddonPayment
    payments = {row.pk: row for row in OrderAddonPayment.objects.select_for_update().filter(
        intent__order=order, pk__in=[item['payment_id'] for item in history])}
    parts = []
    for item in history:
        payment = payments.get(item['payment_id'])
        if not payment:
            raise SettlementError('退款后的加购付款凭证缺失')
        _, responsibilities = current_responsibilities(payment, lock=True)
        if payment.handovers.filter(status='ACCEPTED').exists() and payment.refund_records.exists():
            from .points_addon_handover_refund_facts import settlement_parts
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                verified = settlement_parts(payment.refund_records.order_by('created_at', 'pk').first())
            except DjangoValidationError as exc:
                raise SettlementError('接替加购退款后的逐段收益凭证待核对') from exc
            expected = {}
            for row in verified:
                key = (row['segment_id'], row['provider_account_id'])
                expected[key] = expected.get(key, 0) + row['provider_income_units']
            actual = {}
            for row in responsibilities:
                key = (row['segment_id'], row['provider_id'])
                actual[key] = actual.get(key, 0) + row['income']
            if actual != expected:
                raise SettlementError('接替加购退款后的个人收益不一致')
        grouped = {}
        for row in responsibilities:
            key = (row['segment_id'], row['provider_id'])
            grouped[key] = grouped.get(key, 0) + row['income']
        if sum(grouped.values()) != item['provider_units']:
            raise SettlementError('退款后的加购收益份额待核对')
        parts.extend(AddonFundingPart(payment.pk, account, segment, amount)
                     for (segment, account), amount in grouped.items())
    fields = ('paid_units', 'principal_units', 'gift_units', 'compensation_units', 'recovery_units', 'provider_units')
    return tuple(sum(item[key] for item in history) for key in fields), tuple(parts)


def _facts(plan, addon=(0, 0, 0, 0, 0, 0)):
    paid, principal, gift, compensation, recovery, provider = addon
    return (plan.net_coin_units - paid, plan.net_principal_units - principal,
            plan.net_gift_units - gift, plan.net_compensation_units - compensation,
            plan.planned_provider_external_units - recovery, plan.required_units,
            plan.provider_income_units - provider, plan.inviter_income_units, plan.store_income_units, *addon)


def reserve_refund_locked(posting, facts, uses, collected, *, existing=None):
    """整单先记应付与补资份额。改写前由调用方核对已付人员及加购。"""
    if not transaction.get_connection().in_atomic_block:
        raise SettlementError('退款结算须在门店事务内执行')
    values = dict(zip(OrderPointsRefundSettlement.AMOUNTS, facts, strict=True), collected_units=collected)
    if existing is None:
        settlement = OrderPointsRefundSettlement.objects.create(posting=posting, **values)
    else:
        if existing.posting_id != posting.pk or existing.finalized_at:
            raise SettlementError('退款结算原凭证不匹配或已经结清')
        settlement = existing
        for field, value in values.items():
            setattr(settlement, field, value)
        settlement.save(update_fields=list(values))
        settlement.funding_uses.all().delete()
    OrderPointsRefundSettlementFunding.objects.bulk_create([
        OrderPointsRefundSettlementFunding(settlement=settlement, allocation_id=pk, amount=amount)
        for pk, amount in uses])
    return settlement


def close_refund_locked(order, settlement, now, trace_id, *, followup):
    """所有责任席位均已核清后，按已核验的结算凭证入账。"""
    from .services import _credit_wallet
    from .points_rounding_settlement import post as post_rounding

    if order.transactions.filter(status=Transaction.Status.SUCCESS, reversal_of__isnull=True).filter(
            Q(tx_type=Transaction.TxType.SHOP_INCOME) |
            Q(tx_type=Transaction.TxType.INCOME, remark=f'推荐分佣：{order.order_no}')).exists():
        raise SettlementError('后续退款门店或推荐收益已有流水' if followup else '退款后的门店或推荐收益已有流水')
    event = 'order.points_followup_settle' if followup else 'order.points_refund_settle'
    if order.inviter_id or order.inviter_account_id:
        tx = _credit_wallet(order=order, amount=settlement.inviter_units, tx_type=Transaction.TxType.INCOME,
            remark=f'推荐分佣：{order.order_no}', event=f'{event}.inviter', trace_id=trace_id,
            verify_fee_at_close=not followup, user_id=order.inviter_id, account_id=order.inviter_account_id)
        settlement.inviter_transaction = tx
        if tx and tx.wallet.account_id:
            from club_accounts.models import ClubAccount
            if ClubAccount.objects.filter(pk=tx.wallet.account_id, account_type=ClubAccount.AccountType.BOSS).exists():
                from engagement.models import PointFundingLot
                PointFundingLot.objects.create(account_id=tx.wallet.account_id,
                    source_key=f'points-refund-settlement-referral:{settlement.pk}',
                    kind=PointFundingLot.Kind.PREPAID, remaining=tx.amount)
    rounding = post_rounding(order, settlement.store_units, trace_id)
    settlement.store_transaction = _credit_wallet(order=order, amount=settlement.store_units - rounding,
        tx_type=Transaction.TxType.SHOP_INCOME, remark=f'平台收入：{order.order_no}',
        event=f'{event}.store', trace_id=trace_id, platform=True)
    settlement.finalized_at = now
    settlement.save(update_fields=['inviter_transaction', 'store_transaction', 'finalized_at'])
    order.settled_at = now
    fields = ['settled_at']
    if not followup:
        order.settlement_store_funding = settlement.funding_units
        order.settlement_addon_contribution = _addon_contribution(order, settlement)
        fields.extend(['settlement_store_funding', 'settlement_addon_contribution'])
    order.save(update_fields=fields)


def _funding_rows(order):
    from django.db.models import Q
    rows = list(OrderPointsFundingAllocation.objects.select_for_update().filter(
        Q(redemption__order=order) | Q(service_order=order)).order_by('pk'))
    return net_funding_rows(rows)


def net_funding_rows(rows):
    from .points_funding_evidence import net_allocations
    result = []
    for pk, net in net_allocations(rows, 'refund'):
        if net < 0:
            raise SettlementError('退款后的补资释放金额异常')
        if net:
            result.append((pk, net))
    return result


def _prior_paid_person(order, posting, snapshots, assignments, addon_parts=()):
    """Use the original paid person without creating a second settlement."""
    from .models import PointsFirstRefundPaidPersonEvidence, OrderPointsSettlement
    from .points_settlement import _verify_person
    evidence = PointsFirstRefundPaidPersonEvidence.objects.select_for_update().filter(
        posting=posting).select_related('person__settlement', 'person__segment',
                                        'person__report', 'person__income_transaction__wallet').first()
    if not evidence:
        return None
    person = evidence.person
    source = OrderPointsSettlement.objects.select_for_update().filter(order=order, pk=person.settlement_id).first()
    snapshot = next((row for row in snapshots if row.segment_id == person.segment_id), None)
    assignment = assignments.get(person.segment.provider_account_id)
    release = getattr(posting, 'funding_release_evidence', None)
    payload = [posting.pk, person.pk, person.amount, person.income_transaction_id, evidence.allocation_snapshot]
    from .points_funding_release import _net_allocations
    if (not source or source.redemption_id != posting.points_refund.redemption_id
            or source.finalized_at or source.inviter_transaction_id or source.store_transaction_id
            or source.persons.count() != 1 or not snapshot or not assignment
            or not release or release.original_settlement_id != source.pk
            or evidence.allocation_snapshot != _net_allocations(
                release.allocations, release.prior_addon_release_snapshot)[0]
            or evidence.evidence_hash != digest(payload, sorted_keys=False)
            or person.settled_at >= posting.created_at
            or posting.shares.filter(account_id=person.segment.provider_account_id).exists()
            or person.amount != _person_amount(posting, snapshot)):
        raise SettlementError('首退前已付人员或原补资凭证异常')
    from .addon_main_deduction import deductions_at
    deduction = deductions_at(order, before=person.settled_at).get(person.segment.provider_account_id, 0)
    _verify_person(order, person, snapshot, assignment, deduction=deduction)
    from .points_first_paid_source import verify_original_addons
    from django.core.exceptions import ValidationError as DjangoValidationError
    try:
        _, paid_addons = verify_original_addons(order, source, person, posting.created_at)
    except DjangoValidationError as exc:
        raise SettlementError('首退前已付加购收益凭证异常') from exc
    expected = {(part.payment_id, part.segment_id): part.provider_income_units for part in addon_parts
                if part.provider_account_id == person.segment.provider_account_id}
    if ({(row.payment_id, row.segment_id): row.amount for row in paid_addons} != expected
            or len(expected) != len(paid_addons)):
        raise SettlementError('首退前已付加购与退款后份额不一致')
    return person


def _addon_contribution(order, settlement):
    from .compensation import collected
    covered = settlement.collected_units - collected(order, settlement.compensation_units)
    if not 0 <= covered <= settlement.addon_compensation_units:
        raise SettlementError('主单与加购的赔付扣收不一致')
    return max(0, settlement.addon_principal_units + covered + settlement.addon_recovered_units
               - settlement.addon_provider_units)


def _check_final(order, settlement, plan, snapshots, assignments, addon_parts=()):
    persons = {row.segment_id: row for row in settlement.persons.select_for_update()
               .select_related('report', 'income_transaction__wallet')}
    prior = _prior_paid_person(order, settlement.posting, snapshots, assignments, addon_parts)
    if prior and prior.segment_id in persons:
        raise SettlementError('原已付人员被重复结算')
    if set(persons) | ({prior.segment_id} if prior else set()) != {row.segment_id for row in snapshots}:
        raise SettlementError('退款后的逐人结算凭证不完整')
    for snapshot in snapshots:
        if not prior or prior.segment_id != snapshot.segment_id:
            _check_person(order, settlement.posting, persons[snapshot.segment_id], snapshot,
                          assignments[snapshot.segment.provider_account_id])
    if addon_parts:
        from .addon_settlement import verify_addon_records
        paid = verify_addon_records(order, settlement, addon_parts, persons.values())
        prior_addons = ({(row.payment_id, row.segment_id) for row in
                         prior.settlement.addon_settlements.filter(segment_id=prior.segment_id)} if prior else set())
        if paid & prior_addons or paid | prior_addons != {(part.payment_id, part.segment_id) for part in addon_parts}:
            raise SettlementError('退款后的加购收益尚未全部结算')
    if (settlement.finalized_at != order.settled_at or not settlement.finalized_at
            or any(row.settled_at > settlement.finalized_at for row in persons.values())
            or (prior and prior.settled_at > settlement.finalized_at)):
        raise SettlementError('退款后的整单结算时间不一致')
    addon_contribution = _addon_contribution(order, settlement)
    if (order.settlement_store_funding != settlement.funding_units
            or order.settlement_addon_contribution != addon_contribution):
        raise SettlementError('退款后的整单补资汇总不一致')
    _check_destinations(order, settlement, plan)


def _check_destinations(order, settlement, plan):
    """Verify final store/referral credits for either refund settlement."""
    from .points_rounding_settlement import verify as verify_rounding
    rounding, destinations = verify_rounding(order, plan.store_income_units)
    for tx, amount, kind in ((settlement.inviter_transaction, plan.inviter_income_units, 'inviter'),
                             (settlement.store_transaction, plan.store_income_units - rounding, 'store')):
        if not amount:
            if tx:
                raise SettlementError('零金额不应产生结算流水')
            continue
        if (not tx or tx.order_id != order.pk or tx.amount != amount or tx.status != Transaction.Status.SUCCESS
                or tx.coin_units_per_coin != LEGACY_COIN_UNITS
                or tx.balance_after != tx.balance_before + tx.amount or tx.reversal_of_id or tx.reversals.exists()):
            raise SettlementError('退款后的门店或推荐收益流水待核对')
        if kind == 'inviter':
            if (tx.tx_type != Transaction.TxType.INCOME or tx.remark != f'推荐分佣：{order.order_no}'
                    or (order.inviter_id and tx.wallet.user_id != order.inviter_id)
                    or (order.inviter_account_id and tx.wallet.account_id != order.inviter_account_id)):
                raise SettlementError('退款后的推荐收益归属待核对')
            if tx.wallet.account_id:
                from club_accounts.models import ClubAccount
                if ClubAccount.objects.filter(pk=tx.wallet.account_id, account_type=ClubAccount.AccountType.BOSS).exists():
                    from engagement.models import PointFundingLot
                    if not PointFundingLot.objects.filter(account_id=tx.wallet.account_id,
                        source_key=f'points-refund-settlement-referral:{settlement.pk}',
                        kind=PointFundingLot.Kind.PREPAID, remaining__lte=tx.amount).exists():
                        raise SettlementError('退款后的推荐收益本金来源待核对')
        else:
            from wallet.models import get_platform_wallet
            if (tx.tx_type != Transaction.TxType.SHOP_INCOME or tx.wallet_id != get_platform_wallet(for_update=True).pk
                    or tx.remark != f'平台收入：{order.order_no}'):
                raise SettlementError('退款后的门店收益归属待核对')
        destinations.append(tx.pk)
    actual = set(order.transactions.filter(status=Transaction.Status.SUCCESS).filter(
        Q(tx_type=Transaction.TxType.SHOP_INCOME) |
        Q(tx_type=Transaction.TxType.INCOME, remark=f'推荐分佣：{order.order_no}')).values_list('pk', flat=True))
    if actual != set(destinations):
        raise SettlementError('退款后的门店或推荐收益流水数量异常')


def verified_person_display(report):
    """Read settlement status without moving money or advancing clocks."""
    if not enabled() or not report.order_id:
        return 'REVIEW', None
    from django.db import DatabaseError
    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=report.order_id)
            from .financial_lock import lock_order_money
            lock_order_money()
            funding = first_refund_locked(order)
            plan = funding.plan
            posting = PointsNegotiationPosting.objects.get(points_refund__redemption__order=order)
            addon, addon_parts = _addon_facts_from_history(order, funding.addon_history)
            if not any(item.get('account_id') == report.provider_account_id and item.get('provider_id') == report.provider_id
                       for item in posting.participants):
                return 'REVIEW', None
            settlement = OrderPointsRefundSettlement.objects.select_for_update().filter(posting=posting).first()
            if not settlement:
                unexpected = order.transactions.filter(tx_type=Transaction.TxType.INCOME,
                    status=Transaction.Status.SUCCESS, remark=f'订单收入：{order.order_no}').exists()
                return ('REVIEW' if order.settled_at or unexpected else 'WAITING'), None
            if not funding.fully_funded or not settlement.matches(_facts(plan, addon), funding.uses, plan.collected_units):
                return 'REVIEW', None
            from .points_service_participation import service_snapshots
            snapshots = service_snapshots(order)
            assignments = {row.provider_account_id: row for row in OrderProvider.objects.filter(
                order=order, pk__in=[item['assignment_id'] for item in posting.participants])}
            people = list(settlement.persons.select_related('report', 'income_transaction__wallet'))
            by_segment = {row.segment_id: row for row in snapshots}
            if (len(snapshots) != len(posting.participants) or len(assignments) != len(snapshots)
                    or any(row.segment_id not in by_segment for row in people)
                    or report.provider_account_id not in assignments
                    or assignments[report.provider_account_id].provider_id != report.provider_id):
                return 'REVIEW', None
            for person in people:
                snapshot = by_segment[person.segment_id]
                assignment = assignments.get(snapshot.segment.provider_account_id)
                if not assignment:
                    return 'REVIEW', None
                _check_person(order, posting, person, snapshot, assignment)
            prior = _prior_paid_person(order, posting, snapshots, assignments, addon_parts)
            if prior and any(person.segment_id == prior.segment_id for person in people):
                return 'REVIEW', None
            if addon_parts or settlement.addon_settlements.exists():
                from .addon_settlement import verify_addon_records
                verify_addon_records(order, settlement, addon_parts, people)
            settled_segments = {person.segment_id for person in people}
            if prior:
                settled_segments.add(prior.segment_id)
            for snapshot in snapshots:
                if snapshot.segment_id in settled_segments:
                    continue
                assignment = assignments.get(snapshot.segment.provider_account_id)
                if (not assignment or assignment.settled_at or order.transactions.filter(
                        tx_type=Transaction.TxType.INCOME, status=Transaction.Status.SUCCESS,
                        remark=f'订单收入：{order.order_no}', wallet__user_id=assignment.provider_id).exists()):
                    return 'REVIEW', None
            if order.settled_at:
                _check_final(order, settlement, plan, snapshots, assignments, addon_parts)
            elif settlement.finalized_at or settlement.inviter_transaction_id or settlement.store_transaction_id:
                return 'REVIEW', None
            mine = (prior if prior and prior.report_id == report.pk else
                    next((person for person in people if person.report_id == report.pk), None))
            return ('SETTLED', mine.settled_at) if mine else ('REVIEW' if order.settled_at else 'WAITING', None)
    except (PointsFundingPlanError, SettlementError, ValidationError, DatabaseError, Order.DoesNotExist,
            PointsNegotiationPosting.DoesNotExist, PointsNegotiationPosting.MultipleObjectsReturned):
        return 'REVIEW', None


def settle_refunded_points_order(order, *, operator=None, operator_account=None, trace_id=None):
    """Reserve a fully funded order, then release each independently matured share."""
    if not enabled() or not transaction.get_connection().in_atomic_block:
        raise SettlementError('积分退款后的收益结算尚未开放')
    from .points_business_access import configured, permits
    if configured() and not (permits(order, phase='settlement', kind='service') or permits(order, phase='settlement', kind='addon')):
        raise SettlementError('积分退款结算上下文与订单不一致')
    with transaction.atomic():
        return _settle_refunded_points_order(order, operator=operator, operator_account=operator_account, trace_id=trace_id)


def _settle_refunded_points_order(order, *, operator=None, operator_account=None, trace_id=None):
    order = Order.objects.select_for_update().get(pk=order.pk)
    if order.status != Order.Status.COMPLETED or not order.completed_at:
        return []
    from engagement.models import ConsumptionConfirmation
    confirmed = bool(order.consumption_confirmed_at or ConsumptionConfirmation.objects.filter(
        order=order, reversed_at__isnull=True).exists())
    if confirmed and not order.settled_at:
        raise SettlementError('退款后的会员实销已存在，须先核对')
    from .financial_lock import lock_order_money
    lock_order_money()
    from .models import OrderPointsRedemption
    from wallet.models import Wallet
    redemption = OrderPointsRedemption.objects.select_related('payment').filter(order=order).first()
    if not redemption:
        raise SettlementError('积分退款的原付款凭证缺失')
    wallet = Wallet.objects.select_for_update().filter(pk=redemption.payment.wallet_id).first()
    if not wallet or not wallet.is_active or wallet.account_id != order.customer_account_id or wallet.user_id != order.customer_id:
        raise SettlementError('积分退款的老板钱包归属待核对')
    try:
        funding = first_refund_locked(order)
        plan = funding.plan
    except (PointsFundingPlanError, ValidationError) as exc:
        raise SettlementError('退款后的订单与补资凭证待核对') from exc
    if not funding.fully_funded:
        return []
    posting = PointsNegotiationPosting.objects.get(points_refund__redemption__order=order)
    addon, addon_parts = _addon_facts_from_history(order, funding.addon_history)
    from .points_service_participation import service_snapshots
    snapshots = service_snapshots(order)
    assignments = {row.provider_account_id: row for row in OrderProvider.objects.select_for_update().filter(
        order=order, pk__in=[item['assignment_id'] for item in posting.participants])}
    if len(snapshots) != len(posting.participants) or len(assignments) != len(snapshots):
        raise SettlementError('退款后的陪玩收益份额待核对')
    amounts = {row.segment_id: _person_amount(posting, row) for row in snapshots}
    if len(amounts) != len(snapshots) or sum(amounts.values()) != plan.provider_income_units - addon[5]:
        raise SettlementError('退款后的陪玩收益份额待核对')
    facts, uses = _facts(plan, addon), funding.uses
    settlement = OrderPointsRefundSettlement.objects.select_for_update().filter(posting=posting).first()
    if settlement:
        if not settlement.matches(facts, uses, plan.collected_units):
            from .models import OrderAddonFundingReleaseRun
            if (settlement.finalized_at or not OrderAddonFundingReleaseRun.objects.filter(
                    Q(refund__order=order) | Q(payment__intent__order=order),
                    refunded_main_snapshot__isnull=False).exists()):
                raise SettlementError('退款后的结算或补资快照待核对')
            by_segment = {row.segment_id: row for row in snapshots}
            existing = list(settlement.persons.select_for_update().select_related('report', 'income_transaction__wallet'))
            for person in existing:
                snap = by_segment.get(person.segment_id)
                assignment = assignments.get(snap.segment.provider_account_id) if snap else None
                if not snap or not assignment:
                    raise SettlementError('已结算陪玩的履约记录待核对')
                _check_person(order, posting, person, snap, assignment)
            if addon_parts:
                from .addon_settlement import verified_paid_addons
                verified_paid_addons(order, settlement, addon_parts, existing, incomplete='已结算陪玩的加购凭证待核对')
            reserve_refund_locked(posting, facts, uses, plan.collected_units, existing=settlement)
    else:
        if order.settled_at:
            raise SettlementError('退款后的结算凭证缺失')
        settlement = reserve_refund_locked(posting, facts, uses, plan.collected_units)
    if order.settled_at:
        _check_final(order, settlement, plan, snapshots, assignments, addon_parts)
        from engagement.models import RefundedPointsConsumptionEvidence
        benefit = RefundedPointsConsumptionEvidence.objects.filter(settlement=settlement).first()
        if confirmed and not benefit:
            raise SettlementError('退款后的会员实销凭证缺失')
        if benefit:
            from engagement.refunded_points_confirmation import verify_evidence_locked
            verify_evidence_locked(benefit)
        return []
    if settlement.finalized_at or settlement.inviter_transaction_id or settlement.store_transaction_id:
        raise SettlementError('退款后的未完成结算状态异常')
    persons = {row.segment_id: row for row in settlement.persons.select_for_update()
               .select_related('report', 'income_transaction__wallet')}
    prior = _prior_paid_person(order, posting, snapshots, assignments, addon_parts)
    if prior and prior.segment_id in persons:
        raise SettlementError('原已付人员被重复结算')
    if set(persons) - {row.segment_id for row in snapshots}:
        raise SettlementError('退款后的结算人员异常')
    if addon_parts:
        from .addon_settlement import verified_paid_addons
        verified_paid_addons(order, settlement, addon_parts, persons.values(), incomplete='退款后的已结算陪玩加购凭证不完整')
    reports = {row.provider_account_id: row for row in ProviderReport.objects.select_for_update().filter(order=order)}
    from .services import finish_provider_settlement
    from common.logging_utils import new_trace_id
    now, trace_id = timezone.now(), trace_id or new_trace_id()
    cases = list(order.aftersales.filter(status='OPEN'))
    eligible = []
    for snapshot in snapshots:
        assignment = assignments.get(snapshot.segment.provider_account_id)
        if (not assignment or not assignment.provider_id or not LegacyAccountMap.objects.filter(
                account_id=assignment.provider_account_id, legacy_user_id=assignment.provider_id).exists()):
            raise SettlementError('退款后的陪玩账号归属待核对')
        person, report = persons.get(snapshot.segment_id), reports.get(assignment.provider_account_id)
        if prior and prior.segment_id == snapshot.segment_id:
            continue
        if person:
            _check_person(order, posting, person, snapshot, assignment)
            continue
        if assignment.settled_at or order.transactions.filter(tx_type=Transaction.TxType.INCOME,
                status=Transaction.Status.SUCCESS, remark=f'订单收入：{order.order_no}',
                wallet__user_id=assignment.provider_id).exists():
            raise SettlementError('陪玩已有结算记录但缺少退款后凭证')
        if settlement_wait_reason(order, report, account_id=assignment.provider_account_id, open_cases=cases, now=now,
                deadline=_deadline(order, posting, assignment.provider_account_id)):
            continue
        amount = amounts[snapshot.segment_id]
        if (segment_report_error(order, report, assignment, snapshot, now)
                or report.payout_amount != _person_amount(posting, snapshot, report=report)):
            raise SettlementError('退款后的报单金额或凭证待核对')
        eligible.append((snapshot, assignment, report, amount))
    profiles = {row.user_id: row for row in EscortProfile.objects.select_for_update().filter(
        user_id__in=sorted(item[1].provider_id for item in eligible)).order_by('user_id')}
    settled = []
    for snapshot, assignment, report, amount in eligible:
        profile = profiles.get(assignment.provider_id)
        if not profile or profile.account_id != assignment.provider_account_id:
            raise SettlementError('退款后的陪玩档案待核对')
        check_refund_recovery(profile, '陪玩退款押金缺口或补差机会尚未接通')
        settle_refunded_person(order, settlement, addon_parts, snapshot=snapshot, assignment=assignment,
            report=report, profile=profile, amount=amount, now=now, event='order.points_refund_settle.provider', trace_id=trace_id)
        settled.append(assignment.provider_id)
    if settled:
        finish_provider_settlement(order, settled, [item[1].provider_account_id for item in eligible], points=True)
        from .notifier import notify_report_update
        for _, _, report, _ in eligible:
            transaction.on_commit(lambda report=report: notify_report_update(report))
    if not cases and settlement.persons.count() + (1 if prior else 0) == len(snapshots):
        close_refund_locked(order, settlement, now, trace_id, followup=False)
        _check_final(order, settlement, plan, snapshots, assignments, addon_parts)
        from .platform_service_fee_points import record_points_at_settlement
        record_points_at_settlement(order, posting.points_refund.redemption)
        if settlement.inviter_transaction_id:
            from .referral import verify_fee
            verify_fee(order, settlement.paid_units)
            from wallet.notifier import notify_wallet_update
            transaction.on_commit(lambda wallet=settlement.inviter_transaction.wallet: notify_wallet_update(wallet))
    if settled or settlement.finalized_at:
        from engagement.confirmation import notify_committed_order
        notify_committed_order(order.pk)
    return settled
