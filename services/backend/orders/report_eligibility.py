"""Order-linked report eligibility for providers and reviewers."""

from datetime import timedelta

from django.db.models import Q

from .aftersale_scope import applies_to
from .models import Order


REPORT_STATES = (Order.Status.GRABBED, Order.Status.IN_SERVICE, Order.Status.COMPLETED)


def report_entry_error(order, account, assignment=None, *, legacy_user=None, points_evidence=None):
    """Return the reason the report creation/open endpoint cannot be used.

    Existing reports remain available through the provider's report history.
    """
    if order.status not in REPORT_STATES:
        return '订单不存在、未完成或不属于当前陪玩'
    if assignment is None:
        if hasattr(order, 'requester_assignments'):
            assignment = next(iter(order.requester_assignments), None)
        else:
            owner = Q(provider_account=account)
            if legacy_user is not None:
                owner |= Q(provider_account__isnull=True, provider=legacy_user)
            assignment = order.providers.filter(owner).first()
    legacy_owner = (legacy_user is not None and not order.provider_account_id
                    and order.provider_id == legacy_user.pk)
    if order.provider_account_id != account.pk and not legacy_owner and assignment is None:
        return '订单不存在、未完成或不属于当前陪玩'
    if order.payment_status != Order.PaymentStatus.PAID:
        if order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED:
            return '订单已部分退款，请在报单记录中查看已有报单'
        return '订单已退款或未支付，无法创建报单；已有报单可在报单记录中查看'
    from .points_service_payment import MARKER, needs_integrated_processing
    marked = isinstance(order.funding_terms, dict) and MARKER in order.funding_terms
    if marked or (order.pk in points_evidence if points_evidence is not None else needs_integrated_processing(order)):
        from .points_funding_plan import PointsFundingPlanError
        from .points_report import verified_report_snapshot
        try:
            verified_report_snapshot(order, account.pk, getattr(legacy_user, 'pk', None))
        except PointsFundingPlanError:
            return '积分订单报单或收益快照待核对'
    if order.source_order_id or order.is_gift_snapshot:
        return '礼物打赏不需要服务报单'
    if assignment and assignment.released_at and assignment.settlement_base <= 0:
        from .segment_financial_capture import retained_transfer_accounts
        if account.pk not in retained_transfer_accounts(order):
            return '本人已退出且无结算份额，无需提交报单'
    return ''


def report_payment_allowed(order, report, *, maturing_waiver, terms=None):
    if order.payment_status == Order.PaymentStatus.PAID or maturing_waiver:
        return True
    from .negotiation_settlement import report_allowed
    return report_allowed(order, report, terms=terms)


def report_approval_error(order, report, *, maturing_waiver, display_only=False, terms=None):
    from .segment_financial_capture import transfer_income_pending
    if not display_only and order.status != Order.Status.COMPLETED:
        return '订单未完成或已退款，不能通过报单'
    if not report_payment_allowed(order, report, maturing_waiver=maturing_waiver, terms=terms):
        if not display_only:
            return '订单未完成或已退款，不能通过报单'
        if order.payment_status == Order.PaymentStatus.REFUNDED:
            return '订单已退款，不能通过报单'
        if order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED:
            return '订单已部分退款，不能通过报单'
        return '订单未支付，不能通过报单'
    if order.status != Order.Status.COMPLETED:
        return '订单未完成，不能通过报单'
    if transfer_income_pending(order, report.provider_account_id, display_only=display_only):
        return '转单收益尚未完成逐段核对，暂不能审核'
    return ''


def missing_report_evidence(report):
    missing = []
    if not report.entry_image:
        missing.append('入队截图')
    if not report.completion_image:
        missing.append('结单截图')
    if not report.result_images.exists():
        missing.append('战绩截图')
    return missing


def report_wait_reason(order, report, now):
    """只看本人的本轮报单。整单售后和分段转单另核。"""
    if not report or not report.submitted_at:
        return '待提交报单'
    if report.status != 'APPROVED':
        return '报单未通过审核'
    if order.service_freeze_hours is None:
        return '缺少报单冻结期快照'
    if now < report.submitted_at + timedelta(hours=order.service_freeze_hours):
        return '报单冻结期未满'
    return ''


def settlement_wait_reason(order, report, *, account_id, open_cases, now, deadline=None):
    """已过整单售后期的路径只再核对本人的售后范围和冻结期。"""
    if deadline is not None and now < deadline:
        return '本人售后期未满'
    if any(applies_to(case, account_id) for case in open_cases):
        return '本人涉及的售后尚未结案'
    return report_wait_reason(order, report, now)


def _settlement_evidence_error(order, report, assignment, amount, rate, now):
    """入账和回查共用。退款前后报单的应付金额由对应的原始快照另验。"""
    if (report.order_id != order.pk or report.provider_id != assignment.provider_id
            or report.provider_account_id != assignment.provider_account_id):
        return '报单与订单或陪玩不符'
    if not report.submitted_at or not report.audited_at or not report.submitted_at <= report.audited_at <= now:
        return '报单审核时间待核对'
    if report.amount != amount or report.commission_rate != rate:
        return '报单基数或抽成率与原份额不符'
    missing = missing_report_evidence(report)
    return '报单缺少：' + '、'.join(missing) if missing else ''


def segment_report_error(order, report, assignment, snapshot, now):
    return _settlement_evidence_error(order, report, assignment, snapshot.incoming_basis, snapshot.commission_rate, now)


def assignment_report_error(order, report, assignment, now):
    if report.payout_amount != assignment.provider_income:
        return '报单应付与原份额不符'
    return _settlement_evidence_error(order, report, assignment, assignment.settlement_base, assignment.commission_rate, now)
