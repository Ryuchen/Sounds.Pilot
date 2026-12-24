"""Original seats and actual postings for scoped refunds on native two-person orders."""
from datetime import timedelta

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import OrderPlatformSubsidy, OrderPrestartHandoff, OrderStatusLog, OrderWorkStint
from .precise_settlement import _ordinary_service, verify_plan
from .settlement import SettlementError, compute_provider_income


BOTH_SEATS_REFUND_VERSION = 'precise_team_both_seats_refund_version'


def covers_both_seats(basis):
    team = basis.get('team') if isinstance(basis, dict) else None
    return isinstance(team, dict) and team.get('version') == 3


def staff_team_basis(basis):
    team = basis.get('team') if isinstance(basis, dict) else None
    return isinstance(team, dict) and isinstance(team.get('staff_grab'), dict)


def staff_prior_paid_team(basis):
    return staff_team_basis(basis) and basis['team'].get('version') == 4


def previous_paid_seat(basis):
    return ((basis or {}).get('team') or {}).get('previous_paid')


def required_team_funding(basis):
    if not staff_team_basis(basis):
        return 0
    original = basis['team']['staff_grab'].get('shortfall', 0)
    terms = basis.get('partial_refund')
    required = terms.get('required_after_refund', original) if isinstance(terms, dict) else None
    if type(original) is not int or type(required) is not int or not 0 <= required <= original:
        raise ValidationError('客服双陪的原补资缺口待核对')
    return required


def team_rebalances_funding(basis):
    return (staff_team_basis(basis) and isinstance(basis.get('partial_refund'), dict)
            and 'required_after_refund' in basis['partial_refund'])


def verify_team_funding_posted(order, latest):
    basis = latest.proposal.precise_basis
    if staff_team_basis(basis):
        from .precise_discount_funding_release import verify_staff_retained_for_read
        from .precise_team_funding_release import verified_released

        releases = verified_released(latest)
        if (staff_prior_paid_team(basis) or previous_paid_seat(basis)) and not latest.termination_processed_at:
            # The agreement already proves the original allocation at the
            # paid seat's PERSON clock. The new release has not posted yet.
            return
        first_payout = order.providers.filter(settled_at__isnull=False).order_by('settled_at').values_list(
            'settled_at', flat=True).first()
        if first_payout and (required_team_funding(basis) or team_rebalances_funding(basis)):
            verify_staff_retained_for_read(order, latest, cutoff=first_payout, releases=releases)


def _previous_payout(order, previous, case, account_id, *, before, verify_usage):
    """Bind a payout made under the first refund while the second case was open."""
    from wallet.settlement_clocks import receipt
    from .models import OrderPreciseFundingRelease
    from .negotiation_settlement import _verify_settled_assignment
    from .precise_discount_funding_release import verify_original_allocations_for_read
    from .precise_team_funding_release import verified_released

    basis = previous.proposal.precise_basis
    shares = list(previous.shares.select_related('assignment', 'income_transaction__wallet', 'settled_report')[:2])
    if len(shares) != 1:
        raise ValidationError('双陪首轮实际到账凭证待核对')
    share = shares[0]
    assignment, credit, report = share.assignment, share.income_transaction, share.settled_report
    if not assignment.settled_at or assignment.settled_at >= before:
        return None
    paid_at = assignment.settled_at
    if (not staff_team_basis(basis) or basis['team']['version'] != 1 or not case or not credit or not report
            or assignment.order_id != order.pk or share.account_id != basis['scope']
            or share.coin_units_per_coin != COIN_HUNDREDTHS or not share.retained_income
            or share.retained_income != basis['partial_refund']['retained_income']
            or not previous.termination_processed_at or not case.created_at or not order.completed_at
            or not previous.termination_processed_at < case.created_at <= order.completed_at <= paid_at
            or not previous.customer_transaction_id or not previous.customer_transaction_id < credit.pk
            or not report.audited_at or not report.submitted_at
            or not report.submitted_at <= report.audited_at <= paid_at or credit.created_at != paid_at
            or OrderPreciseFundingRelease.objects.filter(refund_id=previous.refund_id, created_at__gt=paid_at).exists()):
        raise ValidationError('双陪首轮实际到账凭证待核对')
    _verify_staff_opening(case, {'case_request_id': case.client_request_id,
                                'case_opened_at': case.created_at.isoformat()}, account_id)
    try:
        _verify_settled_assignment(order, previous, assignment, share, report)
    except SettlementError as exc:
        raise ValidationError('双陪首轮实际到账凭证待核对') from exc
    clock = receipt(order, 'PRECISE_SHARE', basis['share_id'], 'PERSON')
    releases = verified_released(previous)
    allocations = list(order.service_funding_allocations.select_related('receipt').order_by('pk'))
    if (not clock or [[row.pk, row.amount] for row in allocations] != basis['team']['staff_grab'].get('reserved', [])
            or sum(row.amount for row in allocations) - sum(releases.values()) != required_team_funding(basis)):
        raise ValidationError('双陪首轮到账前的原补资待核对')
    verify_original_allocations_for_read(order, allocations, cutoff=paid_at, verify_usage=verify_usage)
    return {'assignment_id': assignment.pk, 'share_id': share.pk, 'account_id': share.account_id,
            'cycle': assignment.provider_business_cycle, 'settled_at': paid_at.isoformat(),
            'income_transaction_id': credit.pk, 'retained': share.retained_income,
            'report_id': report.pk, 'clock_id': clock.pk,
            'funding': [[row.pk, row.receipt_id, row.amount, releases.get(row.pk, 0)] for row in allocations]}


def requires_both_seats_refund_proof(refund, *, funds=None):
    effects = refund.benefit_effects
    if isinstance(effects, dict) and BOTH_SEATS_REFUND_VERSION in effects:
        return True
    if funds is not None and getattr(refund, 'negotiation_execution', None) is None:
        return False
    return type(refund).objects.filter(pk=refund.pk,
        negotiation_execution__proposal__precise_basis__team__version=3).exists()


