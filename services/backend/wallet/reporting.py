"""Read the same commission snapshots used when approving a provider report."""
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING

from stores.db import transaction
from users.models import EscortProfile
from django.conf import settings

from .models import ProviderReport, get_commission_rate
from .settlement_clocks import SettlementClockError, require_clock

if TYPE_CHECKING:
    from orders.models import OrderSegmentFinancialSnapshot


@dataclass(frozen=True)
class FormalPointsReportFields:
    snapshot: 'OrderSegmentFinancialSnapshot | None'
    funding_insufficient: bool | None = None
    approval_block_reason: str = ''


def formal_points_report_fields(report, *, check_approval=False):
    """Verify report fields under the tenant order lock, when formally supported."""
    from orders.points_business_access import formal_service_read_candidate, formal_service_read_scope_locked
    from orders.points_checkout import report_enabled
    if (not report.order_id or report_enabled()
            or not formal_service_read_candidate(report.order, phase='report')):
        return None

    from django.db import DatabaseError
    from rest_framework.exceptions import ValidationError
    from orders.models import Order
    from orders.points_funding_evidence import verify_order_funding
    from orders.points_funding_plan import PointsFundingPlanError
    from orders.services import report_approval_evidence_error
    from orders.settlement import SettlementError
    review = FormalPointsReportFields(None, approval_block_reason='积分订单报单或收益快照待核对')
    try:
        with transaction.atomic():
            order = Order.objects.select_for_update().get(pk=report.order_id)
            with formal_service_read_scope_locked(order, phase='report') as active:
                if not active:
                    return None
                locked = ProviderReport.objects.select_for_update().get(
                    pk=report.pk, order=order, provider_id=report.provider_id,
                    provider_account_id=report.provider_account_id, status=report.status,
                    amount=report.amount, commission_rate=report.commission_rate, payout_amount=report.payout_amount)
                locked.order = order
                pending_approval = check_approval and locked.status == ProviderReport.Status.PENDING
                snapshot = points_report_snapshot(locked, allow_finalized=not pending_approval)
                if not snapshot:
                    return review
                if locked.status != ProviderReport.Status.APPROVED:
                    reason = ''
                    if pending_approval:
                        reason = ('订单未完成，不能通过报单' if order.status != Order.Status.COMPLETED
                                  else report_approval_evidence_error(order, locked))
                    return FormalPointsReportFields(snapshot, False, reason)
                if order.status != Order.Status.COMPLETED:
                    return review
                try:
                    funding = verify_order_funding(order.pk, allow_finalized=True)
                except (PointsFundingPlanError, SettlementError, ValidationError):
                    return FormalPointsReportFields(snapshot)
                return FormalPointsReportFields(snapshot, not funding.fully_funded)
    except (PointsFundingPlanError, SettlementError, ValidationError, DatabaseError,
            Order.DoesNotExist, ProviderReport.DoesNotExist):
        return review


def points_report_snapshot(report, *, allow_finalized=True):
    return _points_report_fields(report, allow_finalized=allow_finalized)[0]


def _points_report_fields(report, *, allow_finalized=True):
    """Return the report share proven by the current capability."""
    if not report.order_id:
        return None, None
    from orders.points_checkout import report_enabled
    if not report_enabled():
        return None, None
    from orders.settlement import SettlementError
    from orders.points_report import verified_report_terms
    negotiated_income = None
    with transaction.atomic():
        try:
            terms = verified_report_terms(report.order, report, allow_finalized=allow_finalized)
            snapshot = terms.snapshot
        except SettlementError:
            return None, None
        expected_payout = snapshot.income_at_entry
        from orders.points_main_order_waiver import maturing_waiver_candidates
        if (report.status == ProviderReport.Status.APPROVED and report.order.refund_records.exists()
                and not maturing_waiver_candidates(report.order).exists()):
            from rest_framework.exceptions import ValidationError
            from orders.models import PointsNegotiationPosting
            from orders.negotiation_settlement import _report_income
            negotiated_income = _report_income(report, display_only=True, terms=terms)
            negotiated, expected_payout = negotiated_income
            if not negotiated or expected_payout is None:
                return None, None
            if report.order.refund_records.count() == 2:
                posting = PointsNegotiationPosting.objects.filter(points_refund__redemption__order=report.order,
                    proposal__points_terms__prior_refund__isnull=False).first()
                share = posting.shares.filter(account_id=report.provider_account_id).first() if posting else None
                if share:
                    from orders.points_followup_settlement import expected_report_payout
                    try:
                        expected_payout = expected_report_payout(report, posting, share)
                    except ValidationError:
                        return None, None
        if report.status == ProviderReport.Status.APPROVED and report.payout_amount != expected_payout:
            return None, None
        return snapshot, negotiated_income


