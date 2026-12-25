"""Release verified negotiated service earnings after each overlapping clock."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from stores.db import transaction

from club_accounts.models import LegacyAccountMap
from users.models import EscortProfile
from wallet.models import ProviderReport, get_platform_wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.services import get_wallet
from .report_eligibility import assignment_report_error, report_wait_reason, settlement_wait_reason
from .ordinary_addon_production import eligible as _ordinary_addon_eligible
from .financial_lock import lock_existing_order_money, lock_order_money
from .models import NegotiationExecution, OrderOriginalShareTransfer
from .negotiation_execution import verify_execution
from .precise_negotiation import exact_terms, terms_unit
from .settlement import ordinary_income_matches, SettlementError, assert_order_conserved


def _has_execution_marker(order):
    return any(isinstance(row.benefit_effects, dict) and row.benefit_effects.get('negotiation_execution_version') == 1
               for row in order.refund_records.all())


def _zero_report_id(order):
    """Avoid per-report lookups for normal orders; money paths always re-read."""
    from .negotiation_zero import MARKER, marked_execution_id
    if not isinstance(order.funding_terms, dict) or MARKER not in order.funding_terms:
        return None
    return marked_execution_id(order)


def execution_for_order(order, *, lock=False):
    """Read only the new receipt when an order explicitly carries its marker."""
    from .negotiation_zero import marked_execution_id
    from .negotiation_followup_accounting import marked_followup_id
    try:
        followup_id = marked_followup_id(order)
        zero_id = marked_execution_id(order)
    except ValidationError as exc:
        raise SettlementError('协商标记待核对') from exc
    if followup_id is not None:
        from .models import NegotiationFollowupLink
        query = NegotiationFollowupLink.objects.filter(pk=followup_id, order_id=order.pk).select_related('execution')
        link = (query.select_for_update() if lock else query).first()
        if not link:
            raise SettlementError('追加协商凭证缺失')
        return link.execution
    refunds = [row for row in order.refund_records.all()
               if isinstance(row.benefit_effects, dict) and row.benefit_effects.get('negotiation_execution_version') == 1]
    if zero_id is not None:
        if refunds:
            raise SettlementError('订单同时存在多种协商凭证，须先核对')
        if NegotiationExecution.objects.filter(zero_order_id=order.pk).exclude(pk=zero_id).exists():
            raise SettlementError('订单存在未关联的追加协商凭证')
        query = NegotiationExecution.objects.filter(pk=zero_id, zero_order_id=order.pk).defer('store_card_return')
        execution = (query.select_for_update() if lock else query).first()
        if not execution:
            raise SettlementError('零退款协商执行凭证缺失')
        return execution
    if not refunds:
        return None
    if len(refunds) != 1:
        raise SettlementError('协商退款凭证数量异常')
    # An added zero-refund receipt must not be mistaken for an unaffected
    # provider if the chain marker is missing.  Older stores at migration
    # 0120 have no zero-order column, so inspect only when a refund exists.
    connection = transaction.get_connection()
    with connection.cursor() as cursor:
        columns = {item.name for item in connection.introspection.get_table_description(
            cursor, NegotiationExecution._meta.db_table)}
    if ('zero_order_id' in columns and
            NegotiationExecution.objects.filter(zero_order_id=order.pk).exists()):
        raise SettlementError('订单存在未关联的追加协商凭证')
    query = NegotiationExecution.objects.filter(refund_id=refunds[0].pk)
    if 'store_card_return_id' not in columns:
        query = query.defer('store_card_return')
    execution = (query.select_for_update() if lock else query).first()
    if not execution:
        raise SettlementError('协商退款执行凭证缺失')
    return execution


def report_allowed(order, report, *, terms=None):
    """A verified service agreement establishes which reports remain valid.

    The caller owns the order lock for changes; serializers may call this in
    their own read transaction.  Verification itself also locks money evidence.
    """
    if not report.provider_account_id or not report.provider_id:
        return False
    if order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED:
        from .main_order_waiver import has_partial_waivers, verify_partial_waivers
        if has_partial_waivers(order):
            from django.core.exceptions import ObjectDoesNotExist, MultipleObjectsReturned
            from .models import Order

            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order.pk)
                lock_existing_order_money()
                try:
                    verify_partial_waivers(order)
                    assignment = order.providers.get()
                except (ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
                    raise SettlementError('主单部分免单的原报单待核对') from exc
                return (report.provider_account_id, report.provider_id, report.amount, report.commission_rate) == (
                    assignment.provider_account_id, assignment.provider_id, assignment.settlement_base,
                    assignment.commission_rate)
    if order.payment_status in (order.PaymentStatus.PARTIALLY_REFUNDED, order.PaymentStatus.REFUNDED):
        from .early_completion_hours import applied_dual_hourly_refund, verify_dual_hourly_refund
        from .early_completion_returns import has_posted_return, posted_return
        dual_refund = order.status == order.Status.COMPLETED and applied_dual_hourly_refund(order)
        if dual_refund or has_posted_return(order):
            from .models import Order
            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order.pk)
                lock_existing_order_money()
                if dual_refund:
                    refund = applied_dual_hourly_refund(order)
                    if not refund or order.status != Order.Status.COMPLETED:
                        return False
                    verify_dual_hourly_refund(order, refund)
                    return (report.order_id == order.pk and report._state.db == order._state.db
                            and order.providers.filter(provider_account_id=report.provider_account_id,
                                provider_id=report.provider_id, settlement_base=report.amount,
                                commission_rate=report.commission_rate).exists())
                completion = posted_return(order)
                if not completion or not completion[1]['refund_amount']:
                    raise SettlementError('提前完成退款凭证待核对')
                from .points_service_payment import needs_integrated_processing
                if needs_integrated_processing(order):
                    from .points_funding_plan import PointsFundingPlanError
                    from .points_report import verified_report_snapshot
                    try:
                        snapshot = verified_report_snapshot(order, report.provider_account_id, report.provider_id)
                    except PointsFundingPlanError as exc:
                        raise SettlementError('积分提前完成报单或收益快照待核对') from exc
                    return (report.order_id == order.pk and report._state.db == order._state.db
                            and report.amount == snapshot.incoming_basis
                            and report.commission_rate == snapshot.commission_rate
                            and report.provider_account_id == snapshot.segment.provider_account_id)
                assignment = completion[0].assignment
                return (report.provider_account_id, report.provider_id, report.amount) == (
                    assignment.provider_account_id, assignment.provider_id, assignment.settlement_base)
    from .points_service_payment import needs_integrated_processing
    if needs_integrated_processing(order) and order.refund_records.exists():
        from .points_funding_plan import PointsFundingPlanError
        from .points_report import verified_report_snapshot
        try:
            if terms is None or not terms.matches(order, report):
                verified_report_snapshot(order, report.provider_account_id, report.provider_id)
            return True
        except PointsFundingPlanError as exc:
            raise SettlementError('积分协商退款报单凭证待核对') from exc
    try:
        zero_id = _zero_report_id(order) if order.payment_status == order.PaymentStatus.PAID else None
    except ValidationError as exc:
        raise SettlementError('零退款协商标记待核对') from exc
    if not zero_id and (order.payment_status not in (order.PaymentStatus.PARTIALLY_REFUNDED, order.PaymentStatus.REFUNDED)
                        or not _has_execution_marker(order)):
        return False
    with transaction.atomic():
        from .models import Order
        # Keep the same order -> money -> receipt lock order as execution and
        # settlement, including read-only report endpoints on MySQL.
        order = Order.objects.select_for_update().get(pk=order.pk)
        lock_existing_order_money()
        from .models import OrderTransferNegotiationEvidence
        if OrderTransferNegotiationEvidence.objects.filter(order=order).exists():
            try:
                from .ordinary_transfer_continuation import verify_locked
                verify_locked(order)
            except (ValidationError, ValueError) as exc:
                raise SettlementError('转单协商报单凭证待核对') from exc
            return order.providers.filter(provider_id=report.provider_id,
                                          provider_account_id=report.provider_account_id).exists()
        execution = execution_for_order(order, lock=True)
        if not execution or not execution.termination_processed_at:
            return False
        try:
            from .negotiation_followup_accounting import marked_followup_id
            followup_id = marked_followup_id(order)
            if followup_id is not None:
                from .models import NegotiationFollowupLink
                from .negotiation_followup_accounting import verify_followup_accounting, verify_followup_termination
                link = NegotiationFollowupLink.objects.select_for_update().get(pk=followup_id, order=order, execution=execution)
                from .ordinary_addon_followup_settlement import is_followup
                if is_followup(link):
                    from .ordinary_followup_capability import stage_enabled
                    if not stage_enabled('ORDINARY_ADDON_FOLLOWUP_SETTLEMENT_INTERNAL_TESTING'):
                        raise ValidationError('带加购的追加售后结算尚未开放')
                    from .ordinary_addon_followup_posting import verify_posting_locked
                    verify_posting_locked(link)
                else:
                    verify_followup_accounting(link)
                verify_followup_termination(link)
            elif zero_id:
                from .negotiation_zero import verify_zero_execution, verify_zero_termination
                if execution.zero_order_id != order.pk:
                    raise ValidationError('零退款协商订单不一致')
                verify_zero_execution(execution); verify_zero_termination(execution)
            else:
                expected = order.PaymentStatus.REFUNDED if execution.refund.amount == order.amount else order.PaymentStatus.PARTIALLY_REFUNDED
                if execution.refund.order_id != order.pk or order.payment_status != expected:
                    raise ValidationError('协商退款状态待核对')
                verify_execution(execution)
                from .negotiation_termination import verify_termination_evidence
                verify_termination_evidence(execution)
        except (ValidationError, ValueError) as exc:
            raise SettlementError('协商退款凭证待核对') from exc
        return order.providers.filter(provider_id=report.provider_id,
                                      provider_account_id=report.provider_account_id).exists()


def mixed_waiver_income(order, account_id, user_id, *, report=None, display_only=False):
    """Project the verified net service income in the original wallet unit."""
    from .main_order_waiver import mixed_waiver_candidate, mixed_waiver_history

    if display_only and getattr(order, '_display_no_refunds', False):
        return None
    if display_only and _prefetch_proves_no_partial_waiver(order, account_id):
        return None
    if not mixed_waiver_candidate(order):
        return None
    unknown = {'coin_units_per_coin': COIN_HUNDREDTHS, 'expected_income': None,
               'posted_income': None, 'posted_at': None}
    try:
        history = mixed_waiver_history(order, read_only=True)
        assignment = order.providers.filter(provider_account_id=account_id, provider_id=user_id).first()
        if not history or not assignment:
            return unknown
        if report is not None:
            from wallet.reporting import report_has_valid_order_share

            if (not report_has_valid_order_share(report)
                    or (report.amount, report.commission_rate) != (assignment.settlement_base, assignment.commission_rate)):
                return unknown
        # History verification reconciles any final provider credit with this
        # amount and the original settlement time before it can be displayed.
        posted_at = (assignment.settled_at if order.settled_at
                     and order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED else None)
        return {'coin_units_per_coin': history.payment.coin_units_per_coin, 'expected_income': history.pending_income,
                'posted_income': history.pending_income if posted_at else None, 'posted_at': posted_at}
    except (SettlementError, ValidationError, ValueError):
        return unknown


def _prefetch_proves_no_partial_waiver(order, account_id):
    """Reuse the unfiltered list prefetch to skip candidate queries when no waiver row exists."""
    from .main_order_waiver import PARTIAL_PROOF

    evidence = getattr(order, '_provider_refund_evidence', None)
    cache = getattr(order, '_prefetched_objects_cache', None)
    rows = cache.get('refund_records') if isinstance(cache, dict) else None
    if not (isinstance(evidence, dict) and evidence.get('account_id') == account_id and rows is not None):
        return False
    return all(isinstance(row.benefit_effects, dict) and PARTIAL_PROOF not in row.benefit_effects
               for row in rows)


def report_income(report, *, display_only=False):
    """Return the negotiated entitlement, without presenting the original as net."""
    from django.conf import settings
    if (display_only and report.order_id and getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True
            and not transaction.get_connection().in_atomic_block):
        from .points_business_access import report_scope
        try:
            with transaction.atomic(), report_scope(report.pk):
                return _report_income(report, display_only=display_only)
        except ValidationError:
            return True, None
    return _report_income(report, display_only=display_only)


def _early_points_hourly(order):
    from .early_completion_hours import early_hourly_return_mode
    return early_hourly_return_mode(order) == 'LEGACY_POINTS'


def _report_income(report, *, display_only=False, terms=None):
    if not report.order_id:
        return False, None
    order = report.order
    mixed = mixed_waiver_income(order, report.provider_account_id, report.provider_id, report=report, display_only=display_only)
    if mixed is not None:
        income = mixed['expected_income']
        try:
            return True, convert_coin_units(income, mixed['coin_units_per_coin'], LEGACY_COIN_UNITS) if income is not None else None
        except ValueError:
            return True, None
    from .points_service_payment import display_has_points, needs_integrated_processing
    points_order = display_has_points(order) if display_only else needs_integrated_processing(order)
    if points_order and (order.refund_records.exists() or _early_points_hourly(order)):
        from .points_funding_plan import PointsFundingPlanError
        from .points_report import verified_report_snapshot
        from .models import PointsNegotiationPosting
        verified = terms.snapshot if terms and terms.matches(order, report) else None
        if _early_points_hourly(order):
            from .early_completion_hours import early_hourly_return_mode, retained_provider_income
            from .settlement import SettlementError
            try:
                snapshot = verified or verified_report_snapshot(order, report.provider_account_id, report.provider_id)
                mode = early_hourly_return_mode(order)
                if mode != 'LEGACY_POINTS':
                    raise SettlementError('提前完成积分小时单凭证待核对')
                return True, retained_provider_income(order, report.provider_account_id)
            except (PointsFundingPlanError, SettlementError):
                return False, None
        try:
            with transaction.atomic():
                snapshot = verified or verified_report_snapshot(order, report.provider_account_id, report.provider_id)
                postings = list(PointsNegotiationPosting.objects.filter(points_refund__redemption__order=order))
                if len(postings) not in (1, 2):
                    return True, None
                shares = [share for posting in postings for share in posting.shares.filter(
                    account_id=report.provider_account_id)]
                if len(shares) > 1:
                    return True, None
                if len(postings) == 1 and isinstance(postings[0].participants, list):
                    prior = next((row.get('prior_addon_deduction', 0) for row in postings[0].participants
                                  if row.get('account_id') == report.provider_account_id), 0)
                    from .addon_main_deduction import deductions_at
                    current = deductions_at(order).get(report.provider_account_id, 0)
                    value = (shares[0].retained_income if shares else snapshot.income_at_entry - prior) - (current - prior)
                    return True, value if 0 <= value and current >= prior else None
                if shares:
                    return True, shares[0].retained_income
                return True, snapshot.income_at_entry
        except (PointsFundingPlanError, PointsNegotiationPosting.DoesNotExist,
                PointsNegotiationPosting.MultipleObjectsReturned):
            return True, None
    try:
        zero_id = _zero_report_id(order) if order.payment_status == 'PAID' else None
    except ValidationError:
        return True, None
    if not zero_id and (order.payment_status not in ('PARTIALLY_REFUNDED', 'REFUNDED') or not _has_execution_marker(order)):
        return False, None
    with transaction.atomic():
        try:
            from .models import Order
            order = Order.objects.select_for_update().get(pk=order.pk)
            lock_existing_order_money()
            execution = execution_for_order(order, lock=True)
            if not execution:
                return False, None
            if not report_allowed(order, report):
                return True, None
            from .negotiation_followup_accounting import marked_followup_id
            followup_id = marked_followup_id(order)
            if followup_id is not None:
                from .models import NegotiationFollowupLink, NegotiationExecutionShare
                link = NegotiationFollowupLink.objects.get(pk=followup_id, order=order, execution=execution)
                from .ordinary_addon_followup_settlement import is_followup
                if is_followup(link):
                    facts = link.order.points_settlement.ordinary_refund_addon_evidence.facts['people']
                    prior = next((row for row in facts if row['account_id'] == report.provider_account_id and row['affected']), None)
                    if prior:
                        return True, prior['main_income']
                shares = list(NegotiationExecutionShare.objects.filter(
                    execution_id__in=[link.previous_id, link.execution_id], account_id=report.provider_account_id))
                if len(shares) == 1 and shares[0].coin_units_per_coin == COIN_HUNDREDTHS:
                    try:
                        return True, convert_coin_units(shares[0].retained_income, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
                    except ValueError:
                        return True, None
                return (True, shares[0].retained_income) if len(shares) == 1 else (True, None)
            affected = execution.shares.filter(account_id=report.provider_account_id).first()
            assignment = order.providers.filter(provider_id=report.provider_id,
                                                  provider_account_id=report.provider_account_id).first()
            if not assignment:
                return True, None
            if affected and affected.coin_units_per_coin == COIN_HUNDREDTHS:
                try:
                    return True, convert_coin_units(affected.retained_income, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
                except ValueError:
                    # The report's precise_income projection carries this amount.
                    return True, None
            if OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists():
                return True, affected.retained_income if affected else assignment.provider_income
            from .addon_main_deduction import deductions_at
            prior = deductions_at(order, before=execution.created_at).get(report.provider_account_id, 0)
            current = deductions_at(order).get(report.provider_account_id, 0)
            base = affected.retained_income if affected else assignment.provider_income - prior
            amount = base - (current - prior)
            return True, amount if 0 <= amount and current >= prior else None
        except (SettlementError, ValidationError):
            return True, None


def _check_credit(tx, *, order, amount, account_id=None, user_id=None, kind='INCOME', platform=False,
                  units=LEGACY_COIN_UNITS, lock_legacy_application=True):
    if not amount:
        if tx is not None:
            raise SettlementError('零收益却存在结算流水')
        return
    wallet = get_platform_wallet(for_update=True) if platform else get_wallet(
        user_id=user_id, account_id=account_id, for_update=True)
    if (not tx or tx.order_id != order.pk or tx.wallet_id != wallet.pk or tx.tx_type != kind
            or tx.status != 'SUCCESS' or tx.amount != amount or tx.coin_units_per_coin != units
            or tx.reversal_of_id or tx.reversals.exists()
            or tx.balance_after != tx.balance_before + tx.amount):
        raise SettlementError('协商收益结算流水待核对')
    if kind == 'INCOME' and not platform and tx.remark == f'订单收入：{order.order_no}':
        if units == COIN_HUNDREDTHS:
            from wallet.models import RefundDepositIncomeApplication
            if RefundDepositIncomeApplication.objects.filter(source_transaction=tx).exists():
                raise SettlementError('百分位协商收入的退款补差流水待核对')
            return
        from wallet.refund_deposit import protection_enabled, _verify_application
        if protection_enabled():
            from wallet.models import RefundDepositDeficit, RefundDepositIncomeApplication
            application = RefundDepositIncomeApplication.objects.filter(source_transaction=tx).select_related('profile').first()
            if application:
                if application.profile.account_id != account_id or application.profile.user_id != user_id:
                    raise SettlementError('收益补押金账户不一致')
                try:
                    _verify_application(application, source=tx, profile=application.profile, lock=lock_legacy_application)
                except ValueError as exc:
                    raise SettlementError('收益补押金流水异常') from exc
            elif RefundDepositDeficit.objects.filter(account_id=account_id, created_at__lte=tx.created_at).exists():
                raise SettlementError('收益缺少退款押金补差记录')


def require_principal_funding_locked(order):
    # 赠送和赔付余额不能当作门店本金发放。
    funding = list(order.funding_allocations.select_for_update().order_by('pk'))
    if (not funding or sum(row.amount for row in funding) != order.amount
            or any(row.kind in ('GIFT', 'COMPENSATION') and row.amount > row.refunded_amount for row in funding)):
        raise SettlementError('订单赠送或赔付来源须先通过门店补资结算')


def post_negotiated_income(order, assignment, profile, amount, units, now, posting_clock, trace_id):
    from .services import _credit_wallet
    from wallet.income import hold_provider_income

    income = _credit_wallet(order=order, amount=amount, tx_type='INCOME', remark=f'订单收入：{order.order_no}',
        event='order.settle.negotiated', trace_id=trace_id, account_id=assignment.provider_account_id,
        user_id=assignment.provider_id, coin_units_per_coin=units, posting_clock=posting_clock)
    if units == COIN_HUNDREDTHS:
        if income:
            from wallet.notifier import notify_wallet_update
            transaction.on_commit(lambda: notify_wallet_update(income.wallet))
    else:
        hold_provider_income(income, profile=profile, hold_hours=0,
                             deposit_percent=order.service_deposit_percent, apply_without_hold=True)
    assignment.settled_at = now
    assignment.save(update_fields=['settled_at'])
    return income


def negotiated_aftersale_start(order, execution, assignment, share):
    """A service-time termination starts at agreement; later refunds do not reset it."""
    if share and (execution.completed_by_negotiation or assignment.released_at == execution.accepted_at):
        return execution.accepted_at
    return order.completed_at


def _verify_settled_assignment(order, execution, assignment, share, report):
    """Verify one already-paid share without releasing another participant."""
    from .precise_team_negotiation import original_income, verify_person_credit
    account_id, user_id = assignment.provider_account_id, assignment.provider_id
    basis = execution.proposal.precise_basis
    team = (basis or {}).get('team')
    amount = share.retained_income if share else original_income(basis, assignment)
    if not assignment.settled_at or not report or not report.submitted_at:
        raise SettlementError('陪玩结算凭证不完整')
    if (report_wait_reason(order, report, assignment.settled_at)
            or assignment_report_error(order, report, assignment, assignment.settled_at)
            or assignment.settled_at < order.completed_at):
        raise SettlementError('已结算陪玩的报单或时限凭证异常' if share else '未受影响陪玩的报单或时限凭证异常')
    if share:
        if (share.settled_at != assignment.settled_at or report.pk != share.settled_report_id
                or report.submitted_at != share.report_submitted_at
                or assignment.settled_at < negotiated_aftersale_start(
                    order, execution, assignment, share) + timedelta(hours=order.service_aftersale_hours)):
            raise SettlementError('已结算陪玩的报单或时限凭证异常')
        if amount and (not share.income_transaction or share.income_transaction.wallet.account_id != account_id
                       or share.income_transaction.wallet.user_id != user_id):
            raise SettlementError('协商收益结算流水待核对')
        credits = list(order.transactions.filter(tx_type='INCOME', status='SUCCESS', reversal_of__isnull=True,
            wallet__account_id=account_id, wallet__user_id=user_id, remark=f'订单收入：{order.order_no}'))
        if (len(credits) != (1 if amount else 0)
                or (credits and credits[0].pk != share.income_transaction_id)):
            raise SettlementError('协商收益结算流水待核对')
        from .legacy_negotiation_wallet import requires_proof as requires_cutover_proof
        wallet_units = (COIN_HUNDREDTHS if execution.refund_id and requires_cutover_proof(
            execution.refund, execution=execution) else share.coin_units_per_coin)
        if team:
            verify_person_credit(order, assignment, report, share.income_transaction, amount, team)
        else:
            _check_credit(share.income_transaction, order=order,
                          amount=convert_coin_units(amount, share.coin_units_per_coin, wallet_units),
                          account_id=account_id, user_id=user_id, units=wallet_units)
        from wallet.refund_recovery_order import tracking_enabled
        if tracking_enabled():
            from wallet.models import RefundDepositRecoveryPermit
            permit = RefundDepositRecoveryPermit.objects.filter(zero_negotiated_share=share).first()
            if permit and (amount != 0 or permit.account_id != account_id or permit.order_id != order.pk
                    or permit.profile.account_id != account_id or permit.close_reason != 'ZERO_NEGOTIATED_SETTLED'
                    or not permit.closed_at or permit.income_application_id or permit.zero_income_settlement_id):
                raise SettlementError('协商零收益补差凭证异常')
    else:
        evidence = execution.unaffected_report_evidence.get(str(assignment.pk))
        if (not isinstance(evidence, dict) or evidence.get('report_id') != report.pk
                or evidence.get('submitted_at') != report.submitted_at.isoformat()
                or evidence.get('settled_at') != assignment.settled_at.isoformat()
                or assignment.settled_at < order.completed_at + timedelta(hours=order.service_aftersale_hours)):
            raise SettlementError('未受影响陪玩的报单或时限凭证异常')
        allocations = execution.refund.negotiated_allocation if execution.refund_id else execution.zero_allocation
        prior = next((item for item in allocations
                      if item.get('share_id') == assignment.pk), None)
        if prior and prior.get('settled') and (
                not report.audited_at or not report.auditor_id or not report.auditor_account_id
                or not report.submitted_at <= report.audited_at <= assignment.settled_at
                or evidence.get('audited_at') != report.audited_at.isoformat()
                or evidence.get('auditor_id') != report.auditor_id
                or evidence.get('auditor_account_id') != report.auditor_account_id
                or not LegacyAccountMap.objects.filter(account_id=report.auditor_account_id,
                                                       legacy_user_id=report.auditor_id).exists()):
            raise SettlementError('未受影响陪玩的审核凭证异常')
        credits = list(order.transactions.filter(tx_type='INCOME', status='SUCCESS', reversal_of__isnull=True,
            wallet__account_id=account_id, wallet__user_id=user_id, remark=f'订单收入：{order.order_no}'))
        if (len(credits) != (1 if amount else 0)
                or evidence.get('income_transaction_id') != (credits[0].pk if credits else None)):
            raise SettlementError('未受影响陪玩的结算流水待核对')
        credit = credits[0] if credits else None
        if team:
            verify_person_credit(order, assignment, report, credit, amount, team)
        else:
            _check_credit(credit, order=order, amount=amount, account_id=account_id, user_id=user_id)


def report_settlement_snapshot(report):
    """Read a negotiated report's own verified status without doing settlement."""
    if not report.order_id:
        return None
    try:
        zero_id = _zero_report_id(report.order) if report.order.payment_status == 'PAID' else None
    except ValidationError:
        return ('REVIEW', None)
    if not zero_id and (report.order.payment_status not in ('PARTIALLY_REFUNDED', 'REFUNDED')
                        or not _has_execution_marker(report.order)):
        return None
    from .models import Order
    from wallet.services import WalletAddressingError
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=report.order_id)
        try:
            lock_existing_order_money()
            execution = execution_for_order(order, lock=True)
            if not execution:
                return None
            if not report_allowed(order, report):
                return ('REVIEW', None)
            from django.conf import settings
            from .negotiation_followup_accounting import marked_followup_id
            followup_id = marked_followup_id(order)
            if followup_id is not None:
                from .models import NegotiationFollowupLink
                from .ordinary_addon_followup_settlement import is_followup, _load_locked, _verify_person
                link = NegotiationFollowupLink.objects.get(pk=followup_id, order=order, execution=execution)
                if is_followup(link):
                    link, settlement, economics, fact = _load_locked(order, link, require_funded=False)
                    if report.provider_account_id == fact['account_id']:
                        person = _verify_person(order, link, settlement, economics, fact)
                    else:
                        person = settlement.persons.filter(report_id=report.pk).first()
                    return ('SETTLED', person.settled_at) if person else ('WAITING', None)
            from .models import OrderOrdinaryRefundAddonSettlementEvidence
            from .points_checkout import ordinary_refund_production_order
            if (((ordinary_refund_production_order(order) or _ordinary_addon_eligible(order)) or getattr(settings, 'ORDINARY_REFUNDED_ADDON_PERSON_POSTING_INTERNAL_TESTING', False))
                    and OrderOrdinaryRefundAddonSettlementEvidence.objects.filter(settlement__order=order).exists()):
                from .ordinary_refunded_addon_settlement import verify_recorded_locked
                settlement, paid = verify_recorded_locked(order)
                person = next((row for row in paid if row.report_id == report.pk), None)
                return ('SETTLED', person.settled_at) if person else ('WAITING', None)
            if not isinstance(execution.unaffected_report_evidence, dict):
                raise SettlementError('未受影响陪玩的报单凭证异常')
            assignment = order.providers.select_for_update().filter(provider_id=report.provider_id,
                provider_account_id=report.provider_account_id).first()
            share = execution.shares.filter(account_id=report.provider_account_id).first()
            from .negotiation_followup_accounting import marked_followup_id
            followup_id = marked_followup_id(order)
            if followup_id is not None:
                from .models import NegotiationFollowupLink, NegotiationExecutionShare
                link = NegotiationFollowupLink.objects.select_related('previous', 'execution').get(
                    pk=followup_id, order=order, execution=execution)
                shares = list(NegotiationExecutionShare.objects.filter(
                    execution_id__in=[link.previous_id, link.execution_id], account_id=report.provider_account_id))
                if not assignment or len(shares) != 1 or shares[0].assignment_id != assignment.pk:
                    raise SettlementError('追加协商陪玩份额待核对')
                share = shares[0]
                if not assignment.settled_at:
                    if share.settled_at:
                        raise SettlementError('追加协商陪玩结算状态不一致')
                    return ('WAITING', None)
                current_report = ProviderReport.objects.select_for_update().get(pk=report.pk, order=order)
                owner = link.previous if share.execution_id == link.previous_id else link.execution
                _verify_settled_assignment(order, owner, assignment, share, current_report)
                return ('SETTLED', assignment.settled_at)
            if (not assignment or order.service_clock_version is None or order.service_aftersale_hours is None
                    or order.service_freeze_hours is None or not order.in_service_at
                    or execution.accepted_at < order.in_service_at
                    or execution.termination_processed_at < execution.accepted_at
                    or (not execution.zero_order_id and not order.refunded_at)
                    or (execution.completed_by_negotiation and order.completed_at != execution.accepted_at)):
                raise SettlementError('协商结算时间或参与人待核对')
            if not assignment.settled_at:
                if (share and share.settled_at) or (not share and
                        str(assignment.pk) in execution.unaffected_report_evidence):
                    raise SettlementError('协商陪玩结算状态不一致')
                return ('WAITING', None)
            if order.status != order.Status.COMPLETED or not order.completed_at:
                raise SettlementError('协商订单尚未完成')
            current_report = ProviderReport.objects.select_for_update().get(pk=report.pk, order=order)
            _verify_settled_assignment(order, execution, assignment, share, current_report)
            return ('SETTLED', assignment.settled_at)
        except (SettlementError, ValidationError, ValueError, WalletAddressingError):
            return ('REVIEW', None)


