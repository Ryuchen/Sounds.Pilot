"""Reconcile every receipt-local source in bounded query pages."""
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Exists, F, OuterRef, Subquery


def _pages(query):
    last = 0
    while True:
        page = list(query.filter(pk__gt=last).order_by('pk')[:256])
        yield from page
        if len(page) < 256:
            return
        last = page[-1].pk


def verify_sources(receipt, state, *, events):
    from . import receipt_usage_sources as source
    from .models import PassRefundRepaymentAllocation
    from orders.models import (OrderAddonFundingRelease, OrderPointsFundingAllocation, OrderPreciseFundingRelease,
        OrderPointsFundingRelease, OrderPointsTransferFundingRelease, PointsPostRefundTransferRelease,
        PointsFollowupTransferRelease, PointsThirdTransferRelease,
        ReferralRefundFunding, ReferralRefundFundingRelease, ReservationPointsCancelFundingRelease,
        PointsPrestartCancelFundingRelease, PointsRefundRoundEvidence)
    from orders.points_followup_receipt_usage import facts as followup_facts
    from orders.points_transfer_followup_receipt_usage import facts as transfer_followup_facts
    from orders.points_transfer_refund_receipt_usage import facts as transfer_facts
    from orders.points_transfer_receipt_usage import facts as transfer_revision_facts
    from orders.points_post_refund_transfer_receipt_usage import facts as post_refund_transfer_facts
    from orders.points_followup_transfer_receipt_usage import facts as followup_transfer_facts

    # 从所有实际来源反查，不能只按已记事件挑表，否则会漏掉未入账的分配。
    sources = {
        PassRefundRepaymentAllocation: PassRefundRepaymentAllocation.objects.filter(receipt=receipt),
        OrderPointsFundingAllocation: OrderPointsFundingAllocation.objects.filter(receipt=receipt),
        OrderPreciseFundingRelease: OrderPreciseFundingRelease.objects.filter(allocation__receipt=receipt),
        ReferralRefundFunding: ReferralRefundFunding.objects.filter(receipt=receipt),
        ReferralRefundFundingRelease: ReferralRefundFundingRelease.objects.filter(allocation__receipt=receipt),
        OrderPointsTransferFundingRelease: OrderPointsTransferFundingRelease.objects.filter(allocation__receipt=receipt),
        PointsPostRefundTransferRelease: PointsPostRefundTransferRelease.objects.filter(allocation__receipt=receipt),
        PointsFollowupTransferRelease: PointsFollowupTransferRelease.objects.filter(allocation__receipt=receipt),
        PointsThirdTransferRelease: PointsThirdTransferRelease.objects.filter(allocation__receipt=receipt),
        ReservationPointsCancelFundingRelease: ReservationPointsCancelFundingRelease.objects.filter(allocation__receipt=receipt),
        PointsPrestartCancelFundingRelease: PointsPrestartCancelFundingRelease.objects.filter(allocation__receipt=receipt),
        OrderPointsFundingRelease: OrderPointsFundingRelease.objects.filter(allocation__receipt=receipt),
        OrderAddonFundingRelease: OrderAddonFundingRelease.objects.filter(allocation__receipt=receipt),
    }
    present = type(state).objects.filter(pk=state.pk).values(**{
        model.__name__: Exists(query) for model, query in sources.items()
    }).get()

    def pages(query):
        return _pages(query) if present[query.model.__name__] else ()

    ordinary = (getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is True
                and getattr(settings, 'ORDINARY_SERVICE_FUNDING_ENABLED', False) is True)
    points = (getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is True
              and getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True)
    seen = set()
    def match(facts):
        kind, allocation, request, amount, digest = facts
        if request in seen:
            raise ValidationError('到账用途来源请求编号重复')
        seen.add(request)
        event = events.get(request)
        if event != (kind, allocation, amount, digest):
            raise ValidationError('到账用途与实际分配凭证不一致，请先核对')

    for row in pages(sources[PassRefundRepaymentAllocation]):
        match(source.pass_facts(row))
    for row in pages(sources[OrderPointsFundingAllocation]):
        match(source.order_facts(row))
    from orders.precise_discount_funding_release import release_facts
    for row in pages(sources[OrderPreciseFundingRelease]
                      .select_related('allocation__receipt', 'refund__customer_transaction')
                      .prefetch_related('refund__order')):
        match(release_facts(row))
    for row in pages(sources[ReferralRefundFunding].select_related('refund')):
        match(source.referral_facts(row))
    for row in pages(sources[ReferralRefundFundingRelease]
                      .select_related('allocation__refund')):
        match(source.referral_release_facts(row))

    # Load order snapshots only for actual transfer sources, once per page.
    for row in pages(sources[OrderPointsTransferFundingRelease]
                      .select_related('allocation__redemption__payment__wallet', 'allocation__redemption__ledger', 'allocation__receipt', 'revision')
                      .prefetch_related('revision__order')):
        if not (getattr(settings, 'SERVICE_POINTS_TRANSFER_FUNDING_REVISION_TESTING', False) or points):
            raise ValidationError('转单到账释放尚未开放')
        match(transfer_revision_facts(row))
    for row in pages(sources[PointsPostRefundTransferRelease]
                      .select_related('allocation__redemption', 'allocation__receipt', 'revision__transfer')
                      .prefetch_related('revision__order')):
        if not points:
            raise ValidationError('退款后转单到账释放尚未开放')
        match(post_refund_transfer_facts(row))
    for row in pages(sources[PointsFollowupTransferRelease]
                      .select_related('allocation__redemption', 'allocation__receipt',
                                      'revision__transfer__previous_segment__attribution',
                                      'revision__first_posting', 'revision__second_posting',
                                      'revision__followup_revision')
                      .prefetch_related('revision__order')):
        if not points:
            raise ValidationError('二次退款后转单到账释放尚未开放')
        match(followup_transfer_facts(row))
    for row in pages(sources[PointsThirdTransferRelease]
                      .select_related('allocation__receipt', 'revision')
                      .prefetch_related('revision__order')):
        if not points:
            raise ValidationError('第三轮后转单到账释放尚未开放')
        from orders.points_third_addon_receipt_usage import third_transfer_facts
        match(third_transfer_facts(row))
    for row in pages(sources[ReservationPointsCancelFundingRelease]
                      .select_related('allocation', 'evidence__points_refund__redemption__payment',
                                      'evidence__points_refund__refund', 'evidence__points_refund__coin_transaction',
                                      'evidence__points_refund__points_ledger')):
        if not getattr(settings, 'SERVICE_POINTS_RESERVATION_CANCEL_USAGE_TESTING', False):
            raise ValidationError('预约取消到账用途试验尚未开放')
        match(source.reservation_release_facts(row))
    for row in pages(sources[PointsPrestartCancelFundingRelease]
                      .select_related('allocation__redemption', 'evidence__points_refund__redemption__payment',
                                      'evidence__points_refund__refund', 'evidence__points_refund__coin_transaction',
                                      'evidence__points_refund__points_ledger')):
        match(source.prestart_cancel_release_facts(row))
    versions = PointsRefundRoundEvidence.objects.filter(posting_id=OuterRef('posting_id'))
    prior = 'posting__transfer_followup_funding_revision__first_posting__'
    # 事件仅提示是否预加载整单。核验仍从全部实际来源反查，不能按事件筛掉明细。
    case_path = 'posting__proposal__case'
    if any(key.startswith(('points-transfer-', 'points-followup-')) for key in events):
        case_path += '__order'
    for row in pages(sources[OrderPointsFundingRelease]
                      .annotate(source_prior_refund_id=F('posting__proposal__points_terms__prior_refund_id'),
                                has_round=Exists(versions), prior_round=Subquery(versions.values('previous_id')[:1]))
                      .select_related('allocation__redemption', prior + 'funding_release_evidence',
                                      prior + 'points_refund', 'posting__proposal__points_terms',
                                      case_path, 'posting__funding_release_evidence',
                                      'posting__points_refund__redemption__payment__wallet',
                                      'posting__points_refund__redemption__ledger', 'posting__points_refund__refund',
                                      'posting__points_refund__coin_transaction', 'posting__points_refund__points_ledger')):
        if row.source_prior_refund_id:
            if not (getattr(settings, 'SERVICE_POINTS_FOLLOWUP_RECEIPT_USAGE_TESTING', False) or points):
                raise ValidationError('后续退款到账用途试验尚未开放')
            if row.has_round:
                if row.prior_round:
                    from orders.points_round_receipt_usage import facts as round_facts
                    match(round_facts(row))
                else:
                    from orders.points_third_refund_receipt_usage import facts as third_facts
                    match(third_facts(row))
                continue
            transfer = hasattr(row.posting, 'transfer_followup_funding_revision')
            match((transfer_followup_facts if transfer else followup_facts)(row))
        elif isinstance(row.posting.participants, dict):
            if not (getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_RECEIPT_USAGE_TESTING', False) or points):
                raise ValidationError('转单退款到账用途试验尚未开放')
            match(transfer_facts(row))
        else:
            if not (getattr(settings, 'SERVICE_POINTS_FIRST_REFUND_USAGE_TESTING', False) or points):
                raise ValidationError('首次积分退款到账用途试验尚未开放')
            match(source.first_negotiation_release_facts(row))
    ordinary_handover_orders = set()
    for row in pages(sources[OrderAddonFundingRelease]
                      .select_related('allocation__redemption', 'run__refund__payment__intent', 'run__refund__proposal')):
        run = row.run
        from orders.precise_discount_addon_funding import applies_to_run
        is_ordinary = bool(row.allocation.service_order_id and (run.ordinary_prestart_snapshot is not None
            or applies_to_run(run)
            or (run.handover_id and isinstance(run.ordinary_refund_snapshot, dict)
                and run.ordinary_refund_snapshot.get('kind') == 'ordinary_refund_addon_handover_v1')
            or (run.refund_id and isinstance(run.ordinary_refund_snapshot, dict)
                and run.ordinary_refund_snapshot.get('kind') == 'ordinary_addon_after_main_refund_v1')
            or (run.negotiation_id and isinstance(run.ordinary_refund_snapshot, dict)
                and 'combined' in run.ordinary_refund_snapshot and 'addon_history' in run.ordinary_refund_snapshot)))
        if not (ordinary if is_ordinary else
                (getattr(settings, 'SERVICE_POINTS_ADDON_REFUND_USAGE_TESTING', False) or points)):
            raise ValidationError('加购退款到账用途试验尚未开放')
        match(source._addon_release_facts(row))
        if is_ordinary and (run.handover_id or run.negotiation_id):
            ordinary_handover_orders.add(row.allocation.service_order_id)
    if len(seen) != state.version:
        raise ValidationError('到账用途与实际分配凭证不一致，请先核对')
    if ordinary_handover_orders:
        from orders.ordinary_refunded_addon_settlement import verify_returned_handover_release_times
        verify_returned_handover_release_times(ordinary_handover_orders)
    return state
