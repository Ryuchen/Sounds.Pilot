"""Report maturity and financial/benefit processing, safe to retry."""
from django.conf import settings
from datetime import timedelta
from stores.db import transaction
from identifiers.services import batch_entity_numbers
from orders.points_receipt_usage import funding_savepoint
from django.utils import timezone
from orders.models import Order
from orders.notifier import notify_order_update
from wallet.book_write_gate import admit_wallet_write
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS
from .models import ConsumptionConfirmation
from orders.verification_cache import with_verification_scope


def notify_committed_order(order_id):
    """Send the latest order state after the surrounding transaction commits."""
    def send():
        order = Order.objects.filter(pk=order_id).first()
        if order:
            notify_order_update(order)
    transaction.on_commit(send)


def _effective_reports(order):
    from orders.services import required_report_providers
    required = required_report_providers(order)
    return required, list(order.provider_reports.filter(provider_id__in=required))


def refresh_report_clock(order):
    return _update_report_clock(order, *_effective_reports(order))


def _update_report_clock(order, required, reports):
    previous_clock = (order.report_ready_at, order.consumption_ready_at)
    ready = None
    if required and None not in required and len(reports) == len(required) and all(
        row.submitted_at and row.status in ('PENDING', 'APPROVED') for row in reports):
        ready = max(row.submitted_at for row in reports)
    order.report_ready_at = ready
    freeze_hours = order.service_freeze_hours if order.service_freeze_hours is not None else 72
    order.consumption_ready_at = ready + timedelta(hours=freeze_hours) if ready else None
    order.save(update_fields=['report_ready_at', 'consumption_ready_at'])
    if previous_clock != (order.report_ready_at, order.consumption_ready_at):
        # Order screens only consume order updates; report updates are private
        # to the provider and reviewers. Read after commit so all recipients
        # see the final committed state, including any settlement in this txn.
        notify_committed_order(order.pk)
    return order.consumption_ready_at


def aftersale_deadline(order):
    snapshot = order.gift_aftersale_hours if order.is_gift_snapshot else order.service_aftersale_hours
    if (snapshot is None and order.is_gift_snapshot and order.gift_provider_business_cycle is not None
            and not order.inviter_commission):
        # The gift writer captured both clocks when it began recording the recipient cycle.
        return None
    # Historical orders have no verified configuration snapshot; their old
    # completion-based deadline was 72 hours. Never use today's store config.
    hours = snapshot if snapshot is not None else 72
    return order.completed_at + timedelta(hours=hours) if order.completed_at else None


def refund_within_aftersale_window(order, *, now=None):
    """Completed orders need a valid deadline or a timely unresolved case."""
    status = order.status
    # The transition service sets CANCELLED in memory before its refund side
    # effect runs. Consult the still-locked persisted state in that case.
    if status == Order.Status.CANCELLED and order.pk:
        status = Order.objects.filter(pk=order.pk).values_list('status', flat=True).first() or status
    if status != Order.Status.COMPLETED:
        return True
    deadline = aftersale_deadline(order)
    if deadline is None:
        return False
    now = now or timezone.now()
    return now < deadline or order.aftersales.filter(status='OPEN', created_at__lt=deadline).exists()


def aftersale_wait_elapsed(order, *, clock=None):
    deadline = aftersale_deadline(order)
    if clock is None:
        now = timezone.now()
    else:
        from wallet.settlement_clocks import require_clock
        now = require_clock(clock).at
    return bool(deadline and now >= deadline)


def settlement_ready(order, *, clock=None):
    return aftersale_wait_elapsed(order, clock=clock) and not order.aftersales.filter(status='OPEN').exists()


