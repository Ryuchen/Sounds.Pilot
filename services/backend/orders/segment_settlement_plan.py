"""Reconcile transferred service shares for review; this module never posts funds.

The plan is deliberately rebuilt from tenant-local facts each time. Any caller
that subsequently posts money must hold the order lock and independently check
the plan again in the same transaction.
"""
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import asdict
from datetime import timedelta

from django.conf import settings
from django.db.models import Exists, F, OuterRef
from rest_framework.exceptions import ValidationError

from .models import (OrderOriginalAttribution, OrderOriginalShareTransfer,
                     OrderSegmentFinancialCoverage, OrderSegmentFinancialSnapshot,
                     OrderSegmentReportSubmission, OrderSegmentSubmissionImage, OrderSegmentTransferBasis)
from .points_funding_plan import PointsFundingPlanError
from .settlement import SettlementError, compute_provider_income
from .transfer_economics import allocate_same_rule_fixed_seat, allocate_transfer_basis

from rest_framework.response import Response
from rest_framework.views import APIView
from club_accounts.permissions import IsClubAccountAuthenticated
from console.permissions import get_account_permissions, is_console_account
from stores.db import transaction
from wallet.settlement_clocks import (ClockConflict, ClockUnavailable, clock_scope,
                                      require_clock, verify)
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from common.api_envelope import error_from_status


@dataclass(frozen=True)
class SegmentAmount:
    segment_id: int
    account_id: int
    basis: int
    fee: int
    income: int


@dataclass(frozen=True)
class PersonAmount:
    account_id: int
    segment_ids: tuple
    income: int
    freeze_until: object
    blockers: tuple


@dataclass(frozen=True)
class SegmentSettlementPlan:
    deal_amount: int
    segments: tuple
    persons: tuple
    inviter_income: int
    store_income: int
    fixed_fee_shortfall: int
    native_wallet_transfer: dict | None = None

    @property
    def coin_units_per_coin(self):
        return COIN_HUNDREDTHS if self.native_wallet_transfer else LEGACY_COIN_UNITS


@dataclass(frozen=True)
class SettlementEvents:
    """同一订单、同一计量单位。各来源只计扣除退款或释放后的净额。"""
    principal: int
    collected: int = 0
    recovered: int = 0
    allocated: int = 0

    def verify(self, plan, parts=(), *, error='逐段收益与资金来源不守恒'):
        income = sum(person.income for person in plan.persons) + sum(part['provider_income_units'] for part in parts)
        if self.principal + self.collected + self.recovered + self.allocated != income + plan.inviter_income + plan.store_income:
            raise SettlementError(error)


def _fail(message):
    raise SettlementError(message)


def paid_snapshot_plan(order, terms, paid_people):
    """按当时的清单复原已付席位，供退款复核，不能用来发放收益。"""
    from django.utils.dateparse import parse_datetime

    by_account = {row['account_id']: row for row in terms['people']}
    if len(by_account) != len(terms['people']):
        raise ValueError('duplicate people')
    people = []
    for paid in paid_people:
        person = by_account[paid['account_id']]
        times = [parse_datetime(item['submitted_at']) for item in paid['report_versions']]
        if (not times or any(value is None for value in times)
                or paid['amount'] != person['income'] or paid['segment_ids'] != person['segment_ids']):
            raise ValueError('paid share mismatch')
        people.append(PersonAmount(paid['account_id'], tuple(paid['segment_ids']), paid['amount'],
                                   max(times) + timedelta(hours=order.service_freeze_hours), ()))
    if len({person.account_id for person in people}) != len(people):
        raise ValueError('duplicate paid people')
    native = terms.get('native_wallet_transfer')
    if 'native_wallet_transfer' in terms and (not isinstance(native, dict)
            or not isinstance(native.get('transfer'), dict)):
        raise ValueError('invalid native wallet transfer')
    return SegmentSettlementPlan(
        terms['deal_amount'], tuple(SegmentAmount(**item) for item in terms['segments']), tuple(people),
        terms['inviter_income'], terms['store_income'], terms['fixed_fee_shortfall'], native)