def _natural_completion(order, case, work, *, before):
    if (not case or case.order_id != order.pk or case.account_id != order.customer_account_id
            or not case.client_request_id or case.addon_payment_id or not order.completed_at
            or not order.in_service_at <= case.created_at <= order.completed_at < before
            or any(stint.released_at or not stint.completed_at
                   or not stint.started_at <= stint.completed_at <= order.completed_at for stint in work)):
        raise ValidationError('双陪自然完工与原售后开案待核对')
    logs = list(order.status_logs.filter(action=OrderStatusLog.Action.COMPLETE, from_status=order.Status.IN_SERVICE,
        to_status=order.Status.COMPLETED, operator_account_id__in=[row.account_id for row in work],
        created_at__gte=order.completed_at, created_at__lt=before).values_list('pk', flat=True)[:2])
    if len(logs) != 1:
        raise ValidationError('双陪原自然完工流水待核对')
    return {'case_id': case.pk, 'case_request_id': case.client_request_id, 'case_opened_at': case.created_at.isoformat(),
            'completed_at': order.completed_at.isoformat(), 'completion_log_id': logs[0],
            'stints': [[row.pk, row.completed_at.isoformat()] for row in work]}


def _staff_followup_completion(order, case, stint, *, before):
    completion = _natural_completion(order, case, [stint], before=before)
    _verify_staff_opening(case, completion, stint.account_id)
    return completion


def _verify_staff_opening(case, completion, account_id):
    openings = [entry for entry in case.history if isinstance(entry, dict) and entry.get('status') == 'OPEN'
                and entry.get('client_request_id') == completion['case_request_id']] if isinstance(case.history, list) else []
    if (len(openings) != 1 or openings[0].get('created_at') != completion['case_opened_at']
            or openings[0].get('affected_provider_account_ids') != [account_id]
            or openings[0].get('addon_payment_id') is not None):
        raise ValidationError('客服双陪的原开案记录待核对')


def _prior_paid_evidence(order, plan, assignment, share, seat, work, scope, *, refund, before, staff):
    from club_accounts.models import LegacyAccountMap
    from wallet.models import PreciseEarningsDeposit, ProviderReport
    from wallet.settlement_clocks import receipt

    case = (refund.negotiation_execution.proposal.case if refund else order.aftersales.filter(status='OPEN').first())
    completion = _natural_completion(order, case, work, before=before)
    if staff:
        _verify_staff_opening(case, completion, scope[0])
    report = ProviderReport.objects.filter(order=order, provider_id=assignment.provider_id,
                                           provider_account_id=assignment.provider_account_id).first()
    income = share.income_transaction
    paid_clock = receipt(order, 'PRECISE_SHARE', share.pk, 'PERSON')
    if (case.affected_provider_account_ids != list(scope) or assignment.provider_account_id in scope
            or not share.posted_at or share.posted_at != assignment.settled_at or share.posted_at >= before
            or not income or income.created_at >= before or income.pk <= plan.payment_id
            or share.current_income != share.provider_income or share.zero_completion_refund_id or share.zero_addon_refund_id
            or PreciseEarningsDeposit.objects.filter(income_transaction=income).exists()
            or receipt(order, 'PRECISE_ORDER', plan.pk, 'FINALIZE')
            or not paid_clock or not LegacyAccountMap.objects.filter(
                account_id=assignment.provider_account_id, legacy_user_id=assignment.provider_id).exists()
            or not report or not report.submitted_at or not report.audited_at
            or order.service_aftersale_hours is None or order.service_freeze_hours is None
            or not report.submitted_at <= report.audited_at <= share.posted_at
            or share.posted_at < max(order.completed_at + timedelta(hours=order.service_aftersale_hours),
                                     report.submitted_at + timedelta(hours=order.service_freeze_hours))):
        raise ValidationError('双陪未受影响席位的原到账待核对')
    original = {'report_id': report.pk, 'submitted_at': report.submitted_at.isoformat(),
                'settled_at': share.posted_at.isoformat(), 'income_transaction_id': income.pk,
                'audited_at': report.audited_at.isoformat(), 'auditor_id': report.auditor_id,
                'auditor_account_id': report.auditor_account_id, 'clock_id': paid_clock.pk}
    evidence = {str(assignment.pk): original}
    try:
        verify_person_credit(order, assignment, report, income, share.provider_income, {'seats': [seat], 'prior_paid': evidence})
    except SettlementError as exc:
        raise ValidationError('双陪未受影响席位的原到账待核对') from exc
    return completion, evidence