def subsidy_agreement_evidence_valid(order):
    """Do not display adjusted subsidy as fact if its agreement is damaged."""
    from orders.models import OrderSegmentSettlementManifest
    if OrderSegmentSettlementManifest.objects.filter(order=order, order__platform_subsidy__isnull=False).exists():
        from django.core.exceptions import ObjectDoesNotExist
        from django.db import DatabaseError
        from orders.models import Order
        from orders.settlement import SettlementError
        from orders.subsidy_segment_settlement import verify_locked
        try:
            with transaction.atomic():
                locked = Order.objects.select_for_update().get(pk=order.pk)
                manifest = OrderSegmentSettlementManifest.objects.select_for_update().get(order=locked)
                verify_locked(locked, manifest, finalized=bool(locked.settled_at))
        except (SettlementError, ObjectDoesNotExist, DatabaseError, TypeError, ValueError, KeyError, AttributeError):
            return False
    from orders.subsidy_execution import table_available, verify_execution
    if not table_available():
        return not getattr(settings, 'VIP_SAFE_BOX_NEGOTIATION_ENABLED', False)
    from orders.models import SubsidyAgreementExecution
    execution = SubsidyAgreementExecution.objects.filter(order=order).select_related('order', 'proposal__case').first()
    if not execution:
        return True
    from django.core.exceptions import ObjectDoesNotExist
    from django.db import DatabaseError
    from rest_framework.exceptions import ValidationError
    from orders.models import Order
    try:
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order.pk)
            from orders.financial_lock import lock_order_money
            lock_order_money()
            execution = SubsidyAgreementExecution.objects.select_for_update().select_related(
                'order', 'proposal__case').get(pk=execution.pk, order=locked)
            verify_execution(execution)
        return True
    except (ValidationError, ObjectDoesNotExist, DatabaseError, TypeError, ValueError):
        return False


def _assignment_subsidy(share, *, order=None):
    if not share:
        return False, None
    if getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False):
        from orders.models import OrderPlatformSubsidyShare
        cached = getattr(order or share.order, '_display_subsidies', None)
        funded = cached.get(share.pk) if cached is not None else OrderPlatformSubsidyShare.objects.filter(assignment=share).first()
        if funded:
            from orders.subsidy_wallet import verified_subsidy_wallet_pair
            if funded.paid_at and funded.amount and not verified_subsidy_wallet_pair(funded, order=order):
                return True, None
            return True, funded.amount if subsidy_agreement_evidence_valid(order or share.order) else None
    return False, None


def assignment_platform_subsidy(share, *, order=None):
    return _assignment_subsidy(share, order=order)[1]