def service_reports_mature(order, *, now=None, clock=None):
    """All effective submissions have reached their order-snapshot freeze deadline."""
    if order.service_clock_version is None:
        return True  # Historical settlements keep their recorded clock behavior.
    if order.service_freeze_hours is None or order.service_deposit_percent is None:
        return False
    from orders.report_eligibility import report_wait_reason
    required, reports = _effective_reports(order)
    if not required or None in required or len(reports) != len(required):
        return False
    if clock is not None:
        if now is not None:
            raise ValueError('报单成熟判断不能同时接受两个时钟')
        from wallet.settlement_clocks import require_clock
        now = require_clock(clock).at
    else:
        now = now or timezone.now()
    return all(not report_wait_reason(order, row, now) for row in reports)


@with_verification_scope
def process_order(order_id):
    lifecycle = None
    if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
        from .settlement_lifecycle import capture
        lifecycle = capture(order_id)
    with transaction.atomic(), batch_entity_numbers(transaction.get_connection()):
        admit_wallet_write()
        if lifecycle is not None:
            from .settlement_lifecycle import lock
            lock(lifecycle)
        return _process_order_with_scopes(order_id, lifecycle=lifecycle)


def _has_share_transfer(order):
    from orders.models import OrderOriginalShareTransfer
    return OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()


def _process_order_with_scopes(order_id, *, lifecycle):
    from orders.points_service_payment import needs_integrated_processing
    if getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is not True:
        return _process_order(order_id, lifecycle=lifecycle)
    candidate = Order.objects.filter(pk=order_id).first()
    if candidate and needs_integrated_processing(candidate):
        if candidate.status != Order.Status.COMPLETED:
            return False
        if _has_share_transfer(candidate):
            from orders.points_transfer_refund_access import after_transfer
            with after_transfer(order_id, phase='settlement') as locked:
                return _process_order(order_id, lifecycle=lifecycle, locked=locked)
        # The ordinary one- or two-provider points order needs the same
        # store-bound settlement capability even when it has no aftersale,
        # add-on or reassignment. Otherwise the maturity worker cannot enter
        # the real funding and settlement path for the common case.
        from orders.points_business_access import service_order
        with service_order(order_id, phase='settlement', addon=candidate.addon_intents.filter(payment__isnull=False).exists()):
            return _process_order(order_id, lifecycle=lifecycle)
    return _process_order(order_id, lifecycle=lifecycle)


def _confirm_refunded_addons(order, confirmed):
    """Resolve paid add-ons independently after verified main-order benefits."""
    from orders.addon_settlement import enabled as addon_enabled, has_paid_addons
    order.refresh_from_db(fields=['funding_benefits_resolved_at', 'settled_at'])
    if not order.funding_benefits_resolved_at:
        return confirmed
    if addon_enabled(order) and has_paid_addons(order):
        from orders.addon_consumption import confirm_addon_consumption
        return confirm_addon_consumption(order) or confirmed
    return confirmed


def _fully_refunded_transfer_addons(order, funding, *, ordinary=False):
    """Identify a zero-net add-on after the finalized manifest has been verified."""
    refund_ids = funding.get('addon_refund_ids')
    if (funding.get('addons') != [] or not isinstance(refund_ids, list) or not refund_ids or order.refund_records.exists()):
        return False
    if ordinary:
        from orders.ordinary_transfer_capability import permits
        if not (getattr(settings, 'SERVICE_ORDINARY_TRANSFER_FUNDING_TESTING', False) or permits(order)):
            return False
    else:
        from orders.points_transfer_refund_access import permits
        if not permits(order, phase='settlement'):
            return False
    totals = funding.get('addon_totals')
    return isinstance(totals, dict) and all(type(totals.get(key)) is int and totals[key] == 0 for key in (
        'paid_units', 'principal_units', 'gift_units', 'compensation_units', 'provider_units', 'inviter_units'))