def basis_for(order, plan, assignments, scope, *, refund, requested, lock, previous=None, returned_total=None,
              proposal_at=None, case=None, verify_usage=True):
    from wallet.settlement_clocks import receipt
    from .staff_grab_funding import marked, team_agreement_basis, verified_shortfall

    if refund and not isinstance(refund.benefit_effects, dict):
        raise ValidationError('双陪原退款凭证待核对')
    staff = marked(order)
    full = staff and len(scope) == 2 and requested == order.amount and previous is None
    prior_paid = (previous is None and len(scope) == 1 and order.status == order.Status.COMPLETED
                  and (not refund or bool(refund.benefit_effects.get('preexisting_completion_at'))))
    completed_followup = (staff and previous is not None and len(scope) == 1 and order.status == order.Status.COMPLETED
                          and (not refund or bool(refund.benefit_effects.get('preexisting_completion_at'))))
    paid_addon = order.addon_intents.filter(payment__isnull=False).exists()
    if (not _ordinary_service(order) or (order.funding_terms is not None and not staff) or not order.requires_boss_selection
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL
            or order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED)
            or not order.in_service_at or not order.business_cycle or len(scope) not in (1, 2) or len(assignments) != 2
            or not (0 < requested < order.amount or full) or not plan or plan.coin_units_per_coin != COIN_HUNDREDTHS
            or plan.discount_terms or plan.vip_discount_terms or plan.finalized_handoff_id
            or plan.finalized_at or plan.shop_transaction_id
            or hasattr(order, 'reservation') or order.room_required_snapshot
            or order.source_order_id
            or (paid_addon and (len(scope) != 1 or prior_paid or previous and not completed_followup
                or not previous and not refund and (order.status != order.Status.IN_SERVICE or order.refund_records.exists())))
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()
            or not staff and not order.status_logs.filter(action=OrderStatusLog.Action.ASSIGN,
                operator_account_id=order.customer_account_id, from_status=order.Status.PENDING,
                to_status=order.Status.GRABBED, reason='老板指定陪玩').exists()):
        raise ValidationError('当前双陪百分位订单的原指定席位或资金待核对')
    previous_paid = (_previous_payout(order, previous, case, scope[0], before=proposal_at or timezone.now(),
                                      verify_usage=verify_usage) if completed_followup else None)
    if not refund:
        if (order.settled_at or order.consumption_confirmed_at or (not prior_paid and (
                (order.status != order.Status.IN_SERVICE and not completed_followup)
                or any(row.settled_at and (not previous_paid or row.pk != previous_paid['assignment_id'])
                       for row in assignments)))):
            raise ValidationError('双陪首次部分退款须核对未结算的原席位')
        if previous is None:
            try:
                verify_plan(order, plan, assignments)
            except SettlementError as exc:
                raise ValidationError('双陪原百分位分账待核对') from exc
    payment = plan.payment
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    if (plan.paid_amount != paid or payment.pk is None or payment.created_at > order.in_service_at
            or (payment.wallet.account_id, payment.wallet.user_id, payment.wallet.coin_units_per_coin)
                != (order.customer_account_id, order.customer_id, COIN_HUNDREDTHS)):
        raise ValidationError('双陪原付款及钱包待核对')
    returned = convert_coin_units(requested, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    if returned_total is None:
        returned_total = previous.refund.amount if previous else 0
    remaining = convert_coin_units(returned_total, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    principal = paid
    if staff:
        from engagement.models import PointLedger
        from engagement.selected_funding_precision import fingerprint_rows, verify_principal_for_negotiation

        if not refund and (order.funding_benefits_resolved_at
                           or PointLedger.objects.filter(event_key=f'order:{order.pk}:points').exists()):
            raise ValidationError('客服双陪须核对原本金分账')
        sources = verify_principal_for_negotiation(order, payment, returned=remaining, lock=lock, allow_mixed=True,
                                                   allow_nonprincipal_return=True)
        amounts = {kind: sum(row.amount for row in sources if row.kind == kind)
                   for kind in ('PREPAID', 'GIFT', 'COMPENSATION')}
        principal = amounts['PREPAID']
        if principal >= paid or returned + (remaining if not refund else 0) > paid:
            raise ValidationError('客服双陪须由原混合付款的剩余批次返还')
        source_basis = {'sources': fingerprint_rows(sources), 'selected_principal': {
            'version': 2, 'customer_business_cycle': order.business_cycle, 'principal_hundredths': principal,
            'gift_hundredths': amounts['GIFT'], 'compensation_hundredths': amounts['COMPENSATION'],
        }}
    else:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        sources = verified_sources(order, snapshot, lock=lock)
        if snapshot.coin_units_per_coin != COIN_HUNDREDTHS or not sources:
            raise ValidationError('双陪原本金来源待核对')
        for source in sources:
            expected = min(source.amount, remaining)
            if source.kind != 'PREPAID' or source.refunded_amount != expected:
                raise ValidationError('双陪退款原本金回款待核对')
            remaining -= expected
        if remaining:
            raise ValidationError('双陪退款超过原本金')
        source_basis = {'snapshot_id': snapshot.pk,
                        'sources': [[s.pk, s.allocation_id, s.allocation.lot_id, s.amount] for s in sources]}

    shares = list(plan.shares.select_related('income_transaction__wallet').order_by('assignment_id'))
    work = list(OrderWorkStint.objects.filter(order=order).order_by('account_id'))
    if (len(shares) != 2 or len(work) != 2 or {w.account_id for w in work} != {r.provider_account_id for r in assignments}
            or any(not w.started_at or w.started_at < payment.created_at or w.incoming_id for w in work)
            or max(w.started_at for w in work) > order.in_service_at
            or not refund and not (prior_paid or completed_followup)
               and any(w.completed_at or not previous and w.released_at for w in work)):
        raise ValidationError('双陪原履约或分账席位待核对')
    started = {w.account_id: w.started_at.isoformat() for w in work}
    seats = []
    prior = {}
    paid_share = None
    for assignment, share in zip(assignments, shares, strict=True):
        base = convert_coin_units(assignment.settlement_base, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        old_seat = prior_paid and assignment.provider_account_id not in scope
        previous_seat = previous_paid and assignment.pk == previous_paid['assignment_id']
        if (share.assignment_id != assignment.pk or not old_seat and (share.posted_at or share.income_transaction_id
                                                     or not refund and assignment.settled_at and not previous_seat)
                or prior_paid and not old_seat and not assignment.settled_at
                   and receipt(order, 'PRECISE_SHARE', share.pk, 'PERSON')
                or share.version != 0 or share.handoff_id or share.transfer_event_id
                or assignment.commission_type != 'PERCENT' or share.commission_type != 'PERCENT'
                or assignment.commission_fixed or share.commission_fixed or share.fixed_rule
                or not 0 <= share.commission_rate < 100 or share.commission_rate != assignment.commission_rate
                or not assignment.provider_business_cycle or not assignment.provider_account_id or not assignment.provider_id
                or (share.provider_account_id, share.provider_id, share.provider_business_cycle)
                   != (assignment.provider_account_id, assignment.provider_id, assignment.provider_business_cycle)
                or share.settlement_base != base or base * 2 != paid
                or assignment.provider_income != compute_provider_income(assignment.settlement_base, 'PERCENT',
                                                                        share.commission_rate, 0)
                or share.provider_income != compute_provider_income(base, 'PERCENT', share.commission_rate, 0)):
            raise ValidationError('双陪原陪玩及比例抽成凭证待核对')
        seat = {'assignment_id': assignment.pk, 'share_id': share.pk, 'account_id': share.provider_account_id,
                      'user_id': share.provider_id, 'cycle': share.provider_business_cycle, 'base': base,
                      'income': share.provider_income, 'rate': share.commission_rate,
                      'started_at': started[share.provider_account_id]}
        seats.append(seat)
        if old_seat:
            completion, prior = _prior_paid_evidence(order, plan, assignment, share, seat, work, scope,
                                                     refund=refund, before=proposal_at or timezone.now(), staff=staff)
            paid_share = share
    staff_terms = {}
    shortfall = 0
    if staff:
        try:
            shortfall = verified_shortfall(order, plan, shares=shares, principal=principal)
        except SettlementError as exc:
            raise ValidationError('客服双陪的原补资证据待核对') from exc
        staff_terms['staff_grab'] = team_agreement_basis(order, plan, assignments, work, lock=lock)
        if shortfall:
            from .precise_discount_funding_release import verify_original_allocations_for_read

            details = staff_terms['staff_grab']
            details['shortfall'] = shortfall
            allocations = order.service_funding_allocations.select_related('receipt').order_by('pk')
            if refund:
                allocations = allocations.filter(created_at__lte=refund.created_at)
            rows = list(allocations)
            reserved = sum(row.amount for row in rows)
            if reserved > shortfall:
                raise ValidationError('客服双陪的原预留补资超过缺口')
            if prior_paid and reserved != shortfall:
                raise ValidationError('客服双陪先到账席缺少原足额补资')
            if paid_share and paid_share.income_transaction.created_at != paid_share.posted_at:
                raise ValidationError('客服双陪先到账席的原流水时间待核对')
            if rows:
                cutoff = paid_share.posted_at if paid_share else refund.created_at if refund else None
                verify_original_allocations_for_read(order, rows, cutoff=cutoff, verify_usage=verify_usage)
                details['reserved'] = [[row.pk, row.amount] for row in rows]
                if prior_paid:
                    details['prior_paid_funding'] = {'version': 1, 'allocations': [
                        [row.pk, row.receipt_id, row.amount] for row in rows]}
        elif order.service_funding_allocations.exists():
            raise ValidationError('客服双陪的零缺口与补资分配不一致')
    if (len({seat['account_id'] for seat in seats}) != 2
            or len({seat['user_id'] for seat in seats}) != 2
            or principal + shortfall != plan.shop_income + sum(seat['income'] for seat in seats)
            or not refund and (order.provider_account_id, order.provider_id) not in {
                (seat['account_id'], seat['user_id']) for seat in seats}):
        raise ValidationError('双陪退款须由所选席位的原待结收益全额承担')
    common = {'coin_units_per_coin': COIN_HUNDREDTHS, 'plan_id': plan.pk, 'payment_id': payment.pk,
              'wallet_id': payment.wallet_id, 'started_at': order.in_service_at.isoformat(), **source_basis}
    before_round = convert_coin_units(previous.refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if previous else 0
    promo_returned = max(0, before_round + returned - principal) if staff else 0
    revision = {}
    shop_income = plan.shop_income
    if promo_returned:
        revision['required_after_refund'] = max(0, shortfall - promo_returned)
        shop_income += max(0, promo_returned - shortfall)
    from .payment_policy import native_refund
    split = native_refund(order, plan, returned, scope, previous=previous)
    charges = {}
    if split:
        if principal != paid or shortfall:
            raise ValidationError('混合来源双陪须核对原补资')
        common['refund_split'] = split
        charges = {item['account_id']: item['provider_due'] for item in split['seats']}
        shop_income = split['shop_remaining']
    if len(scope) == 2:
        from .refund_math import provider_refund_burden

        if previous or set(scope) != {seat['account_id'] for seat in seats}:
            raise ValidationError('双陪共同退款须核对首次协商及两名原陪玩')
        burden = None if split else provider_refund_burden(refund_equivalent_units=requested,
            original_price_weights={seat['assignment_id']: seat['base'] for seat in seats})
        provider_terms = []
        for seat in sorted(seats, key=lambda row: row['account_id']):
            charge = (charges[seat['account_id']] if split else convert_coin_units(
                burden.amounts[seat['assignment_id']], LEGACY_COIN_UNITS, COIN_HUNDREDTHS))
            if not staff and charge > seat['income']:
                raise ValidationError('双陪退款须由两席各自的原待结收益承担')
            provider_terms.append({'account_id': seat['account_id'], 'original_income_units': seat['income'],
                'retained_units': max(0, seat['income'] - charge),
                'additional_units': max(0, charge - seat['income']), 'burden_units': charge})
        provider_income = sum(seat['income'] for seat in seats)
        return {**common, 'scope': list(scope),
            'team': {'version': 3, 'seats': seats, 'customer_business_cycle': order.business_cycle,
                'provider_terms': provider_terms, 'rounding_to_store_units': 0 if split else burden.rounding_to_store_units, **staff_terms},
            'partial_refund': {'provider_income': provider_income, 'shop_income': shop_income,
                'retained_income': sum(row['retained_units'] for row in provider_terms),
                'refund_hundredths': returned, **revision}}
    affected = next((seat for seat in seats if seat['account_id'] == scope[0]), None)
    due = charges.get(scope[0], returned)
    if not affected or (not staff or prior_paid) and due > affected['income']:
        raise ValidationError('双陪退款须由所选席位的原待结收益全额承担')
    if staff:
        source_basis['selected_principal']['provider_business_cycle'] = affected['cycle']
    team = {'version': 1, 'seats': seats, 'customer_business_cycle': order.business_cycle,
            'provider_business_cycle': affected['cycle'], **staff_terms}
    if paid_addon:
        from .precise_team_retained_addon import original_terms, retained_parts, staff_order

        if staff and (not staff_order(order, plan) or returned >= affected['income'] or previous_paid
                      or before_round + returned >= paid or not 0 < promo_returned < shortfall):
            raise ValidationError('客服双陪保留加购时须核对本席剩余收益及本轮可释放的部分补资')
        excluded = previous.proposal.precise_basis['scope'] if previous else affected['account_id']
        retained = original_terms(order, plan, excluded, before=proposal_at or timezone.now(), lock=lock, staff=staff)
        if previous and (retained != previous.proposal.precise_basis['team'].get('retained_addon')
                         or any(part['provider_id'] != affected['account_id'] for part in retained_parts(retained))):
            raise ValidationError('第二轮须核对同一原加购及负责席位')
        team['retained_addon'] = retained
    if prior_paid:
        if not prior:
            raise ValidationError('双陪未受影响席位缺少原到账')
        team.update(version=4, prior_paid=prior, natural_completion=completion)
    if previous:
        cumulative = previous.refund.amount + requested
        if (previous.proposal.affected_accounts == list(scope) or cumulative > order.amount
                or (cumulative == order.amount and not staff)):
            raise ValidationError('双陪第二次协商须核对原终止席位及剩余可退额')
        team.update(version=2, previous=round_facts(previous))
        if completed_followup:
            remaining_stint = next(row for row in work if row.account_id == scope[0])
            team['natural_completion'] = _staff_followup_completion(order, case, remaining_stint,
                before=proposal_at or timezone.now())
            if previous_paid:
                team['previous_paid'] = previous_paid
    return {**common, 'share_id': affected['share_id'], 'scope': scope[0],
            'team': team,
            'partial_refund': {'commission_rate': affected['rate'], 'provider_income': affected['income'],
                'shop_income': shop_income, 'retained_income': max(0, affected['income'] - due),
                'refund_hundredths': returned, **revision}}


def is_followup_order(order):
    from .staff_grab_funding import marked

    if order.required_provider_count != 2 or order.payment_status != order.PaymentStatus.PARTIALLY_REFUNDED:
        return False
    receipts = order.refund_records.filter(negotiation_execution__proposal__precise_basis__team__version=1)
    if marked(order):
        return receipts.filter(negotiation_execution__proposal__precise_basis__team__staff_grab__isnull=False).exists()
    return order.funding_terms is None and receipts.exclude(
        negotiation_execution__proposal__precise_basis__team__has_key='retained_addon').exists()


def previous_for_case(order, case):
    from .financial_lock import lock_existing_order_money
    from .negotiation_followup import followup_enabled
    from .negotiation_termination import continuing_team

    if (not followup_enabled() or not case or case.status != 'OPEN' or case.account_id != order.customer_account_id
            or not case.client_request_id or not case.created_at or case.created_at > timezone.now()
            or order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED) or order.settled_at):
        raise ValidationError('当前双陪追加协商不可使用，须核对原案和履约状态')
    lock_existing_order_money()
    previous = continuing_team(order, verify=True, allow_completed=True)
    active = list(order.providers.filter(released_at__isnull=True, settled_at__isnull=True)
                  .values_list('provider_account_id', flat=True))
    if (not previous or (previous.proposal.precise_basis or {}).get('team', {}).get('version') != 1
            or case.created_at <= previous.termination_processed_at or len(active) != 1
            or case.affected_provider_account_ids != active
            or order.status != order.Status.COMPLETED and order.providers.filter(settled_at__isnull=False).exists()):
        raise ValidationError('双陪第二次协商只能处理尚在履约的另一原席位')
    if order.status == order.Status.COMPLETED:
        if not staff_team_basis(previous.proposal.precise_basis):
            raise ValidationError('当前双陪追加协商不可使用，须核对原案和履约状态')
        stint = OrderWorkStint.objects.filter(order=order, account_id=active[0]).first()
        if not stint:
            raise ValidationError('双陪原履约或分账席位待核对')
        _staff_followup_completion(order, case, stint, before=timezone.now())
    return previous


def round_facts(execution):
    refund = execution.refund
    return [execution.pk, execution.terms_hash, refund.pk, refund.amount, execution.customer_transaction_id]


def projected_ledger(order, previous, execution):
    previous_basis = previous.proposal.precise_basis
    current_basis = execution.proposal.precise_basis
    first = previous_basis.get('partial_refund')
    second = current_basis.get('partial_refund')
    if any(not isinstance(terms, dict) or any(type(terms.get(key)) is not int or terms[key] < 0
            for key in ('retained_income', 'shop_income', 'refund_hundredths')) for terms in (first, second)):
        raise ValidationError('双陪两次退款的原金额凭证待核对')
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    original_sources = previous_basis.get('selected_principal')
    final_sources = current_basis.get('selected_principal')
    total_refunded = first['refund_hundredths'] + second['refund_hundredths']
    expected_shop_income = first['shop_income'] - current_basis.get('refund_split', {}).get('shop_return', 0)
    if original_sources or final_sources:
        principal = original_sources.get('principal_hundredths') if isinstance(original_sources, dict) else None
        if (type(principal) is not int or not 0 <= principal < paid or not isinstance(final_sources, dict)
                or principal != final_sources.get('principal_hundredths')
                or not staff_team_basis(previous_basis) or not staff_team_basis(current_basis)):
            raise ValidationError('客服双陪两次退款的原本金凭证待核对')
        shortfall = previous_basis['team']['staff_grab'].get('shortfall')
        if (type(shortfall) is not int or shortfall < 0
                or shortfall != current_basis['team']['staff_grab'].get('shortfall')):
            raise ValidationError('客服双陪两次退款的原补资缺口待核对')
        paid = principal
        original_funding = principal + shortfall
        expected_shop_income += max(0, total_refunded - original_funding) - max(0, first['refund_hundredths'] - original_funding)
    required = required_team_funding(current_basis)
    baseline = {'coin_units_per_coin': COIN_HUNDREDTHS, 'previous': round_facts(previous),
                'current': round_facts(execution), 'previous_retained_units': first['retained_income'],
                'current_retained_units': second['retained_income'], 'store_income_units': second['shop_income']}
    recovered = sum(item['additional_units'] for receipt in (previous, execution) for item in receipt.proposal.provider_terms)
    if (expected_shop_income != second['shop_income'] or
            max(0, paid - total_refunded) + required + recovered !=
            baseline['previous_retained_units'] + baseline['current_retained_units'] + baseline['store_income_units']):
        raise ValidationError('双陪两次协商后的净额待核对')
    if recovered:
        baseline['recovered_hundredths'] = recovered
    baseline['inviter_income_units'] = 0
    return baseline


def record_followup(order, execution):
    from .models import NegotiationExecution, NegotiationFollowupLink
    from .negotiation_execution import _allocation_hash

    key = execution.proposal.precise_basis['team']['previous']
    previous = NegotiationExecution.objects.select_for_update().get(pk=key[0], refund__order=order)
    ledger = projected_ledger(order, previous, execution)
    return NegotiationFollowupLink.objects.create(order=order, previous=previous, execution=execution,
        prior_refund_units=previous.refund.amount, original_amount_units=order.amount,
        previous_terms_hash=previous.terms_hash, projected_ledger=ledger, ledger_hash=_allocation_hash(ledger))


def linked_rounds(execution):
    from .models import NegotiationExecution, NegotiationFollowupLink
    from .negotiation_execution import _allocation_hash

    order = execution.refund.order
    refunds = list(order.refund_records.order_by('created_at', 'pk')[:3])
    if len(refunds) == 1 and refunds[0].pk == execution.refund_id:
        team = execution.proposal.precise_basis.get('team')
        if (not isinstance(team, dict) or team.get('version') not in (1, 3, 4)
                or NegotiationFollowupLink.objects.filter(order=order).exists()):
            raise ValidationError('双陪第二次退款的链接待核对')
        return None
    link = NegotiationFollowupLink.objects.filter(order=order).select_related(
        'previous__proposal', 'previous__refund', 'execution__proposal', 'execution__refund').first()
    if (not link or [row.pk for row in refunds] != [link.previous.refund_id, link.execution.refund_id]
            or execution.pk not in (link.previous_id, link.execution_id)):
        raise ValidationError('双陪退款缺少两轮原执行凭证')
    first, second = link.previous.proposal, link.execution.proposal
    first_basis, second_basis = first.precise_basis, second.precise_basis
    if not isinstance(first_basis, dict) or not isinstance(second_basis, dict):
        raise ValidationError('双陪两次退款缺少原签名')
    before, after = first_basis.get('team'), second_basis.get('team')
    if (not isinstance(before, dict) or not isinstance(after, dict) or before.get('version') != 1 or after.get('version') != 2
            or after.get('previous') != round_facts(link.previous) or first.case_id != second.case_id
            or first.affected_accounts == second.affected_accounts or before.get('seats') != after.get('seats')
            or before.get('staff_grab') != after.get('staff_grab')
            or before.get('retained_addon') != after.get('retained_addon')
            or any(first_basis.get(key) != second_basis.get(key) for key in ('plan_id', 'payment_id', 'wallet_id', 'sources'))
            or first.affected_accounts != [first_basis.get('scope')] or second.affected_accounts != [second_basis.get('scope')]
            or not link.previous.termination_processed_at
            or not link.previous.termination_processed_at < second.case_opened_at <= link.execution.accepted_at
            or refunds[0].created_at >= refunds[1].created_at
            or link.original_amount_units != order.amount or link.prior_refund_units != refunds[0].amount
            or link.previous_terms_hash != link.previous.terms_hash
            or link.projected_ledger != projected_ledger(order, link.previous, link.execution)
            or link.ledger_hash != _allocation_hash(link.projected_ledger)
            or NegotiationExecution.objects.filter(zero_order=order).exists()):
        raise ValidationError('双陪两次协商的原签名或账务凭证待核对')
    return link


def verify_linked_money(order, link):
    from copy import copy
    from django.conf import settings
    from wallet.settlement_clocks import receipt, require_clock, verify
    from .precise_negotiation import _exact_credit
    from .precise_team_recovery import verify_recovery

    first, second = link.previous, link.execution
    if (first.finalized_at or first.shop_transaction_id or second.finalized_at != order.settled_at
            or not first.customer_transaction_id or not second.customer_transaction_id
            or order.consumption_confirmed_at and not second.finalized_at):
        raise ValidationError('双陪两次协商的整单结算状态待核对')
    prior_payout = previous_paid_seat(second.proposal.precise_basis)
    if prior_payout:
        case = copy(second.proposal.case)
        case.created_at = second.proposal.case_opened_at
        case.client_request_id = second.proposal.case_request_id
        if (_previous_payout(order, first, case, second.proposal.precise_basis['scope'],
                             before=second.proposal.created_at, verify_usage=False) != prior_payout
                or prior_payout['income_transaction_id'] >= second.customer_transaction_id):
            raise ValidationError('双陪两轮的首轮到账凭证待核对')
    expected_transactions = {second.proposal.precise_basis.get('payment_id')}
    retained = second.proposal.precise_basis['team'].get('retained_addon')
    if retained:
        from .precise_team_retained_addon import verified_credit_ids

        expected_transactions.update(verified_credit_ids(order, second, retained))
    last_id = second.customer_transaction_id
    for this in (first, second):
        tx, refund = this.customer_transaction, this.refund
        basis = this.proposal.precise_basis
        share = this.shares.select_related('assignment', 'settled_report', 'income_transaction__wallet').first()
        if (not isinstance(refund.benefit_effects, dict) or refund.benefit_effects.get('negotiation_execution_version') != 1
                or not this.accepted_at <= refund.created_at <= tx.created_at <= this.created_at
                or this.termination_processed_at and this.created_at > this.termination_processed_at
                or not _exact_credit(tx, order, Transaction.TxType.REFUND, basis['partial_refund']['refund_hundredths'],
                                     this.accepted_at)
                or (tx.pk, tx.wallet_id, tx.operator_account_id, tx.operator_id) !=
                   (refund.customer_transaction_id, basis.get('wallet_id'), this.operator_id, refund.operator_id)
                or not share or share.account_id != basis['scope'] or this.shares.count() != 1
                or this.unaffected_report_evidence or this.inviter_transaction_id or this.rounding_transaction_id
                or this.rounding_to_store_units
                or not staff_team_basis(basis) and (refund.recovered_amount or share.wallet_deduction or share.deposit_deduction)
                or refund.recovered_coin_units_per_coin != COIN_HUNDREDTHS):
            raise ValidationError('双陪两轮实际返款或陪玩承担待核对')
        expected_transactions.add(tx.pk)
        if staff_team_basis(basis):
            debits = verify_recovery(this, [share])
            expected_transactions.update(debits)
            last_id = max(last_id, *debits) if debits else last_id
        earliest = this.termination_processed_at if prior_payout and this.pk == first.pk else second.termination_processed_at
        verify_linked_payout(order, this, share, earliest=earliest, finalized_at=second.finalized_at)
        if share.income_transaction_id:
            expected_transactions.add(share.income_transaction_id)
            last_id = max(last_id, share.income_transaction_id)
    if second.finalized_at:
        shop = second.shop_transaction
        amount = link.projected_ledger['store_income_units']
        if (bool(shop) != bool(amount) or shop and (
                not _exact_credit(shop, order, Transaction.TxType.SHOP_INCOME, amount, second.finalized_at)
                or shop.pk <= last_id or shop.wallet.account_id or not shop.wallet.user_id
                or shop.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME)):
            raise ValidationError('双陪两轮的门店结算流水待核对')
        verify(order, 'PRECISE_REFUND', second.pk, 'FINALIZE', second.finalized_at, require_clock())
        if shop:
            expected_transactions.add(shop.pk)
    elif second.shop_transaction_id or receipt(order, 'PRECISE_REFUND', second.pk, 'FINALIZE'):
        raise ValidationError('双陪两轮尚未成熟，门店结算待核对')
    if order.transactions.exclude(pk__in=expected_transactions).exists():
        raise ValidationError('双陪两轮存在未核对资金流水')


def verify_linked_payout(order, execution, share, *, earliest, finalized_at):
    from wallet.settlement_clocks import receipt
    from .negotiation_settlement import _verify_settled_assignment

    if share.settled_at:
        if (not earliest or share.settled_at < earliest or finalized_at and share.settled_at > finalized_at
                or share.income_transaction and share.income_transaction.created_at != share.settled_at):
            raise ValidationError('双陪两轮的实际收益时点待核对')
        try:
            _verify_settled_assignment(order, execution, share.assignment, share, share.settled_report)
        except SettlementError as exc:
            raise ValidationError('双陪两轮的实际收益凭证待核对') from exc
    elif (finalized_at or share.income_transaction_id or share.assignment.settled_at
          or receipt(order, 'PRECISE_SHARE', execution.proposal.precise_basis['share_id'], 'PERSON')):
        raise ValidationError('双陪两轮的逐席成熟状态待核对')


def original_income(basis, assignment):
    team = (basis or {}).get('team')
    if not team:
        return assignment.provider_income
    for seat in team['seats']:
        if seat['assignment_id'] == assignment.pk:
            return seat['income']
    raise SettlementError('百分位双陪缺少原收益席位')


def verify_termination(order, execution, basis):
    assignments = {row.pk: row for row in order.providers.all()}
    stint_rows = list(OrderWorkStint.objects.filter(order=order).order_by('account_id'))
    stints = {row.account_id: row for row in stint_rows}
    seats = basis['team']['seats']
    if basis['team'].get('version') == 4:
        completion = _natural_completion(order, execution.proposal.case, stint_rows, before=execution.proposal.created_at)
        if (execution.completed_by_negotiation or order.status != order.Status.COMPLETED
                or basis['team']['natural_completion'] != completion
                or execution.refund.benefit_effects.get('preexisting_completion_at') != completion['completed_at']
                or set(assignments) != {seat['assignment_id'] for seat in seats}
                or any(row.released_at for row in assignments.values())):
            raise ValidationError('双陪原自然完工与本次协商退款待核对')
        return
    if covers_both_seats(basis):
        if (not execution.completed_by_negotiation or order.status != order.Status.COMPLETED
                or order.completed_at != execution.accepted_at
                or execution.refund.benefit_effects.get('preexisting_completion_at') is not None
                or set(assignments) != {seat['assignment_id'] for seat in seats}
                or len(stint_rows) != len(seats)
                or set(stints) != {seat['account_id'] for seat in seats}
                or not order.status_logs.filter(action=OrderStatusLog.Action.COMPLETE, from_status=order.Status.IN_SERVICE,
                    to_status=order.Status.COMPLETED, operator_account_id=execution.operator_id,
                    created_at__gte=execution.accepted_at).exists()):
            raise ValidationError('双陪同单退款的终止时序待核对')
        for seat in seats:
            stint = stints[seat['account_id']]
            if (not stint.started_at or stint.started_at.isoformat() != seat['started_at'] or stint.completed_at
                    or stint.released_at != execution.accepted_at
                    or assignments[seat['assignment_id']].released_at != execution.accepted_at):
                raise ValidationError('双陪同单退款的原终止席位待核对')
        return
    link = linked_rounds(execution)
    if link:
        terminal_team = link.execution.proposal.precise_basis
        completion = terminal_team['team'].get('natural_completion')
        for seat in seats:
            last = link.execution if seat['account_id'] == terminal_team['scope'] else link.previous
            stint = stints.get(seat['account_id'])
            row = assignments.get(seat['assignment_id'])
            if completion and last.pk == link.execution_id:
                from copy import copy
                proposal = link.execution.proposal
                episode = copy(proposal.case)
                episode.created_at, episode.client_request_id = proposal.case_opened_at, proposal.case_request_id
                if (not stint or not row or row.released_at or not stint.started_at
                        or stint.started_at.isoformat() != seat['started_at']
                        or _staff_followup_completion(order, episode, stint, before=proposal.created_at) != completion):
                    raise ValidationError('双陪两轮的原履约结束凭证待核对')
                continue
            if (not stint or not row or not stint.started_at or stint.started_at.isoformat() != seat['started_at']
                    or stint.completed_at or stint.released_at != last.accepted_at or row.released_at != last.accepted_at
                    or last.refund.benefit_effects.get('preexisting_completion_at') is not None):
                raise ValidationError('双陪两轮的原履约结束凭证待核对')
        if completion:
            if (len(stints) != 2 or len(assignments) != 2 or link.previous.completed_by_negotiation
                    or link.execution.completed_by_negotiation or not link.execution.termination_processed_at
                    or order.status != order.Status.COMPLETED or order.provider_account_id != terminal_team['scope']
                    or link.execution.refund.benefit_effects.get('preexisting_completion_at') != completion['completed_at']):
                raise ValidationError('双陪两轮的原自然完工待核对')
            return
        if (len(stints) != 2 or len(assignments) != 2 or link.previous.completed_by_negotiation
                or not link.execution.completed_by_negotiation or not link.execution.termination_processed_at
                or order.status != order.Status.COMPLETED or order.completed_at != link.execution.accepted_at
                or order.provider_account_id != terminal_team['scope']
                or not order.status_logs.filter(action=OrderStatusLog.Action.COMPLETE, from_status=order.Status.IN_SERVICE,
                    to_status=order.Status.COMPLETED, operator_account_id=link.execution.operator_id,
                    created_at__gte=link.execution.accepted_at).exists()):
            raise ValidationError('双陪两轮的服务终止时序待核对')
        return
    affected, remaining = sorted(seats, key=lambda seat: seat['account_id'] != basis['scope'])
    first = stints.get(affected['account_id'])
    second = stints.get(remaining['account_id'])
    if (execution.completed_by_negotiation or execution.refund.benefit_effects.get('preexisting_completion_at') is not None
            or set(assignments) != {seat['assignment_id'] for seat in seats} or len(stints) != 2 or not first or not second
            or order.provider_account_id != remaining['account_id'] or order.provider_id != remaining['user_id']
            or first.released_at != execution.accepted_at or first.completed_at or second.released_at
            or first.started_at.isoformat() != affected['started_at'] or second.started_at.isoformat() != remaining['started_at']
            or assignments[affected['assignment_id']].released_at != execution.accepted_at
            or assignments[remaining['assignment_id']].released_at):
        raise ValidationError('双陪协商的原终止席位或保留履约待核对')
    if order.status == order.Status.IN_SERVICE and not order.completed_at and not second.completed_at:
        return
    if (order.status != order.Status.COMPLETED or not order.completed_at or not second.completed_at
            or not execution.termination_processed_at <= second.completed_at <= order.completed_at
            or not order.status_logs.filter(action=OrderStatusLog.Action.COMPLETE, from_status=order.Status.IN_SERVICE,
                to_status=order.Status.COMPLETED, operator_account_id=remaining['account_id'],
                created_at__gte=second.completed_at).exists()):
        raise ValidationError('双陪协商后保留席位的自然完工待核对')


def verified_posted_ids(order, execution, shares, *, later_assignment_id=None):
    from wallet.models import ProviderReport
    from .negotiation_settlement import _verify_settled_assignment

    evidence = execution.unaffected_report_evidence
    if not isinstance(evidence, dict):
        raise ValidationError('双陪未受影响席位的报单待核对')
    expected_evidence = set()
    ids = set()
    prior = execution.proposal.precise_basis['team'].get('prior_paid', {})
    by_assignment = {share.assignment_id: share for share in shares}
    for row in order.providers.all():
        if row.pk == later_assignment_id:
            continue
        share = by_assignment.get(row.pk)
        if not row.settled_at:
            if execution.finalized_at or (share and (share.settled_at or share.income_transaction_id or share.settled_report_id)):
                raise ValidationError('双陪受影响席位的到账状态待核对')
            continue
        original = prior.get(str(row.pk))
        if (not order.completed_at or (original is None and (not execution.termination_processed_at
                or row.settled_at < execution.termination_processed_at))
                or original is not None and (share or row.settled_at > execution.accepted_at
                    or evidence.get(str(row.pk)) != original or original['income_transaction_id'] >= execution.customer_transaction_id)
                or execution.finalized_at and row.settled_at > execution.finalized_at):
            raise ValidationError('双陪收益的结算时点待核对')
        report = ProviderReport.objects.filter(order=order, provider_id=row.provider_id,
                                               provider_account_id=row.provider_account_id).first()
        try:
            _verify_settled_assignment(order, execution, row, share, report)
        except (SettlementError, ValueError) as exc:
            raise ValidationError('双陪收益的入账或原报单待核对') from exc
        if share:
            income_id = share.income_transaction_id
        else:
            expected_evidence.add(str(row.pk))
            income_id = evidence[str(row.pk)]['income_transaction_id']
        if income_id:
            ids.add(income_id)
    if set(evidence) != expected_evidence:
        raise ValidationError('双陪未受影响席位的报单范围待核对')
    return ids


def verify_both_seats_money(order, execution, basis):
    from django.conf import settings
    from wallet.settlement_clocks import receipt, require_clock, verify
    from .precise_negotiation import _exact_credit
    from .precise_team_recovery import verify_recovery

    refund, tx = execution.refund, execution.customer_transaction
    team = basis['team']
    terms = team['provider_terms']
    seats = {seat['account_id']: seat for seat in team['seats']}
    shares = list(execution.shares.select_related('assignment').order_by('account_id'))
    expected_status = order.PaymentStatus.REFUNDED if refund.amount == order.amount else order.PaymentStatus.PARTIALLY_REFUNDED
    if (len(shares) != 2 or execution.proposal.provider_terms != terms
            or execution.rounding_to_store_units != team['rounding_to_store_units']
            or not staff_team_basis(basis) and (refund.recovered_amount or refund.deposit_deficits.exists())
            or refund.recovered_coin_units_per_coin != COIN_HUNDREDTHS or execution.inviter_transaction_id
            or order.payment_status != expected_status or not order.refunded_at
            or execution.finalized_at != order.settled_at or (order.consumption_confirmed_at and not execution.finalized_at)
            or not execution.accepted_at <= refund.created_at <= tx.created_at <= execution.created_at
            or not _exact_credit(tx, order, Transaction.TxType.REFUND, basis['partial_refund']['refund_hundredths'], refund.created_at)
            or (tx.wallet_id, tx.wallet.account_id, tx.wallet.user_id) != (basis['wallet_id'], order.customer_account_id, order.customer_id)
            or (tx.operator_account_id, tx.operator_id) != (execution.operator_id, refund.operator_id)
            or refund.customer_transaction_id != tx.pk or list(order.refund_records.values_list('pk', flat=True)) != [refund.pk]):
        raise ValidationError('双陪同单实际返款凭证待核对')
    for share, term in zip(shares, terms, strict=True):
        seat = seats[term['account_id']]
        if (share.account_id != seat['account_id'] or share.assignment_id != seat['assignment_id']
                or share.coin_units_per_coin != COIN_HUNDREDTHS or share.original_income != seat['income']
                or share.retained_income != term['retained_units']
                or share.burden != term['burden_units']
                or not staff_team_basis(basis) and (share.pending_deduction != share.burden or share.wallet_deduction
                    or share.wallet_transaction_id or share.deposit_deduction or share.deposit_deficit_id)):
            raise ValidationError('双陪同单逐席退款承担待核对')
    income_ids = verified_posted_ids(order, execution, shares)
    recovery_ids = verify_recovery(execution, shares) if staff_team_basis(basis) else set()
    ledger_ids = {basis['payment_id'], tx.pk, *income_ids, *recovery_ids}
    if execution.finalized_at:
        rounding = convert_coin_units(execution.rounding_to_store_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        store_entries = ((execution.shop_transaction, basis['partial_refund']['shop_income'], f'平台收入：{order.order_no}'),
                         (execution.rounding_transaction, rounding, f'退款取整差额：{order.order_no}'))
        for credit, amount, remark in store_entries:
            if (bool(credit) != bool(amount) or credit and (not _exact_credit(
                    credit, order, Transaction.TxType.SHOP_INCOME, amount, execution.finalized_at)
                    or credit.pk <= max({tx.pk, *income_ids, *recovery_ids}) or credit.remark != remark
                    or credit.wallet.account_id or not credit.wallet.user_id
                    or credit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME)):
                raise ValidationError('双陪门店抽成或独立取整流水待核对')
            if credit:
                ledger_ids.add(credit.pk)
        try:
            verify(order, 'PRECISE_REFUND', execution.pk, 'FINALIZE', execution.finalized_at, require_clock())
        except SettlementError as exc:
            raise ValidationError('双陪同单退款的结算时钟待核对') from exc
    elif execution.shop_transaction_id or execution.rounding_transaction_id or receipt(order, 'PRECISE_REFUND', execution.pk, 'FINALIZE'):
        raise ValidationError('双陪未成熟时出现门店流水')
    if order.transactions.exclude(pk__in=ledger_ids).exists():
        raise ValidationError('双陪同单退款存在其他未核对的资金流水')


def verify_person_credit(order, assignment, report, credit, amount, team):
    from wallet.models import RefundDepositIncomeApplication
    from wallet.settlement_clocks import require_clock, verify
    from .precise_negotiation import _exact_credit, verify_precise_refund_report

    seat = next((seat for seat in team['seats'] if seat['assignment_id'] == assignment.pk), None)
    original = team.get('prior_paid', {}).get(str(assignment.pk))
    earliest = order.completed_at if original else assignment.settled_at
    if (not seat or bool(credit) != bool(amount) or credit and (
            not _exact_credit(credit, order, Transaction.TxType.INCOME, amount, earliest)
            or (credit.wallet.account_id, credit.wallet.user_id) != (seat['account_id'], seat['user_id'])
            or RefundDepositIncomeApplication.objects.filter(source_transaction=credit).exists())):
        raise SettlementError('双陪原席位的实际收益流水待核对')
    clock = require_clock()
    verify_precise_refund_report(order, assignment, report, clock)
    verify(order, 'PRECISE_SHARE', seat['share_id'], 'PERSON', assignment.settled_at, clock)