def report_subsidy_snapshot(report):
    """Return (exists, approved amount, paid time), or an unverified amount."""
    if not getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False) or not report.order_id:
        return False, None, None
    share = report_order_share(report)
    if not share:
        return False, None, None
    from orders.models import OrderPlatformSubsidyShare
    cached = getattr(report.order, '_display_subsidies', None)
    funded = cached.get(share.pk) if cached is not None else OrderPlatformSubsidyShare.objects.filter(
        assignment=share).select_related('subsidy').first()
    if not funded:
        return False, None, None
    if not subsidy_agreement_evidence_valid(report.order):
        return True, None, None
    if funded.subsidy.order_id != report.order_id or share.provider_income:
        return True, None, None
    income, expense = funded.income_transaction, funded.expense_transaction
    if not funded.paid_at:
        return (True, funded.amount, None) if not income and not expense and not share.settled_at else (True, None, None)
    if not share.settled_at:
        return True, None, None
    if not funded.amount:
        return (True, 0, funded.paid_at) if not income and not expense else (True, None, None)
    from orders.subsidy_wallet import verified_subsidy_wallet_pair
    if ((share.provider_id, share.provider_account_id) != (report.provider_id, report.provider_account_id)
            or not verified_subsidy_wallet_pair(funded, order=report.order)):
        return True, None, None
    return True, funded.amount, funded.paid_at


def assignment_expected_income(share, *, order=None):
    if not share:
        return 0
    present, subsidy = _assignment_subsidy(share, order=order)
    return None if present and subsidy is None else share.provider_income + (subsidy or 0)


def report_platform_funding_insufficient(report, context):
    """Identify a ready subsidy report waiting specifically for platform funds."""
    if report.order_id:
        from orders.points_service_payment import display_has_points
        from orders.points_checkout import ordinary_settlement_order
        from orders.precise_discount_funding import recorded
        from orders.staff_grab_funding import needs_shortfall_evidence
        precise_funded = recorded(report.order) or needs_shortfall_evidence(report.order)
        if display_has_points(report.order) or ordinary_settlement_order(report.order) or precise_funded:
            from orders.points_checkout import ordinary_settlement_enabled, settlement_enabled
            if not (settlement_enabled() or ((ordinary_settlement_order(report.order) or precise_funded)
                                              and ordinary_settlement_enabled())):
                return None
            if report.status != ProviderReport.Status.APPROVED:
                return False
            from django.db import DatabaseError
            from rest_framework.exceptions import ValidationError
            from orders.points_funding_evidence import verify_order_funding
            from orders.points_funding_plan import PointsFundingPlanError
            from orders.settlement import SettlementError
            try:
                from orders.negotiation_followup_accounting import marked_followup_id
                from orders.models import NegotiationFollowupLink
                from orders.ordinary_addon_followup_settlement import is_followup
                followup_id = marked_followup_id(report.order)
                link = NegotiationFollowupLink.objects.filter(pk=followup_id, order_id=report.order_id).first() if followup_id else None
                if link and is_followup(link):
                    if not getattr(settings, 'ORDINARY_ADDON_FOLLOWUP_SETTLEMENT_INTERNAL_TESTING', False):
                        return None
                    from orders.models import Order
                    from orders.ordinary_addon_followup_settlement import funding_status_locked
                    with transaction.atomic():
                        order = Order.objects.select_for_update().get(pk=report.order_id)
                        _, funding = funding_status_locked(order, link)
                    return not funding.fully_funded
                if not precise_funded and report.order.refund_records.count() == 2:
                    from orders.points_followup_settlement import enabled as followup_enabled
                    from orders.points_followup_funding import verify_followup_funding
                    if followup_enabled():
                        return not verify_followup_funding(report.order_id).fully_funded
                return not verify_order_funding(report.order_id, allow_finalized=True).fully_funded
            except (PointsFundingPlanError, SettlementError, DatabaseError, ValidationError):
                return None
    if not getattr(settings, 'VIP_SAFE_BOX_SUBSIDY_ENABLED', False) or not report.order_id or report.status != 'APPROVED':
        return False
    order = report.order
    if order.settled_at or not report_has_valid_order_share(report):
        return False
    share = report_order_share(report)
    has_subsidy, amount, paid_at = report_subsidy_snapshot(report)
    if not has_subsidy or amount is None or paid_at:
        return False
    from orders.subsidies import _share_ready
    from django.db import DatabaseError
    try:
        clock = require_clock()
        ready = _share_ready(order, share, now=clock.at)
    except (SettlementClockError, DatabaseError, TypeError, ValueError):
        # A funding warning is a read projection. Unknown clock/evidence stays
        # reviewable and must never be promoted to a ready subsidy decision.
        return None
    if not ready:
        return False
    from orders.models import OrderPlatformSubsidyShare
    from django.db.models import Sum
    pending = OrderPlatformSubsidyShare.objects.filter(subsidy__order=order, paid_at__isnull=True)
    needed = pending.aggregate(total=Sum('amount'))['total'] or 0
    if not needed:
        return False
    if '_subsidy_available' not in context:
        from .models import Wallet
        from orders.subsidies import subsidy_funds
        platform = Wallet.objects.filter(user__username=settings.PLATFORM_SYSTEM_USERNAME).first()
        context['_subsidy_available'] = ((platform.coin_units_per_coin, subsidy_funds(platform)['available'])
                                         if platform else None)
    funds = context['_subsidy_available']
    if funds is None:
        return None
    from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
    units, available = funds
    from orders.subsidy_wallet import requires_native_subsidy, subsidy_amount_hundredths
    funded = pending.filter(assignment=share).select_related('assignment', 'subsidy', 'precise_entitlement').first()
    if units == COIN_HUNDREDTHS:
        precise = subsidy_amount_hundredths(order, funded) if funded else None
        return None if precise is None else available < precise
    if funded and requires_native_subsidy(order, funded):
        return None
    return available < convert_coin_units(needed, LEGACY_COIN_UNITS, units)