def _funded_benefits_ready(order, points_order, segment_path, paid_addons):
    if points_order:
        from orders.points_business_access import permits
        from orders.points_transfer_refund_access import permits as transfer_permits
        if (not order.refund_records.exists() and (permits(order, phase='settlement', kind='service')
                or permits(order, phase='settlement', kind='addon') or transfer_permits(order, phase='settlement'))):
            from orders.points_benefit_snapshot import verify_locked
            from orders.points_funding_evidence import verify_order_funding
            receipt = order.points_redemption
            verify_locked(receipt)
            funding = verify_order_funding(order.pk, allow_finalized=True)
            return funding.fully_funded and receipt.paid_units == order.amount
    elif not order.source_order_id and (segment_path or paid_addons):
        transferred = _has_share_transfer(order)
        if segment_path and transferred:
            from .ordinary_transfer_vip_evidence import verify_locked
            verify_locked(order)
        elif (paid_addons and not transferred and order.refund_records.count() <= 1
              and not order.status_logs.filter(action='TRANSFER').exists()):
            from .ordinary_addon_vip_evidence import verify_locked
            verify_locked(order)
    return True


def _verify_default_payment(order, funding, segment_path, paid_addons):
    if order.source_order_id or Order.objects.filter(source_order=order, is_gift_snapshot=False).exists():
        return
    transferred = _has_share_transfer(order)
    if not transferred and not order.status_logs.filter(action='TRANSFER').exists():
        if not paid_addons and not order.refund_records.exists():
            if all(row.kind == 'PREPAID' and not row.refunded_amount for row in funding.sources):
                from .default_principal_evidence import verify_locked
                verify_locked(order, funding=funding)
            return
    elif not (segment_path and transferred):
        return
    # 先等资金来源和会员行锁，再采样授权时点。
    from .services import locked_profile
    _ = funding.sources
    locked_profile(order.customer_account)


def _prepare_deferred_sources(funding, decision):
    from rest_framework.exceptions import ValidationError
    try:
        _ = funding.sources
    except ValidationError:
        # 可选来源尚未核清时保留授权事实，禁止按猜测的本金补发。
        decision.license_evidence = {**decision.license_evidence,
            'points_source_pending': True, 'payment_snapshot_id': funding.snapshot.pk}
        decision.save(update_fields=['license_evidence'])


def _defer_points(order, funding, snapshot, decision, operation):
    from .license_refund_vip_review import record_deferred_points
    if snapshot:
        if decision.license_evidence.get('points_source_pending'):
            return
        terms = {'points_enabled': snapshot.points_enabled, 'points_rate': snapshot.points_rate,
                 'birthday_multiplier': snapshot.birthday_multiplier}
        units = snapshot.coin_units_per_coin
    else:
        from .selected_funding_precision import uses_precise_funding
        from orders.points_service_payment import uses_native_payment
        terms = order.funding_terms
        units = COIN_HUNDREDTHS if uses_precise_funding(order) or uses_native_payment(order) else LEGACY_COIN_UNITS
    paid, returned = funding.principal
    if snapshot:
        snapshot.awarded_refunded_principal = returned
        snapshot.save(update_fields=['awarded_refunded_principal'])
    record_deferred_points(order, decision, principal=paid - returned, terms=terms,
                           points_enabled=operation.points_enabled, coin_units_per_coin=units)