def approved_report_submissions(segment_ids, *, evidence=False):
    """只认最新提交，不能在新版待审或缺图时回退到旧版。"""
    newer = OrderSegmentReportSubmission.objects.filter(report_id=OuterRef('report_id'), version__gt=OuterRef('version'))
    images = OrderSegmentSubmissionImage.objects.filter(submission_id=OuterRef('pk'))
    rows = OrderSegmentReportSubmission.objects.filter(
        ~Exists(newer), Exists(images), report__segment_id__in=segment_ids,
        version=F('report__version'),
    ).select_related('report__segment')
    if evidence:
        rows = rows.select_related('report__segment__attribution').prefetch_related('result_images')
    # 门店库的字符串比较可能忽略大小写或尾空格。
    return {row.report.segment_id: row for row in rows
            if row.status == 'APPROVED' and row.report.status == 'APPROVED'}


def report_freeze_until(order, ids, submissions, now, blockers, *, clock=None, segments=None):
    """逐人核验履约证据，按本人最后一次提交计算冻结期。"""
    times = []
    for pk in ids:
        submission = submissions.get(pk)
        if submission:
            segment = segments[pk] if segments is not None else submission.report.segment
        if (not submission or not submission.submitted_at or not submission.reviewed_at
                or not submission.submitted_at <= submission.reviewed_at <= now or not submission.reviewer_id
                or not submission.entry_image or not submission.completion_image
                or submission.entry_image.name != segment.entry_image.name
                or submission.completion_image.name != segment.completion_image.name):
            blockers.append('本人履约报单未全部通过审核')
            return None
        if clock is not None:
            try:
                verify(order, 'SUBMISSION', submission.pk, 'SUBMIT', submission.submitted_at, clock)
                verify(order, 'SUBMISSION', submission.pk, 'REVIEW', submission.reviewed_at, clock)
            except ClockConflict:
                blockers.append('本人履约报单时钟证据待核对')
                return None
        times.append(submission.submitted_at)
    freeze = max(times) + timedelta(hours=order.service_freeze_hours)
    if now < freeze:
        blockers.append('本人报单冻结期尚未结束')
    return freeze


def refunded_people_locked(order, incomes, addon_parts, ended_at, *, now, error):
    """保留已开工且仍有主单或加购份额的段，按本人最后一段和报单时间判断能否结算。"""
    addon_segments = {part['segment_id'] for part in addon_parts}
    grouped = defaultdict(list)
    for segment in order.original_attribution.segments.select_for_update().order_by('pk'):
        if segment.started_at and (not segment.released_at or segment.original_share or segment.pk in addon_segments):
            grouped[segment.provider_account_id].append(segment.pk)
    return people_from_shares(order, grouped, incomes, ended_at, now=now, error=error)


def people_from_shares(order, grouped, incomes, ended_at, *, now, error):
    from django.utils import timezone
    from .aftersale_scope import applies_to

    submissions = approved_report_submissions([pk for ids in grouped.values() for pk in ids])
    cases, now, people = list(order.aftersales.filter(status='OPEN')), now or timezone.now(), []
    for account, ids in sorted(grouped.items()):
        ends = [ended_at.get(pk, order.completed_at) for pk in ids]
        blockers = []
        if not all(ends) or now < max(ends) + timedelta(hours=order.service_aftersale_hours):
            blockers.append('售后等待期尚未结束')
        if any(applies_to(case, account) for case in cases):
            blockers.append('本人相关售后尚未结束')
        freeze = report_freeze_until(order, ids, submissions, now, blockers)
        try:
            income = incomes[account]
        except KeyError as exc:
            raise SettlementError(error) from exc
        if income < 0:
            raise SettlementError(error)
        people.append(PersonAmount(account, tuple(ids), income, freeze, tuple(blockers)))
    return tuple(people)