def settle_due_negotiated(order, execution, *, now=None, operator=None, operator_account=None, trace_id=None):
    """The caller holds the order; each affected person's clock starts at consent."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('协商收益结算必须在门店事务内执行')
    if order.status != order.Status.COMPLETED or not order.completed_at:
        return []
    from .negotiation_followup_accounting import marked_followup_id
    try:
        followup_id = marked_followup_id(order)
    except ValidationError as exc:
        raise SettlementError('追加协商标记待核对') from exc
    if followup_id is not None:
        from .models import NegotiationFollowupLink
        from .negotiation_followup_settlement import settle_followup_internal
        link = NegotiationFollowupLink.objects.filter(pk=followup_id, order=order, execution=execution).first()
        if not link:
            raise SettlementError('追加协商凭证缺失')
        return settle_followup_internal(order, link, now=now, trace_id=trace_id)
    from .points_checkout import ordinary_refund_production_order
    if ordinary_refund_production_order(order) or _ordinary_addon_eligible(order):
        # All ordinary funded refunds share the same reservation and posting
        # path, including gift/compensation shortfalls and rounding proceeds.
        from .ordinary_refunded_addon_settlement import settle_due_locked
        return settle_due_locked(order, trace_id=trace_id)
    lock_order_money()
    from .precise_discount_funding import SHORTFALL_KEY, prelock_receipts, recorded, verified_capacity_locked
    prelock_receipts(order)
    execution = NegotiationExecution.objects.select_for_update().get(pk=execution.pk)
    is_zero = execution.zero_order_id is not None
    try:
        if is_zero:
            from .negotiation_zero import verify_zero_execution, verify_zero_termination
            affected = verify_zero_execution(execution)
            verify_zero_termination(execution)
        else:
            affected = verify_execution(execution)
            from .negotiation_termination import verify_termination_evidence
            verify_termination_evidence(execution)
    except (ValidationError, ValueError) as exc:
        raise SettlementError('协商终止凭证待核对' if is_zero else '协商退款凭证待核对') from exc
    receipt_order_id = execution.zero_order_id if is_zero else execution.refund.order_id
    if (not execution.termination_processed_at or receipt_order_id != order.pk
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL or order.service_clock_version is None
            or order.service_aftersale_hours is None or order.service_freeze_hours is None
            or order.service_deposit_percent is None or not 0 <= order.service_deposit_percent <= 100):
        raise SettlementError('协商终止或订单时限快照待核对')
    refund_amount = 0 if is_zero else execution.refund.amount
    recovered_amount = 0 if is_zero else execution.refund.recovered_amount
    from .referral import original as original_commission, after_refund
    if order.inviter_commission != original_commission(order):
        raise SettlementError('主单推荐佣金快照待核对')
    net_inviter_commission = after_refund(order, refund_amount,
        retained=order.provider_income - refund_amount - execution.rounding_to_store_units)
    net_store_income = order.shop_income + order.inviter_commission - net_inviter_commission
    burden_units = terms_unit(execution.proposal.precise_basis)
    from .legacy_negotiation_wallet import requires_proof as requires_cutover_proof
    wallet_units = (COIN_HUNDREDTHS if not is_zero and requires_cutover_proof(
        execution.refund, execution=execution) else burden_units)
    if burden_units == COIN_HUNDREDTHS:
        net_store_income = exact_terms(execution.proposal.precise_basis)['shop_income']
    expected_status = (order.PaymentStatus.PAID if is_zero else order.PaymentStatus.REFUNDED
                       if refund_amount == order.amount else order.PaymentStatus.PARTIALLY_REFUNDED)
    if (order.payment_status != expected_status or (not is_zero and not order.refunded_at)
            or (is_zero and order.refunded_at is not None) or not order.in_service_at
            or execution.accepted_at < order.in_service_at
            or execution.termination_processed_at < execution.accepted_at
            or (execution.completed_by_negotiation and order.completed_at != execution.accepted_at)):
        raise SettlementError('协商退款状态或时间凭证待核对')
    precise = execution.proposal.precise_basis is not None
    card_return = execution.store_card_return_id is not None
    if order.refund_records.count() != (0 if is_zero else 1) or (
            order.funding_terms is None and not (precise or card_return)):
        raise SettlementError('协商退款后的历史付款或追加退款待核对')
    if not (precise or card_return):
        require_principal_funding_locked(order)
    if OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists():
        raise SettlementError('协商退款后的转单收益待核对')
    rows = list(order.providers.select_for_update().order_by('pk'))
    allocations = execution.zero_allocation if is_zero else execution.refund.negotiated_allocation
    if (len(rows) != len(allocations) or [row.pk for row in rows] != [item.get('share_id') for item in allocations]
            or any(not row.provider_id or not row.provider_account_id for row in rows)
            or not ordinary_income_matches(order, rows)):
        raise SettlementError('协商订单陪玩份额待核对')
    assert_order_conserved(order.amount, [row.provider_income for row in rows], order.inviter_commission, order.shop_income)
    by_account = {row.account_id: row for row in affected}
    if not isinstance(execution.unaffected_report_evidence, dict):
        raise SettlementError('未受影响陪玩的报单凭证异常')
    unaffected_keys = {str(row.pk) for row in rows if row.provider_account_id not in by_account}
    if set(execution.unaffected_report_evidence) - unaffected_keys:
        raise SettlementError('未受影响陪玩的报单凭证异常')
    from .precise_team_negotiation import original_income, required_team_funding, team_rebalances_funding
    basis = execution.proposal.precise_basis
    team = (basis or {}).get('team')
    retained = team.get('retained_addon') if team else None
    addons = ()
    if retained:
        from .precise_team_retained_addon import posting_line, retained_parts

        addons = tuple(posting_line(order, terms) for terms in retained_parts(retained))
    unaffected_income = sum(original_income(basis, row) for row in rows if row.provider_account_id not in by_account)
    if not team:
        unaffected_income = convert_coin_units(unaffected_income, LEGACY_COIN_UNITS, burden_units)
    net_funding = convert_coin_units(order.amount - refund_amount, LEGACY_COIN_UNITS, burden_units)
    selected_principal = (execution.proposal.precise_basis or {}).get('selected_principal')
    if selected_principal and selected_principal['version'] in (2, 4):
        net_funding = max(0, selected_principal['principal_hundredths'] - convert_coin_units(
            refund_amount, LEGACY_COIN_UNITS, burden_units))
    clock = None
    if burden_units == COIN_HUNDREDTHS:
        from wallet.settlement_clocks import require_clock
        clock = require_clock()
    from .precise_discount_funding_release import negotiated_release
    staff_agreement = execution if ((basis or {}).get('staff_grab') or required_team_funding(basis)
                                    or team_rebalances_funding(basis)) else None
    if (recorded(order) or staff_agreement) and negotiated_release(order):
        if selected_principal and selected_principal['version'] == 4:
            net_funding += execution.proposal.precise_basis['partial_refund']['required_after_refund']
    elif recorded(order) or (staff_agreement and basis.get('partial_refund')):
        from .points_funding_plan import PointsFundingPlanError
        discount = (execution.proposal.precise_basis or {}).get('ordinary_discount') or {}
        if not clock or (not staff_agreement and discount.get(SHORTFALL_KEY) != order.funding_terms[SHORTFALL_KEY]):
            raise SettlementError('协商退款缺少原百分位补资凭证')
        try:
            cutoff = order.settled_at if staff_agreement and order.settled_at else clock.at
            funding = verified_capacity_locked(order, cutoff=cutoff, staff_agreement=staff_agreement)
        except (PointsFundingPlanError, ValidationError) as exc:
            raise SettlementError('协商退款后的门店补资待核对') from exc
        if not funding.fully_funded:
            return []
        net_funding += funding.allocated
    if (sum(row.retained_income for row in affected) + net_store_income + unaffected_income + convert_coin_units(
            net_inviter_commission + execution.rounding_to_store_units,
            LEGACY_COIN_UNITS, burden_units) != net_funding + recovered_amount):
        raise SettlementError('协商退款后的收益不守恒')
    open_cases = list(order.aftersales.filter(status='OPEN'))
    reports = {row.provider_account_id: row for row in order.provider_reports.select_for_update().filter(
        provider_account_id__in=[row.provider_account_id for row in rows])}
    posting_clock = clock if team or staff_agreement or (basis or {}).get('ordinary_discount') else None
    if card_return:
        from wallet.settlement_clocks import require_clock
        from wallet.store_card_payment import lock_existing_order_card
        from .service_settlement import verify_legacy_service_reports

        card_clock = require_clock()
        if not execution.finalized_at:
            try:
                lock_existing_order_card(order)
            except ValueError as exc:
                raise SettlementError(str(exc)) from exc
        verify_legacy_service_reports(order, card_clock, require_approved=True)
        now = card_clock.at
    else:
        now = clock.at if clock else now or timezone.now()
    if now < order.completed_at:
        return []
    from .services import _credit_wallet, finish_provider_settlement
    settled_users, settled_accounts = [], []
    for assignment in rows:
        account_id, user_id = assignment.provider_account_id, assignment.provider_id
        if LegacyAccountMap.objects.filter(account_id=account_id, legacy_user_id=user_id).count() != 1:
            raise SettlementError('陪玩结算身份待核对')
        share = by_account.get(account_id)
        amount = share.retained_income if share else original_income(basis, assignment)
        if assignment.settled_at:
            _verify_settled_assignment(order, execution, assignment, share, reports.get(account_id))
            continue
        if share and share.settled_at:
            raise SettlementError('协商陪玩结算状态不一致')
        if not share and str(assignment.pk) in execution.unaffected_report_evidence:
            raise SettlementError('未受影响陪玩的结算状态不一致')
        start = negotiated_aftersale_start(order, execution, assignment, share)
        report = reports.get(account_id)
        if settlement_wait_reason(order, report, account_id=account_id, open_cases=open_cases, now=now,
                deadline=start + timedelta(hours=order.service_aftersale_hours)):
            continue
        if assignment_report_error(order, report, assignment, now):
            raise SettlementError('陪玩报单或原收益凭证待核对')
        if clock:
            from .precise_negotiation import verify_precise_refund_report
            verify_precise_refund_report(order, assignment, report, clock)
        if order.transactions.filter(tx_type='INCOME', status='SUCCESS', wallet__account_id=account_id,
                                     remark=f'订单收入：{order.order_no}').exists():
            raise SettlementError('陪玩已有未关联的收益流水')
        profile = EscortProfile.objects.select_for_update().filter(account_id=account_id, user_id=user_id).first()
        if not profile:
            raise SettlementError('陪玩资料与收益归属不一致')
        if amount and wallet_units == COIN_HUNDREDTHS:
            from wallet.deposit_amounts import precise_cash_deposit_ready
            wallet = get_wallet(account_id=account_id, user_id=user_id, for_update=True,
                                create=False, bind_missing=False)
            if (not precise_cash_deposit_ready(profile) or not wallet or not wallet.is_active
                    or (wallet.account_id, wallet.user_id, wallet.coin_units_per_coin) != (account_id, user_id, wallet_units)
                    or assignment.provider_business_cycle != assignment.provider_account.business_cycle):
                raise SettlementError('陪玩百分位收益、押金或钱包归属待核对')
        income = post_negotiated_income(order, assignment, profile, convert_coin_units(amount, burden_units, wallet_units),
                                        wallet_units, now, posting_clock, trace_id)
        if team:
            from wallet.settlement_clocks import record
            seat = next(seat for seat in team['seats'] if seat['assignment_id'] == assignment.pk)
            record(order, 'PRECISE_SHARE', seat['share_id'], 'PERSON', clock)
        if share:
            share.settled_at = now; share.income_transaction = income
            share.settled_report = report; share.report_submitted_at = report.submitted_at
            share.save(update_fields=['settled_at', 'income_transaction', 'settled_report', 'report_submitted_at'])
            if not income:
                from wallet.refund_recovery_order import close_for_zero_negotiated
                close_for_zero_negotiated(profile, share)
        else:
            execution.unaffected_report_evidence = {**execution.unaffected_report_evidence,
                str(assignment.pk): {'report_id': report.pk, 'submitted_at': report.submitted_at.isoformat(),
                                     'settled_at': now.isoformat(), 'income_transaction_id': income.pk if income else None}}
            execution.save(update_fields=['unaffected_report_evidence'])
            if not amount:
                from wallet.refund_recovery_order import close_for_zero_unaffected
                close_for_zero_unaffected(profile, assignment, execution, report)
        if addons and account_id == addons[0].payment.intent.provider_id:
            from .platform_service_fee import record_team_addon_fee
            from .precise_addon import post_addon

            for addon in addons:
                addon_row = post_addon(order, order.precise_settlement, addon, report, trace_id, share=assignment,
                                       settled_at=now, multiple=len(addons) > 1, posting_clock=clock)
                record_team_addon_fee(order, addon_row)
        settled_users.append(user_id); settled_accounts.append(account_id)
    if settled_users:
        finish_provider_settlement(order, settled_users, settled_accounts)
    if not open_cases and all(row.settled_at for row in rows):
        wallet_store_income = convert_coin_units(net_store_income, burden_units, wallet_units)
        rounding_income = convert_coin_units(execution.rounding_to_store_units, LEGACY_COIN_UNITS, wallet_units)
        if execution.finalized_at or order.settled_at:
            if execution.finalized_at != order.settled_at:
                raise SettlementError('协商订单最终结算状态不一致')
            _check_credit(execution.shop_transaction, order=order, amount=wallet_store_income,
                          kind='SHOP_INCOME', platform=True, units=wallet_units)
            _check_credit(execution.rounding_transaction, order=order, amount=rounding_income,
                          kind='SHOP_INCOME', platform=True, units=wallet_units)
            _check_credit(execution.inviter_transaction, order=order, amount=net_inviter_commission,
                          account_id=order.inviter_account_id, user_id=order.inviter_id)
        else:
            store_or_referral = order.transactions.filter(
                Q(tx_type='SHOP_INCOME') | Q(tx_type='INCOME', remark=f'推荐分佣：{order.order_no}'),
                status='SUCCESS', reversal_of__isnull=True)
            if addons:
                from .models import OrderAddonSettlement

                addon_shop = OrderAddonSettlement.objects.filter(payment_id__in=[line.payment.pk for line in addons],
                    shop_income_transaction__isnull=False).values('shop_income_transaction_id')
                store_or_referral = store_or_referral.exclude(pk__in=addon_shop)
            if store_or_referral.exists():
                raise SettlementError('门店或推荐收益已有未关联流水')
            if net_inviter_commission and not (order.inviter_id or order.inviter_account_id):
                raise SettlementError('推荐收益身份待核对')
            execution.inviter_transaction = _credit_wallet(order=order, amount=net_inviter_commission, tx_type='INCOME',
                remark=f'推荐分佣：{order.order_no}', event='order.settle.inviter', trace_id=trace_id,
                account_id=order.inviter_account_id, user_id=order.inviter_id)
            if execution.inviter_transaction and execution.inviter_transaction.wallet.account_id:
                from club_accounts.models import ClubAccount
                if ClubAccount.objects.filter(pk=execution.inviter_transaction.wallet.account_id,
                        account_type=ClubAccount.AccountType.BOSS).exists():
                    from engagement.models import PointFundingLot
                    PointFundingLot.objects.create(account_id=execution.inviter_transaction.wallet.account_id,
                        source_key=f'negotiation-referral:{execution.pk}', kind=PointFundingLot.Kind.PREPAID,
                        remaining=net_inviter_commission)
            execution.shop_transaction = _credit_wallet(order=order, amount=wallet_store_income,
                tx_type='SHOP_INCOME', remark=f'平台收入：{order.order_no}', event='order.settle.platform',
                trace_id=trace_id, platform=True, coin_units_per_coin=wallet_units, posting_clock=posting_clock)
            execution.rounding_transaction = _credit_wallet(order=order, amount=rounding_income,
                tx_type='SHOP_INCOME', remark=f'退款取整差额：{order.order_no}', event='order.settle.rounding',
                trace_id=trace_id, platform=True, coin_units_per_coin=wallet_units, posting_clock=posting_clock)
            execution.finalized_at = now
            execution.save(update_fields=['inviter_transaction', 'shop_transaction', 'rounding_transaction', 'finalized_at'])
            order.settled_at = now; order.save(update_fields=['settled_at'])
            if card_return:
                from .platform_service_fee_card import record_card_fee
                record_card_fee(order)
            if clock:
                from wallet.settlement_clocks import record
                from .precise_negotiation import verify_refund
                record(order, 'PRECISE_REFUND', execution.pk, 'FINALIZE', clock)
                execution.refund.order = order
                try:
                    verify_refund(execution)
                except ValidationError as exc:
                    raise SettlementError('百分位协商结算凭证待核对') from exc
                if settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
                    from .platform_service_fee import record_at_settlement
                    record_at_settlement(order, order.precise_settlement.payment, clock.at,
                                         prior_refunds=(execution.refund,))
    return settled_users


def verify_finalized(order, execution):
    """Recheck all paid evidence before granting downstream consumption benefits."""
    execution.refresh_from_db(fields=['finalized_at'])
    if (not order.settled_at or execution.finalized_at != order.settled_at
            or not order.providers.exists() or order.providers.filter(settled_at__isnull=True).exists()):
        raise SettlementError('协商订单最终结算凭证不完整')
    from .legacy_negotiation_wallet import requires_proof as requires_cutover_proof, verify_finalized_credits
    if execution.refund_id and requires_cutover_proof(execution.refund, execution=execution):
        from .negotiation_termination import verify_termination_evidence
        shares = verify_execution(execution)
        verify_termination_evidence(execution)
        verify_finalized_credits(order, execution, shares[0])
        return
    from django.conf import settings
    from .models import NegotiationFollowupLink
    from .ordinary_addon_followup_settlement import is_followup
    link = NegotiationFollowupLink.objects.filter(order=order, execution=execution).first()
    if link and is_followup(link):
        from .ordinary_followup_capability import stage_enabled
        if not stage_enabled('ORDINARY_ADDON_FOLLOWUP_SETTLEMENT_INTERNAL_TESTING'):
            raise SettlementError('带加购的追加售后结算尚未开放')
        from .ordinary_addon_followup_settlement import verify_finalized_locked
        verify_finalized_locked(order, link)
        return
    from .models import OrderOrdinaryRefundAddonSettlementEvidence
    from .points_checkout import ordinary_refund_production_order
    if (((ordinary_refund_production_order(order) or _ordinary_addon_eligible(order)) or getattr(settings, 'ORDINARY_REFUNDED_ADDON_FINALIZE_INTERNAL_TESTING', False))
            and OrderOrdinaryRefundAddonSettlementEvidence.objects.filter(settlement__order_id=order.pk).exists()):
        from .ordinary_refunded_addon_settlement import verify_recorded_locked
        settlement, _ = verify_recorded_locked(order)
        if settlement.finalized_at != order.settled_at:
            raise SettlementError('协商订单最终结算凭证不完整')
        return
    if settle_due_negotiated(order, execution):
        raise SettlementError('协商订单最终结算凭证不完整')