@funding_savepoint()
def _process_order(order_id, *, lifecycle=None, locked=None):
    from orders.services import settle_order
    from wallet.services import get_wallet
    from .services import update_vip
    from coupons.benefits import try_grant_periodic
    # Lock only the order before the cross-wallet mutex. A joined account row
    # would reverse the account/mutex order against refund VIP reconciliation.
    order = locked or Order.objects.select_for_update().get(pk=order_id)
    if lifecycle is not None:
        from .settlement_lifecycle import verify
        verify(order_id, lifecycle)
    from orders.points_service_payment import needs_integrated_processing
    points_order = needs_integrated_processing(order)
    from orders.early_completion_hours import early_hourly_return_mode
    early_points_hourly = points_order and early_hourly_return_mode(order) == 'LEGACY_POINTS'
    if points_order and not early_points_hourly:
        from orders.points_checkout import settlement_enabled
        if settlement_enabled() and not order.settled_at:
            settle_order(order)
            order.refresh_from_db()
        from orders.points_checkout import points_consumption_enabled
        if not points_consumption_enabled() or not order.settled_at:
            return False
        from orders.points_main_order_waiver import verified_maturing_waiver
        if verified_maturing_waiver(order):
            return False  # Membership confirmation needs its own post-waiver evidence.
        # Receipt, funding and each actual income must remain provable before
        # the ordinary net-paid membership confirmation may run.
        from orders.models import OrderSegmentSettlementManifest
        transferred = _has_share_transfer(order)
        from orders.points_business_access import permits as points_permits
        from orders.points_receipt_usage import refund_ids
        refunded = bool(refund_ids(order)) if transferred else order.refund_records.exists()
        scoped_refund = refunded and not transferred and any(
            points_permits(order, phase='settlement', kind=kind) for kind in ('service', 'addon'))
        if transferred and refunded:
            from .transfer_refunded_points_confirmation import confirm_refunded_transfer, enabled as transfer_enabled
            if order.status != 'COMPLETED' or not order.customer_account_id or not transfer_enabled():
                return False
            if not OrderSegmentSettlementManifest.objects.filter(order=order, finalized_at__isnull=False).exists():
                return False
            # 退款实销入口会锁定最终清单，核对逐人收益和同一原付款的权益快照。
            return _confirm_refunded_addons(order, confirm_refunded_transfer(order))
        if transferred:
            manifest = OrderSegmentSettlementManifest.objects.filter(order=order, finalized_at__isnull=False).first()
            if not manifest:
                return False
            from orders.segment_settlement import verify_finalized
            from orders.points_benefit_snapshot import verify_locked
            verify_finalized(order, manifest)
            verify_locked(order.points_redemption)
        elif not scoped_refund:
            from orders.points_settlement import verified_order_settlement_display
            if verified_order_settlement_display(order) != 'SETTLED':
                return False
        # Refunded points orders need their own net-paid and principal-only
        # membership confirmation. A verified payout alone is not that proof.
        if refunded:
            from .refunded_points_confirmation import confirm_refunded_order, enabled as refunded_enabled
            if not refunded_enabled():
                return False
            return _confirm_refunded_addons(order, confirm_refunded_order(order.pk))
    service_clock = None
    if order.status != 'COMPLETED' or not order.customer_account_id:
        return False
    negotiated = None
    from orders.early_completion_returns import has_posted_return
    completion_return = order.payment_status in ('PARTIALLY_REFUNDED', 'REFUNDED') and has_posted_return(order)
    if order.payment_status in order.PAYMENT_HISTORY_STATES:
        from orders.negotiation_settlement import execution_for_order
        negotiated = execution_for_order(order)
        if negotiated:
            from orders.main_order_waiver import mixed_waiver_history

            if mixed_waiver_history(order):
                negotiated = None  # The verified combined history follows ordinary service settlement.
    if order.payment_status not in order.PAID_STATES and not (negotiated or completion_return):
        return False
    # Direct payment has no trusted settlement/benefit accounting yet. Even
    # a COMPLETION-mode order bypassing its usual transition cannot mature
    # consumption or issue VIP benefits until that integration exists.
    from orders.direct_payment_models import DirectPaymentIntent
    if DirectPaymentIntent.objects.filter(order_id=order.pk).exists():
        return False
    account = order.customer_account
    from orders.financial_lock import lock_order_money
    lock_order_money()
    from orders.precise_discount_funding import prelock_receipts
    prelock_receipts(order)
    get_wallet(account_id=account.pk, for_update=True)
    account.refresh_from_db(fields=['business_cycle', 'boss_type'])
    if order.business_cycle != account.business_cycle:
        return False
    from orders.segment_financial_capture import transfer_settlement_pending
    from orders.segment_settlement import enabled as segment_enabled, protection_enabled as segment_protected
    from orders.models import OrderSegmentFinancialCoverage, OrderSegmentSettlementManifest
    subsidy_segment_path = (OrderSegmentFinancialCoverage.objects.filter(attribution__order=order, source='PLATFORM_SUBSIDY').exists()
                            and _has_share_transfer(order))
    # A persisted finalized manifest remains the authority for an in-flight
    # order even when the configuration for newly captured segments changes.
    segment_path = OrderSegmentSettlementManifest.objects.filter(order=order, finalized_at__isnull=False).exists()
    segment_manifest_verified = False
    order_notification_scheduled = False
    if segment_protected():
        segment_path = (segment_path or OrderSegmentSettlementManifest.objects.filter(order=order).exists()
                        or transfer_settlement_pending(order))
    segment_path = segment_path or subsidy_segment_path
    if (negotiated and negotiated.refund_id and isinstance(negotiated.refund.benefit_effects, dict)
            and negotiated.refund.benefit_effects.get('ordinary_transfer_negotiation_version') == 1):
        from orders.negotiation_execution import verify_execution
        from orders.negotiation_termination import verify_termination_evidence
        verify_execution(negotiated)
        verify_termination_evidence(negotiated)
        segment_path, negotiated = True, None
    elif (negotiated and not negotiated.refund_id
          and (order.ordinary_transfer_followups.filter(execution=negotiated).exists()
               or hasattr(negotiated, 'transfer_evidence'))
          and _has_share_transfer(order)):
        # The latest round may close without another money refund. The
        # finalized segment evidence and the membership verifier below check
        # the earlier actual refunds and every later agreement.
        segment_path, negotiated = True, None
    if segment_path and not negotiated:
        if not order.settled_at:
            from orders.subsidy_segment_settlement import enabled as subsidy_segment_enabled
            if not segment_enabled() and not (subsidy_segment_path and subsidy_segment_enabled()):
                return False
            paid = settle_order(order)
            if paid:
                transaction.on_commit(lambda: notify_order_update(order))
                order_notification_scheduled = True
        manifest = OrderSegmentSettlementManifest.objects.filter(order=order, finalized_at__isnull=False).first()
        if not order.settled_at or not manifest or not settlement_ready(order):
            return False
        from orders.segment_settlement import verify_finalized
        verify_finalized(order, manifest)
        segment_manifest_verified = True
        ready = order.consumption_ready_at
    else:
        from orders.service_settlement import supports_partial_service_settlement
        legacy_service = not negotiated and supports_partial_service_settlement(order)
        if legacy_service:
            from wallet.settlement_clocks import require_clock
            service_clock = require_clock()
        required, reports = _effective_reports(order)
        previous_clock = (order.report_ready_at, order.consumption_ready_at)
        ready = _update_report_clock(order, required, reports)
        order_notification_scheduled = previous_clock != (order.report_ready_at, order.consumption_ready_at)
        if not required or None in required:
            return False
        if not negotiated and not aftersale_wait_elapsed(order, clock=service_clock):
            return False
        partial = negotiated or legacy_service or (
            order.funding_terms is not None and not order.is_gift_snapshot and not order.source_order_id)
        if partial and not order.settled_at:
            if service_clock is not None:
                from wallet.settlement_clocks import clock_scope
                with clock_scope(service_clock):
                    paid = settle_order(order)
            else:
                paid = settle_order(order)
            if paid and not order_notification_scheduled:
                transaction.on_commit(lambda: notify_order_update(order))
                order_notification_scheduled = True
            if not order.settled_at:
                return False
        if not settlement_ready(order, clock=service_clock):
            return False
        if not required.issubset(row.provider_id for row in reports if row.status == 'APPROVED'):
            return False
        if negotiated:
            from orders.negotiation_settlement import verify_finalized
            verify_finalized(order, negotiated)
    if service_clock is not None:
        from orders.service_settlement import verify_legacy_service_reports
        verify_legacy_service_reports(order, service_clock, require_approved=True)
    previous_state = (order.settled_at, order.consumption_confirmed_at)

    def notify_changed_order():
        if not order_notification_scheduled and (order.settled_at, order.consumption_confirmed_at) != previous_state:
            transaction.on_commit(lambda: notify_order_update(order))

    def confirmation_now():
        return service_clock.at if service_clock is not None else timezone.now()

    # Legacy/non-partial orders keep their recorded settlement-clock rules;
    # confirmation below also requires the last effective report clock.
    if order.settlement_mode == 'REPORT_APPROVAL' and not order.settled_at:
        if not service_reports_mature(order, clock=service_clock):
            return False
        if service_clock is not None:
            from wallet.settlement_clocks import clock_scope
            with clock_scope(service_clock):
                settle_order(order)
        else:
            settle_order(order)
        if not order.settled_at:
            return False
    if order.is_gift_snapshot or not ready or ready > confirmation_now():
        notify_changed_order()
        return False
    from orders.addon_settlement import enabled as addon_settlement_enabled, has_paid_addons
    if completion_return:
        completion_plan = getattr(order, 'precise_settlement', None)
        if completion_plan is not None:
            from orders.precise_settlement import verify_plan
            verify_plan(order, completion_plan, list(order.providers.order_by('pk')), clock=service_clock)
        elif order.price_unit_snapshot in ('小时', '时', 'hour', '人·小时'):
            from orders.early_completion_hours import verify_legacy_hourly_credits
            verify_legacy_hourly_credits(order)
        else:
            from orders.precise_round_completion import verify_legacy_round_credits
            verify_legacy_round_credits(order)
    paid_addons = has_paid_addons(order)
    if paid_addons:
        from orders.precise_settlement_models import OrderPreciseSettlement
        precise = OrderPreciseSettlement.objects.select_related(
            'payment__wallet', 'shop_transaction__wallet__user').filter(order=order).first()
        retained = negotiated and ((negotiated.proposal.precise_basis or {}).get('team') or {}).get('retained_addon')
        if precise:
            if not retained:
                from orders.precise_settlement import verify_plan
                if not precise.finalized_at:
                    return False
                verify_plan(order, precise, list(order.providers.order_by('pk')), clock=service_clock)
        elif segment_path:
            # The ordinary segment branch just verified this manifest under
            # the same locks. An alternate negotiated path has not done so.
            if not segment_manifest_verified:
                manifest = OrderSegmentSettlementManifest.objects.filter(order=order, finalized_at__isnull=False).first()
                if not manifest:
                    return False
                from orders.segment_settlement import verify_finalized
                verify_finalized(order, manifest)
            terms = manifest.plan if isinstance(manifest.plan, dict) else {}
            funding = terms.get('ordinary_transfer_funding') or terms.get('points_funding') or {}
            if (not funding.get('addons') and not funding.get('addon_history')
                    and not _fully_refunded_transfer_addons(order, funding, ordinary=not points_order)):
                return False
        else:
            if not addon_settlement_enabled(order):
                return False
            from orders.points_settlement import verified_order_settlement_display
            if verified_order_settlement_display(order) != 'SETTLED':
                return False
        from orders.addon_consumption import confirm_addon_consumption
        confirm_addon_consumption(order)
    from wallet.store_card_payment import is_card_principal_order
    from .achievement_metrics import record_achievement_event
    from .default_principal_evidence import ConfirmationFunding
    from .license_refund_vip_review import record_locked
    from .models import ClubOperationConfig
    from .services import award_order_points, config

    card = is_card_principal_order(order)
    selected = not card and order.funding_terms is not None
    funding = ConfirmationFunding(order)
    snapshot = None
    if selected:
        from .selected_funding_precision import uses_precise_funding
        from orders.segment_native_wallet import has_transfer
        selected_transfer = segment_manifest_verified and has_transfer(order)
        selected_refund = negotiated and (negotiated.proposal.precise_basis or {}).get('selected_principal')
        if uses_precise_funding(order) and not selected_refund and not selected_transfer:
            from orders.precise_settlement import verify_plan
            from orders.precise_settlement_models import OrderPreciseSettlement
            plan = OrderPreciseSettlement.objects.filter(order=order, finalized_at__isnull=False).first()
            if not plan:
                return False
            verify_plan(order, plan, list(order.providers.order_by('pk')), clock=service_clock)
    elif not card:
        snapshot = funding.snapshot
        if snapshot is None:
            return False
    if order.funding_benefits_resolved_at:
        notify_changed_order()
        return False
    if card:
        from .store_card_confirmation import settled_card_payment
        payment = settled_card_payment(order, new_benefit=True)
        terms = payment.request.response['data'].get('card_benefits')
        if terms is None:
            return False
        payment_vip = terms['vip_enabled']
    else:
        config()
        payment_vip = order.funding_terms['vip_enabled'] if selected else snapshot.vip_enabled
    operation = ClubOperationConfig.objects.select_for_update().get(pk=1)
    fields = ['funding_benefits_resolved_at']
    if selected:
        order.funding_award_refunded_principal = funding.principal[1]
        fields.append('funding_award_refunded_principal')

    decision = None
    if payment_vip and operation.vip_enabled:
        if selected:
            if not _funded_benefits_ready(order, points_order, segment_path, paid_addons):
                return False
        elif not card:
            _verify_default_payment(order, funding, segment_path, paid_addons)
        # 实销按退回的全部店币核对，积分只扣退回的本金。
        returned = order.refunded_amount()
        decision = record_locked(order, paid_units=order.amount, refunded_units=returned,
            payment_vip=True, confirmation_vip=True, decided_at=confirmation_now())
        if snapshot and decision.outcome == 'UNKNOWN':
            _prepare_deferred_sources(funding, decision)
        if snapshot and not paid_addons and order.addon_intents.exists():
            decision.license_evidence = {**decision.license_evidence, 'unpaid_addon_intents': True}
            decision.save(update_fields=['license_evidence'])

    # 关闭会员或授权待核对也要保留本次决定，避免续期后重发。
    order.funding_benefits_resolved_at = decision.decided_at if decision else confirmation_now()
    order.save(update_fields=fields)
    record_achievement_event(order)
    if not decision or decision.outcome != 'ALLOW':
        if decision and decision.outcome == 'UNKNOWN' and not card:
            _defer_points(order, funding, snapshot, decision, operation)
        notify_changed_order()
        return False
    if not card:
        award_order_points(order, service_confirmed=True, operation=operation, funding=funding)
    row, new = ConsumptionConfirmation.objects.get_or_create(order=order, defaults={
        'account': account, 'business_cycle': order.business_cycle, 'amount': order.amount,
        'refunded_amount': returned, 'confirmed_at': confirmation_now()})
    if service_clock is not None and (
            row.account_id != account.pk or row.business_cycle != order.business_cycle
            or row.amount != order.amount or row.refunded_amount != returned
            or row.reversed_at is not None or row.reversed_by_refund_id is not None
            or row.confirmed_at is None
            or (order.consumption_confirmed_at and order.consumption_confirmed_at != row.confirmed_at)):
        from orders.settlement import SettlementError
        raise SettlementError('原实销确认记录与订单事实不一致，需人工核对')
    if not order.consumption_confirmed_at:
        order.consumption_confirmed_at = row.confirmed_at
        order.save(update_fields=['consumption_confirmed_at'])
    update_vip(account, operation=operation)
    try_grant_periodic(account)
    notify_changed_order()
    return new