def build_segment_settlement_plan(order, *, now=None, allow_recorded=False, _allow_points=False,
                                  _preview_unstarted=False, _allow_subsidy=False, _allow_recorded_refunds=False,
                                  _sa08_gross_refund=None):
    """Calculate non-refunded wallet-funded transfer shares, without mutation.

    Includes per-person readiness, but readiness is not permission to pay:
    reconciliation, wallet funding, existing ledgers and locking must all be
    revalidated by the future settlement transaction.
    """
    from .segment_financial_capture import TRANSFER_RATE_REVIEW
    from .aftersale_scope import applies_to
    from engagement.confirmation import aftersale_deadline
    from .models import OrderPlatformSubsidy
    from .direct_payment_models import DirectPaymentIntent
    from wallet.models import Transaction
    from .dual_hourly_transfer_refund import is_transferred_refund

    sa08_gross = _sa08_gross_refund is not None
    if sa08_gross and (not allow_recorded or not is_transferred_refund(_sa08_gross_refund)
                       or _sa08_gross_refund.order_id != order.pk
                       or order.payment_status != order.PaymentStatus.PARTIALLY_REFUNDED):
        _fail('原同席退款凭证待核对')

    from .negotiation_zero import marked_execution_id
    if marked_execution_id(order) and not _allow_recorded_refunds:
        # A zero agreement can close one participant even though it creates
        # no refund row. Never treat that segment as a free, unworked seat.
        if OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists():
            _fail('零退款后转单须先核对原协商和逐段结算')

    if _allow_recorded_refunds:
        from stores.db import transaction
        from .models import OrderTransferNegotiationEvidence, OrdinaryPostRefundTransferRevision
        if not transaction.get_connection().in_atomic_block or not allow_recorded:
            _fail('退款后的履约段核算须先锁定并核验原协商')
        has_agreement = OrderTransferNegotiationEvidence.objects.filter(order=order).exists()
        if not has_agreement and marked_execution_id(order):
            revision = OrdinaryPostRefundTransferRevision.objects.filter(order=order).order_by('-pk').first()
            has_agreement = bool(revision and isinstance(revision.snapshot, dict)
                                 and revision.snapshot.get('zero_pretransfer_execution_id') == marked_execution_id(order))
            if has_agreement:
                from .ordinary_post_refund_transfer import verify_locked
                from django.core.exceptions import ValidationError as DjangoValidationError
                from rest_framework.exceptions import ValidationError as RestValidationError
                try:
                    verify_locked(revision)
                except (DjangoValidationError, RestValidationError, ValueError):
                    _fail('零退款及转单资金版本待核对')
        if not has_agreement:
            transfer = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).order_by('created_at', 'pk').first()
            if transfer and order.refund_records.exists():
                from .ordinary_positive_pretransfer import verify as verify_positive_pretransfer
                from django.core.exceptions import ValidationError as DjangoValidationError
                try:
                    has_agreement = verify_positive_pretransfer(order, before=transfer.created_at)[0] is not None
                except DjangoValidationError:
                    _fail('转单前退款原协商待核对')
        if not has_agreement:
            _fail('退款后的履约段核算须先锁定并核验原协商')

    clock = require_clock(now)
    now = clock.at
    attribution = OrderOriginalAttribution.objects.filter(order=order, status='ACTIVE').first()
    coverage = OrderSegmentFinancialCoverage.objects.filter(attribution=attribution).first() if attribution else None
    from .points_service_payment import uses_native_payment
    native_points = bool(coverage and coverage.source == 'WALLET_POINTS' and uses_native_payment(order))
    from .points_native_transfer_refund import recorded, verify_closed
    native_refund = recorded(order) if native_points else None
    points_internal = native_points
    subsidy_internal = False
    if _allow_points and coverage and coverage.source == 'WALLET_POINTS':
        from .points_transfer_capture import enabled as points_enabled
        points_internal = points_enabled()
    if _allow_subsidy and coverage and coverage.source == 'PLATFORM_SUBSIDY':
        from .subsidy_segment_capture import transfer_testing_enabled
        subsidy_internal = transfer_testing_enabled()
    if _preview_unstarted:
        from django.conf import settings
        from .points_transfer_refund_access import permits
        if not _allow_recorded_refunds and not subsidy_internal and (not points_internal or not (getattr(settings, 'SERVICE_POINTS_TRANSFER_FUNDING_REVISION_TESTING', False)
                or getattr(settings, 'SERVICE_POINTS_TRANSFER_SETTLEMENT_TESTING', False)
                or any(permits(order, phase=phase) for phase in ('transfer', 'report', 'refund')))):
            _fail('未开始履约的资金测算尚未开放')
    if (not coverage or coverage.status != 'REVIEW' or coverage.review_reason != TRANSFER_RATE_REVIEW
            or (not points_internal and not subsidy_internal and (coverage.source != 'WALLET_NO_POINTS' or coverage.deal_amount != order.amount))
            or (_allow_points and not points_internal)
            or (_allow_subsidy and not subsidy_internal)
            or (not order.amount and not subsidy_internal)
            or (order.payment_status != order.PaymentStatus.PAID and not sa08_gross and not native_refund and not (_allow_recorded_refunds
                and order.payment_status in (order.PaymentStatus.PARTIALLY_REFUNDED, order.PaymentStatus.REFUNDED)))
            or (order.refund_records.exists() and not (_allow_recorded_refunds or native_refund or sa08_gross)) or order.is_gift_snapshot
            or (not subsidy_internal and OrderPlatformSubsidy.objects.filter(order=order).exists())
            or DirectPaymentIntent.objects.filter(order=order).exists()):
        _fail('订单成交、退款或资金来源待核对，不能生成逐段收益')
    if subsidy_internal:
        from .subsidy_agreement import verify_coupon
        from rest_framework.exceptions import ValidationError
        subsidy = OrderPlatformSubsidy.objects.filter(order=order).first()
        payments = list(Transaction.objects.filter(order=order, tx_type='PAY', status='SUCCESS').select_related('wallet'))
        try:
            verify_coupon(order)
        except ValidationError as exc:
            raise SettlementError('安全箱券凭证待核对') from exc
        if (not subsidy or subsidy.basis != coverage.deal_amount or order.amount != 0
                or order.provider_income or order.shop_income or order.inviter_commission
                or len(payments) != 1 or payments[0].amount != 0
                or payments[0].wallet.account_id != order.customer_account_id
                or payments[0].wallet.user_id != order.customer_id
                or payments[0].balance_after != payments[0].balance_before
                or payments[0].reversal_of_id or payments[0].reversals.exists()):
            _fail('安全箱补贴及付款凭证待核对')
    if not allow_recorded and (order.settled_at or order.providers.filter(settled_at__isnull=False).exists()
            or order.transactions.filter(tx_type=Transaction.TxType.INCOME,
                status=Transaction.Status.SUCCESS, reversal_of__isnull=True).exists()):
        _fail('订单已有收益入账或结算记录，须先核对历史流水')
    if order.service_clock_version is None or order.service_freeze_hours is None or order.service_aftersale_hours is None:
        _fail('订单等待时限快照待核对')
    segments = list(attribution.segments.order_by('pk'))
    snapshots = {s.segment_id: s for s in OrderSegmentFinancialSnapshot.objects.filter(segment__attribution=attribution)}
    events = list(OrderOriginalShareTransfer.objects.filter(previous_segment__attribution=attribution)
                  .select_related('previous_segment', 'next_segment').order_by('pk'))
    allocations = {a.transfer_id: a for a in OrderSegmentTransferBasis.objects.filter(transfer__in=events)}
    if not segments or not events or len(snapshots) != len(segments) or len(allocations) != len(events):
        _fail('履约段、转单或抽成快照缺失')
    from .segment_native_wallet import verify as verify_native
    native = verify_native(order, events, refund=native_refund)
    refund_segment, pending_deduction = None, 0
    recovered = 0
    if native_refund:
        posting = verify_closed(order, native_refund)
        share = posting.shares.get()
        refund_segment = posting.proposal.affected_segment_ids[0]
        pending_deduction = share.pending_deduction
        native = {**native, 'refund': {'posting_id': posting.pk, 'refund_id': native_refund.pk,
            'segment_id': refund_segment, 'credit_id': native_refund.customer_transaction_id,
            'pending_deduction': pending_deduction}}
        if native_refund.amount == 0:
            native['refund']['points_ledger_id'] = posting.points_refund.points_ledger_id
        recovered = share.wallet_deduction + share.deposit_deduction
        if recovered:
            native['refund']['recovery'] = {
                'account_id': share.account_id, 'wallet_debit_id': share.wallet_transaction_id,
                'deficit_id': share.deposit_deficit_id,
                'deposit_debit_id': share.deposit_deficit.source_store_transaction_id if share.deposit_deficit_id else None,
            }
    units = COIN_HUNDREDTHS if native else LEGACY_COIN_UNITS
    from .referral import provider_basis
    denominator = provider_basis(order, coverage.deal_amount)
    by_id = {s.pk: s for s in segments}
    outgoing = {e.previous_segment_id: e for e in events}
    incoming = {e.next_segment_id: e for e in events}
    if len(outgoing) != len(events) or len(incoming) != len(events):
        _fail('转单关联重复')
    shortfall = 0
    for event in events:
        before, after = by_id.get(event.previous_segment_id), by_id.get(event.next_segment_id)
        allocation = allocations[event.pk]
        if (not before or not after or before.slot != after.slot or not before.released_at
                or before.released_at != after.accepted_at or event.created_at != before.released_at
                or before.original_share != event.retained_share
                or event.original_share_before != event.retained_share + event.transferred_share):
            _fail('转单人员、时点或原价份额不一致')
        old, new = snapshots[before.pk], snapshots[after.pk]
        next_transfer = outgoing.get(after.pk)
        if ((next_transfer.original_share_before if next_transfer else after.original_share)
                != event.transferred_share):
            _fail('接替履约段原价份额与转单记录不一致')
        try:
            split = allocate_transfer_basis(old.incoming_basis, event.original_share_before,
                                            event.retained_share, event.transferred_share)
        except ValueError as exc:
            raise SettlementError(str(exc)) from exc
        if ((allocation.basis_before, allocation.retained_basis, allocation.transferred_basis, allocation.remainder_numerator)
                != (split.total, split.retained, split.transferred, split.remainder_numerator)
                or old.retained_basis != split.retained or new.incoming_basis != split.transferred):
            _fail('转单成交基数或尾差不一致')
        same_fixed_rule = (native['transfer'].get('fixed_commission', {}).get('same_rule', False) if native
                           else old.fixed_rule_total == new.fixed_rule_total)
        if old.commission_type == 'FIXED' and new.commission_type == 'FIXED' and same_fixed_rule:
            try:
                _, expected_fee, expected_shortfall = allocate_same_rule_fixed_seat(
                    denominator, old.fixed_rule_total, old.commission_fixed, split.retained, split.transferred)
            except (TypeError, ValueError) as exc:
                raise SettlementError('固定抽成席位待核对') from exc
            if new.commission_fixed != expected_fee or allocation.fixed_fee_store_shortfall != expected_shortfall:
                _fail('固定抽成席位或门店差额不一致')
            shortfall += expected_shortfall
        elif allocation.fixed_fee_store_shortfall is not None:
            _fail('固定抽成门店差额来源不一致')
        elif new.commission_type == 'FIXED':
            fixed = new.fixed_rule_total
            if fixed is None or new.commission_fixed != (fixed * split.transferred + denominator - 1) // denominator:
                _fail('接替固定抽成快照不一致')
    lines = []
    required = defaultdict(list)
    for segment in segments:
        snap = snapshots[segment.pk]
        if (snap.commission_type not in ('FIXED', 'PERCENT') or not 0 <= snap.commission_rate <= 100
                or snap.income_at_entry != compute_provider_income(snap.incoming_basis, snap.commission_type,
                                                                   snap.commission_rate, snap.commission_fixed)):
            _fail('履约段接入抽成快照不一致')
        if snap.commission_type == 'PERCENT' and (snap.commission_fixed or snap.fixed_rule_total is not None):
            _fail('百分比抽成快照不一致')
        event = outgoing.get(segment.pk)
        if event:
            basis = snap.retained_basis
        elif segment.released_at:
            negotiated_end = False
            if _allow_recorded_refunds and segment.started_at is not None:
                from .models import NegotiationExecution
                from django.db.models import Q
                negotiated_end = NegotiationExecution.objects.filter(
                    Q(refund__order=order) | Q(zero_order=order), shares__account_id=segment.provider_account_id,
                    accepted_at=segment.released_at, termination_processed_at__isnull=False).exists()
            # Pre-service reassignment has no service-transfer event and retains
            # no earnings. Do not infer historical started segments this way.
            if negotiated_end and snap.retained_basis is None:
                basis = snap.incoming_basis
            elif segment.started_at is not None or snap.retained_basis != 0:
                _fail('已转出履约段缺少转单记录')
            else:
                basis = 0
        else:
            if snap.retained_basis is not None:
                _fail('进行中履约段成交基数状态不一致')
            basis = snap.incoming_basis
        if basis is None or basis < 0 or basis > snap.incoming_basis:
            _fail('履约段成交基数无效')
        if snap.commission_type == 'FIXED':
            if snap.fixed_rule_total is None:
                _fail('固定抽成规则快照缺失')
            fee = (snap.fixed_rule_total * basis // denominator if event else
                   0 if segment.released_at and not (_allow_recorded_refunds and basis) else snap.commission_fixed)
            if fee > basis:
                _fail('履约段固定抽成超过成交基数')
            fee = convert_coin_units(fee, LEGACY_COIN_UNITS, units)
        else:
            fee = convert_coin_units(basis, LEGACY_COIN_UNITS, units) * snap.commission_rate // 100
        if basis and not segment.started_at:
            if not _preview_unstarted or segment.released_at or order.status != order.Status.IN_SERVICE:
                _fail('有收益份额缺少本人实际履约记录')
        basis_amount = convert_coin_units(basis, LEGACY_COIN_UNITS, units)
        income = basis_amount - fee
        if segment.pk == refund_segment:
            if pending_deduction > income:
                _fail('原生积分转单的退款承担超过原段收益')
            income -= pending_deduction
        lines.append(SegmentAmount(segment.pk, segment.provider_account_id, basis_amount, fee, income))
        if segment.started_at and (not segment.released_at or segment.original_share > 0):
            required[segment.provider_account_id].append(segment.pk)
    if points_internal and not order.refund_records.exists():
        from .models import OrderAddonHandover
        from .addon_handover import verify_handover
        from rest_framework.exceptions import ValidationError
        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.db.models import OuterRef, Subquery
        latest = OrderAddonHandover.objects.filter(payment_id=OuterRef('payment_id'), status='ACCEPTED').order_by('-version')
        handovers = OrderAddonHandover.objects.filter(payment__intent__order=order,
            pk=Subquery(latest.values('pk')[:1])).select_related('payment__intent')
        for handover in handovers:
            if not handover.accepted_at:
                _fail('加购接替缺少实际确认时间')
            try:
                refunds = list(handover.payment.refund_records.order_by('created_at', 'pk'))
                from .models import OrderAddonFundingReleaseRun
                team_run = OrderAddonFundingReleaseRun.objects.filter(handover=handover,
                    points_handover_snapshot__kind='SAME_TEAM_V1').first()
                if refunds:
                    from .points_addon_handover_refund_facts import settlement_parts
                    settlement_parts(refunds[0])
                if team_run:
                    from .addon_funding_release import verify_run
                    from .points_team_addon_handover_facts import verify_locked
                    verify_run(team_run)
                    verify_locked(order, handover.payment, handover,
                                  before=refunds[0].created_at if refunds else None)
                    shares = list(handover.shares.select_related('segment').order_by('position'))
                else:
                    from .models import OrderPointsFundingAllocation
                    witness = OrderPointsFundingAllocation.objects.filter(
                        redemption__order=order).order_by('pk').first()
                    # Earlier refunds reduce the source shares inside verify_handover.
                    # Only a later refund can be the upper bound for this handover.
                    boundary = next((row.created_at for row in refunds if row.created_at > handover.accepted_at), None)
                    shares = verify_handover(handover.payment, handover,
                        as_of=boundary, receipt_id=witness.receipt_id if witness else None)
            except (ValidationError, DjangoValidationError) as exc:
                raise SettlementError('加购接替凭证待核对') from exc
            for share in shares:
                segment = by_id.get(share.segment_id)
                if not segment or (share.basis and not segment.started_at):
                    _fail('加购收益对应的履约段待核对')
                if share.basis and segment.pk not in required[segment.provider_account_id]:
                    required[segment.provider_account_id].append(segment.pk)
    deal_amount = convert_coin_units(coverage.deal_amount, LEGACY_COIN_UNITS, units)
    if sum(line.basis for line in lines) != convert_coin_units(denominator, LEGACY_COIN_UNITS, units):
        _fail('各履约段成交基数合计与订单不符')
    if any(line.basis and line.account_id not in required
           and not (_preview_unstarted and not by_id[line.segment_id].started_at) for line in lines):
        _fail('有收益份额缺少本人履约报单范围')
    submissions = approved_report_submissions([pk for ids in required.values() for pk in ids])
    cases = list(order.aftersales.filter(status='OPEN'))
    native_first_case_pending = native_points and not native_refund and bool(cases)
    deadline = aftersale_deadline(order)
    people = []
    for account_id, ids in sorted(required.items()):
        blockers = []
        if order.status != order.Status.COMPLETED:
            blockers.append('整单尚未完成')
        if not deadline or now < deadline:
            blockers.append('售后等待期尚未结束')
        if any(applies_to(case, account_id) for case in cases):
            blockers.append('本人相关售后尚未结束')
        elif native_first_case_pending:
            blockers.append('同一席位的首笔积分售后尚未结束')
        freeze_until = report_freeze_until(order, ids, submissions, now, blockers, clock=clock, segments=by_id)
        people.append(PersonAmount(account_id, tuple(ids), sum(x.income for x in lines if x.account_id == account_id),
                                   freeze_until, tuple(blockers)))
    rate = order.inviter_commission_rate_snapshot
    if not 0 <= rate <= 100:
        _fail('推荐佣金比例快照无效')
    from .referral import original
    inviter = original(order, income=sum(line.income for line in lines))
    paid_amount = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
    if native_refund:
        paid_amount -= convert_coin_units(native_refund.amount, LEGACY_COIN_UNITS, units) - recovered
    if native_points and (not native or sum(line.income for line in lines) + native['transfer']['remaining_principal'] != paid_amount):
        _fail('百分位积分转单的原本金与逐段收益不守恒')
    return SegmentSettlementPlan(deal_amount, tuple(lines), tuple(people), inviter,
                                 max(paid_amount - sum(line.income for line in lines) - inviter, 0),
                                 convert_coin_units(shortfall, LEGACY_COIN_UNITS, units), native)