def report_order_share(report):
    if not report.order_id:
        return None
    rows = list(report.order.providers.all())
    for row in rows:
        if row.provider_id != report.provider_id:
            continue
        if row.provider_account_id and report.provider_account_id and row.provider_account_id != report.provider_account_id:
            continue
        if report.order.required_provider_count == 2 and (not row.provider_account_id or not report.provider_account_id):
            continue
        return row
    return None


def report_has_valid_order_share(report):
    if report.order_id:
        from orders.points_service_payment import display_has_points
        if display_has_points(report.order):
            return points_report_snapshot(report) is not None
    if report.provider_account_id:
        if hasattr(report, '_display_report_identity'):
            valid_identity = report._display_report_identity
        else:
            from club_accounts.models import LegacyAccountMap
            valid_identity = LegacyAccountMap.objects.filter(
                legacy_user_id=report.provider_id, account_id=report.provider_account_id).exists()
        if not valid_identity:
            return False
    if not report.order_id:
        return True
    rows = list(report.order.providers.all())
    if rows:
        share = report_order_share(report)
        if share is None:
            return False
        if report.status == ProviderReport.Status.APPROVED:
            return report.payout_amount == share.provider_income
        return True
    # Old single-provider orders may not have an assignment row.
    return bool(report.order.required_provider_count == 1 and report.order.provider_id == report.provider_id
                and not (report.order.provider_account_id and report.provider_account_id
                         and report.order.provider_account_id != report.provider_account_id))


def _read_dual_full_waiver(order):
    """Return no result for other paths, or unknown amounts for damaged waiver evidence."""
    from console.models import AdminAuditLog
    from orders.main_order_waiver import AUDIT_RESOURCE, DUAL_PROOF, is_waiver_refund, read_waiver_credit, waiver_evidence

    refunds = list(order.refund_records.all())
    if not any(is_waiver_refund(refund) for refund in refunds) and not (
            order.status == 'COMPLETED' and order.payment_status == 'REFUNDED'
            and AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE, object_id=str(order.pk),
                                            request_body__has_key='dual_seats').exists()):
        return None
    if len(refunds) == 1:
        refund = refunds[0]
        if isinstance(refund.benefit_effects, dict) and DUAL_PROOF in refund.benefit_effects:
            try:
                credit = read_waiver_credit(refund)
                if credit is not None:
                    return credit.coin_units_per_coin, waiver_evidence(refund)['providers']
            except (TypeError, KeyError):
                pass
    return None, ()