class SegmentSettlementPlanView(APIView):
    permission_classes = [IsClubAccountAuthenticated]

    def get(self, request, order_id):
        from .segment_reports import enabled, supports
        from .models import Order
        from .points_service_payment import needs_integrated_processing
        if not enabled():
            return error_from_status(404, '当前不支持逐段收益核对')
        if not is_console_account(request.account) or not {'order:view', 'report:view'}.issubset(get_account_permissions(request.account)):
            return error_from_status(403, '查看收益核对需要订单及报单查看权限')
        with transaction.atomic():
            order = Order.objects.select_for_update().filter(pk=order_id).first()
            if not order:
                return error_from_status(404, '订单当前不支持逐段收益核对')
            try:
                with clock_scope(require_clock()):
                    from .dual_hourly_transfer_refund import transferred_refund, verify_transferred_refund, waits_for_refund
                    from .ordinary_transfer_end_scope import has_transfer_refund
                    if (getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True
                            and order.status in (Order.Status.IN_SERVICE, Order.Status.COMPLETED)
                            and needs_integrated_processing(order)
                            and OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
                        from .addon_settlement import has_paid_addons
                        from .points_transfer_funding import plan_points_transfer
                        from .points_transfer_refund_access import after_transfer
                        from .points_service_payment import uses_native_payment
                        refunds = order.refund_records.count()
                        if (refunds > 1 or has_paid_addons(order)
                                or (not refunds and order.payment_status != Order.PaymentStatus.PAID)):
                            raise SettlementError('积分转单的付款、退款或加购须先核对，不能生成逐段收益')
                        with after_transfer(order.pk, phase='report', read_only=True) as locked:
                            if refunds:
                                from .points_transfer_refunded_plan import preview_first_main_refund
                                plan = preview_first_main_refund(locked)
                            elif uses_native_payment(locked):
                                plan = build_segment_settlement_plan(locked, allow_recorded=True)
                            else:
                                plan = plan_points_transfer(order.pk, read_only=True).segments
                    elif not supports(order):
                        return error_from_status(404, '订单当前不支持逐段收益核对')
                    elif refund := transferred_refund(order):
                        plan = verify_transferred_refund(order, refund).settlement
                    elif waits_for_refund(order):
                        raise SettlementError('同席提前完成待核对原返款')
                    elif has_transfer_refund(order):
                        from .negotiation_transfer_settlement import build_locked
                        plan, _ = build_locked(order)
                    else:
                        plan = build_segment_settlement_plan(order)
            except ValidationError as exc:
                detail = exc.detail
                message = str(detail[0]) if isinstance(detail, list) and len(detail) == 1 else '积分转单凭证待核对'
                return error_from_status(409, message)
            except ClockUnavailable as exc:
                return error_from_status(503, str(exc))
            except (SettlementError, PointsFundingPlanError) as exc:
                return error_from_status(409, str(exc))
            data = asdict(plan)
            data.pop('native_wallet_transfer')
            if plan.native_wallet_transfer:
                data['coin_units_per_coin'] = plan.coin_units_per_coin
            return Response({'code':0, 'data':data})