def read_dual_full_waiver(order, context=None):
    """Return original seat evidence, or an empty seat list when it cannot be verified."""
    from stores.context import current_store

    if (not order or order.required_provider_count != 2
            or (order.payment_status != 'REFUNDED' and not order.refunded_at)):
        return None
    store = current_store()
    if not store or order._state.db != store.database_alias:
        return None
    if context is None:
        if not hasattr(order, '_display_dual_full_waiver'):
            order._display_dual_full_waiver = _read_dual_full_waiver(order)
        return order._display_dual_full_waiver
    cache = context.setdefault('_dual_full_waivers', {})
    key = (store.database_alias, order.pk)
    if key not in cache:
        cache[key] = _read_dual_full_waiver(order)
    return cache[key]


def dual_full_waiver_seat(seats, share):
    if not share or not seats:
        return None
    identity = (share.pk, share.provider_account_id, share.provider_business_cycle)
    return next((seat for seat in seats if
                 (seat['assignment_id'], seat['provider_account_id'], seat['provider_cycle']) == identity), None)


def dual_full_waiver_amounts(verified):
    from .money import COIN_HUNDREDTHS

    income = 0 if verified else None
    return {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': income,
            'posted_income': income, 'posted_at': None}


def project_dual_full_waiver_refund_income(summary, income, refund_units):
    if summary is not None:
        summary.update(net_income=income, remaining_frozen_amount=income,
                       income_coin_units_per_coin=refund_units if income is not None else None,
                       income_breakdown_unavailable=income is None)


def project_dual_full_waiver_report(data, report, context):
    """Present verified zero service income while retaining the original report approval."""
    from .money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

    if not report.order_id or report._state.db != report.order._state.db:
        return
    result = read_dual_full_waiver(report.order, context)
    if result is None:
        return

    refund_units, seats = result
    share = report_order_share(report)
    valid_report = bool(share and report_has_valid_order_share(report))
    verified = valid_report and not report.transaction_id and dual_full_waiver_seat(seats, share) is not None
    amounts = dual_full_waiver_amounts(verified)
    income = amounts['expected_income']
    api_units = data.get('coin_units_per_coin', LEGACY_COIN_UNITS)
    approved = report.status == ProviderReport.Status.APPROVED
    original = (convert_coin_units(report.payout_amount, LEGACY_COIN_UNITS, api_units)
                if approved and valid_report else None)
    payout = income if api_units == COIN_HUNDREDTHS else original
    data.update(
        original_payout_amount=original,
        payout_amount=payout if approved and verified else None,
        expected_income=income, settlement_status='SETTLED' if verified else 'REVIEW', settled_at=None,
        precise_income=amounts,
    )
    actor = getattr(context.get('request'), 'account', None)
    if actor and actor.account_type == 'PROVIDER' and actor.pk == report.provider_account_id:
        project_dual_full_waiver_refund_income(data.get('refund_summary'), income, refund_units)


def legacy_report_commission(report):
    """Preserve the existing approval priority, including an approved zero rate."""
    if report.status == ProviderReport.Status.APPROVED:
        return report.commission_rate, '审核快照'
    if report.commission_rate:
        return report.commission_rate, '报单填写'
    try:
        profile = report.provider.escort_profile
    except EscortProfile.DoesNotExist:
        profile = None
    level = getattr(profile, 'level', None)
    if level is not None and level.is_active:
        return level.commission_rate, f'等级抽成（{level.name}）'
    return get_commission_rate(), '全局默认'


@dataclass
class ReportRead:
    """只在序列化一条报单期间复用，包括暂时无法核实的结果。"""
    report: ProviderReport
    formal_fields: FormalPointsReportFields | None = None

    @cached_property
    def edit_error(self):
        from orders.services import report_edit_error
        return report_edit_error(self.report, points_evidence=self.has_points)

    @cached_property
    def has_points(self):
        from orders.points_service_payment import display_has_points
        return bool(self.report.order_id and display_has_points(self.report.order))

    @cached_property
    def points_fields(self):
        return _points_report_fields(self.report)

    @property
    def points(self):
        return self.formal_fields.snapshot if self.formal_fields is not None else self.points_fields[0]

    @cached_property
    def transfer_pending(self):
        from orders.segment_financial_capture import transfer_income_pending
        return self.report.order_id and transfer_income_pending(self.report.order, self.report.provider_account_id, display_only=True)

    @property
    def terms_visible(self):
        return bool(self.points) if self.has_points else not self.transfer_pending

    @cached_property
    def negotiated(self):
        if self.has_points and self.formal_fields is None and self.points_fields[1] is not None:
            return self.points_fields[1]
        from orders.negotiation_settlement import report_income
        return report_income(self.report, display_only=True)

    @cached_property
    def subsidy(self):
        return report_subsidy_snapshot(self.report)

    @cached_property
    def precise(self):
        from .settlement_display import precise_report_income
        return precise_report_income(self.report)

    @cached_property
    def person_settlement(self):
        from orders.points_checkout import ordinary_settlement_order
        return self.has_points or ordinary_settlement_order(self.report.order)

    @cached_property
    def settlement(self):
        if self.person_settlement:
            from orders.points_settlement import verified_person_settlement_display
            return verified_person_settlement_display(self.report)
        from orders.negotiation_settlement import report_settlement_snapshot
        return report_settlement_snapshot(self.report)

    @cached_property
    def status(self):
        from .settlement_display import _report_settlement_status
        return _report_settlement_status(self)

    @cached_property
    def financial(self):
        return _financial_snapshot(self)


def _financial_snapshot(read):
    report, formal_fields = read.report, read.formal_fields
    approved = report.status == ProviderReport.Status.APPROVED
    if report.order_id:
        if read.has_points:
            snapshot = read.points
            if snapshot:
                income = snapshot.income_at_entry
                if formal_fields is None and report.order.refund_records.exists():
                    negotiated, retained = read.negotiated
                    if negotiated:
                        income = retained
                return {'commission_type': snapshot.commission_type, 'commission_fixed': snapshot.commission_fixed,
                        'suggested_commission_rate': snapshot.commission_rate, 'commission_source_label': '积分订单分成快照',
                        'expected_income': income, 'platform_subsidy_income': None}
            return {'commission_type': None, 'commission_fixed': None, 'suggested_commission_rate': None,
                    'commission_source_label': '积分订单收益待核对' if formal_fields is not None else '积分订单收益待接通',
                    'expected_income': None, 'platform_subsidy_income': None}
        if read.transfer_pending:
            return {'commission_type': None, 'commission_fixed': None,
                    'suggested_commission_rate': None, 'commission_source_label': '转单收益待核对',
                    'expected_income': None, 'platform_subsidy_income': None}
        if not report_has_valid_order_share(report):
            return {'commission_type': None, 'commission_fixed': None,
                    'suggested_commission_rate': None, 'commission_source_label': '收益待核对',
                    'expected_income': None, 'platform_subsidy_income': None}
        share = report_order_share(report)
        source = share or report.order
        negotiated, negotiated_income = read.negotiated
        return {
            'commission_type': share.commission_type if share else 'PERCENT',
            'commission_fixed': share.commission_fixed if share else 0,
            'suggested_commission_rate': report.commission_rate if approved else source.commission_rate,
            'commission_source_label': '审核快照' if approved else '订单分账快照',
            'expected_income': negotiated_income if negotiated else assignment_expected_income(share, order=report.order) if share else report.payout_amount if approved else source.provider_income,
            'platform_subsidy_income': assignment_platform_subsidy(share, order=report.order),
        }
    rate, label = legacy_report_commission(report)
    return {
        'commission_type': 'PERCENT',
        'commission_fixed': 0,
        'suggested_commission_rate': rate,
        'commission_source_label': label,
        'expected_income': report.payout_amount if approved else report.amount * (100 - rate) // 100,
        'platform_subsidy_income': None,
    }
