"""Original source and cancellation evidence for staff-funded grabs."""
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from rest_framework.exceptions import ValidationError

from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

VERSION_KEY = 'staff_grab_sources_version'
REFUND_KEY = 'staff_grab_funding_refund'
SHORTFALL_KEY = 'staff_grab_store_funding'
PERSONAL_COMMISSION_KEY = 'staff_grab_personal_commission'


def marked(order):
    return ((isinstance(order.funding_terms, dict) and VERSION_KEY in order.funding_terms)
            or (order.dispatch_route == order.DispatchRoute.STAFF and isinstance(order.funding_confirmation, dict)
                and 'client_request_id' in order.funding_confirmation))


def capture_dispatch_payment(order, payment, pool, *, audition):
    """百分位代下单必须有开池凭证，已确认试音则按选定席位冻结分账。"""
    from .grab_opening_intent import capture_isolated_payment
    from .precise_settlement import capture_selected_service
    from .settlement import SettlementError

    opening = capture_isolated_payment(order, payment, pool)
    if payment.coin_units_per_coin != COIN_HUNDREDTHS:
        return
    if audition:
        try:
            if not capture_selected_service(order, payment):
                raise SettlementError('百分位试音缺少原陪玩分账凭证')
        except SettlementError as exc:
            raise ValidationError(str(exc)) from exc
    elif not (pool or opening):
        raise ValidationError('百分位代下单缺少原付款开池凭证')


def required_principal(service, plan, amount):
    from .grab_clock_contract import production_enabled
    from .points_checkout import ordinary_settlement_enabled
    from .settlement import compute_provider_income

    seats = service.fulfillment_provider_count
    if (not production_enabled() or not ordinary_settlement_enabled() or seats not in (1, 2) or amount % seats
            or plan['commission_type'] != 'PERCENT'):
        return None
    if 'staff_level_rules' in plan:
        from .staff_grab_level_commission import maximum_income

        return maximum_income(plan['staff_level_rules'], amount, seats)
    if plan.get('commission_allocation_pending'):
        return maximum_personal_income(plan.get('game_commission_snapshot'), amount, seats)
    if (not service.commission_override or not plan['commission_override'] or plan['commission_source'] != 'service'
            or service.commission_rate != plan['commission_rate']):
        return None
    per_seat = convert_coin_units(amount // seats, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    return seats * compute_provider_income(per_seat, commission_rate=service.commission_rate)


def eligible_personal_rates(snapshot):
    from users.qualifications import grade_options

    frozen = snapshot.get('personal_rules') if isinstance(snapshot, dict) else None
    if not isinstance(frozen, dict) or frozen.get('kind') != 'DELTA_PERSONAL_V1' or frozen.get('game') != 'DELTA':
        return {}
    scope, rules = frozen.get('service_scope'), frozen.get('rules')
    if not isinstance(scope, dict) or not isinstance(rules, list):
        return {}
    grades = grade_options(scope.get('provider_kind'), scope.get('platform'), scope.get('security_level'))
    if scope.get('grade') not in grades:
        return {}
    allowed = grades[grades.index(scope['grade']):]
    rates = {row['grade']: row['rate'] for row in rules if isinstance(row, dict)
             and row.get('grade') in allowed and type(row.get('rate')) is int and 0 <= row['rate'] <= 100}
    return rates


def maximum_personal_income(snapshot, amount, seats):
    from .settlement import compute_provider_income

    rates = eligible_personal_rates(snapshot)
    if not rates:
        return None
    base = convert_coin_units(amount // seats, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    return seats * compute_provider_income(base, commission_rate=min(rates.values()))


def quoted_shortfall(required, amount, gift, compensation):
    from .precise_discount_funding import supported_at_checkout

    if required is None:
        return 0
    principal = convert_coin_units(amount - gift - compensation, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    gap = required - principal
    return gap if supported_at_checkout(gap) else 0


def recorded_shortfall(order):
    return isinstance(order.funding_terms, dict) and SHORTFALL_KEY in order.funding_terms


def personal_commission(order):
    return isinstance(order.funding_terms, dict) and PERSONAL_COMMISSION_KEY in order.funding_terms


def _deferred_terms(order):
    from .staff_grab_level_commission import payment_rules

    if personal_commission(order):
        return order.funding_terms[PERSONAL_COMMISSION_KEY]
    return payment_rules(order)


def deferred_commission(order):
    from .staff_grab_level_commission import applies

    return personal_commission(order) or applies(order)


def needs_shortfall_evidence(order):
    if deferred_commission(order):
        return not order.commission_allocation_pending or bool(order.provider_account_id)
    return recorded_shortfall(order) or (
        marked(order) and isinstance(order.funding_confirmation, dict)
        and 'expected_store_funding' in order.funding_confirmation)


def _matches_checkout_gap(order, gap):
    if deferred_commission(order):
        terms = _deferred_terms(order)
        limit = terms.get('maximum_shortfall') if isinstance(terms, dict) else None
        return type(limit) is int and 0 <= gap <= limit
    return order.funding_confirmation.get('expected_store_funding', 0) == gap


def capture_shortfall(order, payment, round_, gap):
    from .settlement import SettlementError

    if not round_ or round_.pool.order_id != order.pk or not _matches_checkout_gap(order, gap):
        raise SettlementError('客服抢单的原确认补资与胜出份额待核对')
    order.funding_terms = {**order.funding_terms, SHORTFALL_KEY: {
        'amount': gap, 'round_id': round_.pk, 'payment_id': payment.pk}}
    order.save(update_fields=['funding_terms'])


def verified_shortfall(order, plan, *, shares=None, principal=None, released_at=None):
    from engagement.selected_funding_precision import verify_sources
    from site_messages.grab_cycle import receipt_cycle
    from .grab_round_facts import latest_round_state
    from .settlement import SettlementError

    if principal is None:
        principal = verify_sources(order, plan.payment)['PREPAID']
    shares = shares if shares is not None else plan.shares.filter(version=0)
    gap = max(0, sum(row.provider_income for row in shares) - principal)
    dynamic = deferred_commission(order)
    if not dynamic and not gap and not recorded_shortfall(order) and _matches_checkout_gap(order, 0):
        return 0
    state = latest_round_state(order.pk, seats=order.required_provider_count)
    if (not (gap or dynamic) or not marked(order) or not state or state.status != 'ASSIGNED' or not state.winner_id
            or not _matches_checkout_gap(order, gap)
            or order.funding_terms.get(SHORTFALL_KEY) != {'amount': gap, 'round_id': state.round_id, 'payment_id': plan.payment_id}):
        raise SettlementError('客服抢单的胜出轮或原精确补资待核对')
    if order.required_provider_count == 1:
        cycle = receipt_cycle(state.winner, order.provider_account_id, round_id=state.round_id, kind='SINGLE')
        if not cycle or not order.providers.filter(provider_account_id=order.provider_account_id,
                provider_business_cycle=cycle, released_at=released_at).exists():
            raise SettlementError('客服单陪的原胜出账号周期待核对')
    return gap


def agreement_basis(order, plan, assignment, share, principal, *, lock):
    """Bind a started solo agreement to the original staff payment and winner."""
    from site_messages.grab_cycle import receipt_cycle
    from .grab_round_facts import latest_round_state
    from .models import OrderGrabPoolOpeningIntent, OrderParticipationSegment
    from .settlement import SettlementError
    from .staff_grab_level_commission import applies as uses_levels, verify_shares as verify_levels

    try:
        state = latest_round_state(order.pk, seats=1, lock=lock)
        opening = OrderGrabPoolOpeningIntent.objects.get(order=order, payment=plan.payment,
            state='OBSERVED', paid_amount=order.amount)
        segment = OrderParticipationSegment.objects.get(attribution__order=order)
        stint = order.work_stints.get()
        action = order.status_logs.get(action='GRAB', from_status='PENDING', to_status='GRABBED',
            operator_id=assignment.provider_id, operator_account_id=assignment.provider_account_id)
        gap = verified_shortfall(order, plan, shares=[share], principal=principal, released_at=assignment.released_at)
        if personal_commission(order):
            verify_personal_shares(order, [assignment], verify_segments=True, released_at=assignment.released_at)
        if uses_levels(order):
            verify_levels(order, [assignment], verify_segments=True, released_at=assignment.released_at)
    except (ValueError, SettlementError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
        raise ValidationError('客服抢单的原胜出、开工或补资凭证待核对') from exc
    if (not state or state.status != 'ASSIGNED' or not state.winner_id
            or not order.grabbed_at or not plan.payment.created_at <= order.grabbed_at <= action.created_at <= order.in_service_at
            or assignment.provider_business_cycle != receipt_cycle(
                state.winner, assignment.provider_account_id, round_id=state.round_id, kind='SINGLE')
            or not order.in_service_at == segment.started_at == stint.started_at
            or (segment.slot, segment.provider_account_id, segment.provider_business_cycle, segment.original_share,
                segment.released_at, stint.account_id, stint.released_at)
                != (1, assignment.provider_account_id, assignment.provider_business_cycle, order.original_amount,
                    assignment.released_at, assignment.provider_account_id, assignment.released_at)):
        raise ValidationError('客服抢单的原胜出、开工或补资凭证待核对')
    return {'opening_id': opening.pk, 'round_id': state.round_id, 'winner_id': state.winner_id,
            'grab_action_id': action.pk, 'segment_id': segment.pk, 'stint_id': stint.pk, 'shortfall': gap}


def verify_personal_shares(order, assignments, *, verify_segments=False, released_at=None):
    from .delta_personal_commission import verify_assignment_evidence
    from .settlement import SettlementError

    terms = order.funding_terms[PERSONAL_COMMISSION_KEY]
    snapshot = terms.get('payment_snapshot') if isinstance(terms, dict) else None
    root = order.game_commission_snapshot
    rates = eligible_personal_rates(snapshot)
    if (order.commission_allocation_pending or not rates or not isinstance(root, dict)
            or any(root.get(key) != value for key, value in snapshot.items())
            or any(not verify_assignment_evidence(order, row)
                   or rates.get(row.game_commission_snapshot['qualification']['grade']) != row.commission_rate
                   for row in assignments)):
        raise SettlementError('客服抢单陪玩的资格档位或付款抽成版本待核对')
    if verify_segments:
        from .models import OrderSegmentFinancialSnapshot

        original = list(OrderSegmentFinancialSnapshot.objects.filter(
            segment__attribution__order=order, segment__released_at=released_at).values_list(
                'segment__provider_account_id', 'segment__provider_business_cycle', 'game_commission_snapshot'))
        expected = {row.provider_account_id: (row.provider_business_cycle, row.game_commission_snapshot) for row in assignments}
        if len(original) != len(expected) or {account: (cycle, rules) for account, cycle, rules in original} != expected:
            raise SettlementError('客服抢单陪玩的原履约档位凭证待核对')


def _valid_deferred_payment(order, confirmation):
    from .staff_grab_level_commission import SOURCE, applies as uses_levels, maximum_income

    if personal_commission(order) and uses_levels(order):
        return False
    terms = _deferred_terms(order)
    if not isinstance(terms, dict) or set(terms) != {'payment_snapshot', 'maximum_shortfall'}:
        return False
    snapshot = terms['payment_snapshot']
    limit = terms['maximum_shortfall']
    if uses_levels(order):
        maximum = maximum_income(snapshot, order.amount, order.required_provider_count)
        service_id = snapshot.get('service_id') if isinstance(snapshot, dict) else None
        source = SOURCE
    else:
        maximum = maximum_personal_income(snapshot, order.amount, order.required_provider_count)
        service_id = snapshot['personal_rules']['service_scope'].get('service_id') if maximum is not None else None
        source = 'game_commission'
    if (maximum is None or type(limit) is not int or not 0 <= limit <= maximum
            or order.commission_source != source or order.commission_override
            or not isinstance(confirmation, dict) or 'expected_store_funding' in confirmation):
        return False
    gift, compensation = (confirmation.get(key) for key in ('gift_balance_amount', 'compensation_balance_amount'))
    if service_id != order.service_id or any(type(value) is not int or value < 0 for value in (gift, compensation)):
        return False
    principal = convert_coin_units(order.amount - gift - compensation, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    return principal >= 0 and limit == max(0, maximum - principal)


def verify_pending_commission(order):
    from .staff_grab_level_commission import verify_pending

    verify_pending(order)
    if personal_commission(order) and (
            not order.commission_allocation_pending
            or order.game_commission_snapshot != order.funding_terms[PERSONAL_COMMISSION_KEY]['payment_snapshot']):
        raise ValidationError('待开池客服订单的原抽成规则待核对')


def verify_winning_team(order, *, original_assignments=None, lock=False):
    from site_messages.grab_cycle import team_cycle
    from .grab_round_facts import latest_round_state

    state = latest_round_state(order.pk, seats=2, lock=lock)
    winner = state.winner if state and state.status == 'ASSIGNED' else None
    if (not winner or winner.round_id != state.round_id
            or original_assignments is None and winner.captain_id != order.provider_account_id
            or not order.requires_boss_selection):
        raise ValidationError('客服双陪的原胜出队伍待核对')
    expected = {(account, team_cycle(winner, account)) for account in (winner.captain_id, winner.partner_id)}
    if original_assignments is None:
        seats = set(order.providers.filter(released_at__isnull=True).values_list('provider_account_id', 'provider_business_cycle'))
    else:
        seats = {(row.provider_account_id, row.provider_business_cycle) for row in original_assignments}
    if len(seats) != 2 or any(cycle is None for _, cycle in expected) or seats != expected:
        raise ValidationError('客服双陪的原席位或业务周期待核对')
    return state


def team_agreement_basis(order, plan, assignments, work, *, lock):
    """Use both original seats even after a scoped refund changes the primary player."""
    from .models import OrderGrabPoolOpeningIntent, OrderParticipationSegment
    from .original_share_rules import initial_shares
    from .settlement import SettlementError
    from .staff_grab_level_commission import applies as uses_levels, verify_shares as verify_levels

    try:
        state = verify_winning_team(order, original_assignments=assignments, lock=lock)
        opening = OrderGrabPoolOpeningIntent.objects.get(order=order, payment=plan.payment, state='OBSERVED',
                                                       paid_amount=order.amount)
        captain = next(row for row in assignments if row.provider_account_id == state.winner.captain_id)
        action = order.status_logs.get(action='GRAB', from_status='PENDING', to_status='GRABBED',
            operator_id=captain.provider_id, operator_account_id=captain.provider_account_id)
        original = initial_shares(order.original_amount, [row.provider_account_id for row in assignments])
        if personal_commission(order):
            verify_personal_shares(order, assignments)
        if uses_levels(order):
            verify_levels(order, assignments)
    except (ValueError, SettlementError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
        raise ValidationError('客服双陪的原胜出轮次或分账证据待核对') from exc
    attribution = getattr(order, 'original_attribution', None)
    segments = list(OrderParticipationSegment.objects.filter(attribution__order=order).select_related(
        'financial_snapshot').order_by('slot'))
    work_by_account = {item.account_id: item for item in work}
    if (not order.grabbed_at or not plan.payment.created_at <= order.grabbed_at <= action.created_at
            or not attribution or (attribution.original_amount, attribution.rounding_surplus) != (
                order.original_amount, original.rounding_surplus)
            or len(segments) != len(assignments)):
        raise ValidationError('客服双陪的原席位或开工证据待核对')
    for slot, (segment, row, (_, original_share)) in enumerate(zip(segments, assignments, original.shares, strict=True), 1):
        stint = work_by_account[row.provider_account_id]
        snapshot = getattr(segment, 'financial_snapshot', None)
        if ((segment.slot, segment.provider_account_id, segment.provider_business_cycle, segment.original_share)
                != (slot, row.provider_account_id, row.provider_business_cycle, original_share)
                or not action.created_at <= stint.started_at == segment.started_at
                or segment.released_at != row.released_at or stint.released_at != row.released_at
                or not snapshot or (snapshot.incoming_basis, snapshot.commission_type, snapshot.commission_rate,
                                     snapshot.income_at_entry, snapshot.game_commission_snapshot)
                   != (row.settlement_base, row.commission_type, row.commission_rate,
                       row.provider_income, row.game_commission_snapshot)):
            raise ValidationError('客服双陪的原履约或抽成证据待核对')
    return {'opening_id': opening.pk, 'round_id': state.round_id, 'winner_id': state.winner_id,
            'grab_action_id': action.pk, 'segments': [segment.pk for segment in segments],
            'stints': [work_by_account[row.provider_account_id].pk for row in assignments]}


def verify_payment_route(order, payment):
    terms = order.funding_terms
    confirmation = order.funding_confirmation
    seats = order.required_provider_count
    mode = {1: order.EscortMode.SINGLE, 2: order.EscortMode.DOUBLE}.get(seats)
    if (type(terms.get(VERSION_KEY)) is not int or terms[VERSION_KEY] != 1 or 'deposit_mode' in terms
            or order.dispatch_route != order.DispatchRoute.STAFF
            or not mode or order.escort_mode != mode or order.amount % seats
            or (seats == 1 and order.requires_boss_selection) or order.source_order_id or order.amount <= 0
            or order.original_amount != order.amount or order.is_gift_snapshot or order.experience_kind
            or order.inviter_id or order.inviter_account_id or order.inviter_commission or order.commission_type != 'PERCENT'
            or not isinstance(confirmation, dict) or not payment.operator_account_id
            or payment.operator_account_id != confirmation.get('actor_account_id')
            or not confirmation.get('method') or not confirmation.get('confirmation')
            or confirmation.get('required_provider_count', 1) != seats
            or confirmation.get('service_id') != order.service_id or confirmation.get('payable_amount') != order.amount):
        raise ValidationError('客服抢单的原确认及付款规则待核对')
    if deferred_commission(order):
        valid = _valid_deferred_payment(order, confirmation)
    else:
        valid = order.commission_source == 'service' and order.commission_override and not order.commission_allocation_pending
    if not valid:
        raise ValidationError('客服抢单的原付款抽成规则待核对')


def verify_sources_match_confirmation(order, rows):
    confirmation = order.funding_confirmation
    for kind, field in (('GIFT', 'gift_balance_amount'), ('COMPENSATION', 'compensation_balance_amount')):
        amount = confirmation.get(field)
        if (type(amount) is not int or amount < 0 or
                sum(row.amount for row in rows if row.kind == kind) != convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)):
            raise ValidationError('客服抢单的送赔来源与老板确认不一致')
    if any(row.lot.coin_units_per_coin != COIN_HUNDREDTHS for row in rows):
        raise ValidationError('客服抢单的原资金批次单位待核对')


def eligible_winner(profile):
    from wallet.deposit_amounts import precise_cash_deposit_ready
    from wallet.models import Wallet

    return (precise_cash_deposit_ready(profile)
            and Wallet.objects.filter(account_id=profile.account_id, user_id=profile.user_id,
                                       coin_units_per_coin=COIN_HUNDREDTHS, is_active=True).exists())


def verify_checkout_receipt(actor, request_data, data):
    from collections.abc import Mapping

    from engagement.selected_funding_precision import original_paid_rows
    from wallet.models import Transaction
    from wallet.services import normalize_request_id
    from .models import Order, OrderGrabPoolOpeningIntent

    if not isinstance(data, Mapping) or type(data.get('id')) is not int:
        raise ValidationError('原客服订单编号待核对')
    request_id = normalize_request_id(request_data.get('client_request_id'))
    matching_orders = list(Order.objects.filter(customer_account_id=request_data.get('customer_id'),
        service_id=request_data.get('service_id'), funding_confirmation__actor_account_id=actor.pk,
        funding_confirmation__client_request_id=request_id).values_list('pk', flat=True)[:2])
    if matching_orders and matching_orders != [data['id']]:
        raise ValidationError('原客服操作编号所属订单待核对')
    order = Order.objects.filter(pk=data['id']).first()
    if not order:
        raise ValidationError('原客服订单待核对')
    selected = any(request_data.get(field) not in (None, 0, '0') for field in ('gift_balance_amount', 'compensation_balance_amount'))
    if not selected and not marked(order) and not order.funding_terms and hasattr(order, 'default_points_snapshot'):
        return
    payment_data = data.get('payment')
    if (not marked(order) or not isinstance(payment_data, Mapping) or type(payment_data.get('transaction_id')) is not int
            or str(request_data.get('customer_id')) != str(order.customer_account_id)
            or str(request_data.get('service_id')) != str(order.service_id)):
        raise ValidationError('原客服抢单付款归属待核对')
    payment = Transaction.objects.select_related('wallet').filter(pk=payment_data['transaction_id'], order=order).first()
    if (not payment or payment.operator_account_id != actor.pk
            or payment_data != {'amount': -payment.amount, 'coin_units_per_coin': payment.coin_units_per_coin,
                                'transaction_id': payment.pk}
            or not OrderGrabPoolOpeningIntent.objects.filter(order=order, payment=payment, paid_amount=order.amount).exists()):
        raise ValidationError('原客服抢单付款及开池待核对')
    original_paid_rows(order, payment)
    confirmation = order.funding_confirmation
    from rest_framework.fields import IntegerField
    if (confirmation.get('client_request_id') != request_id
            or IntegerField(min_value=1).run_validation(request_data.get('expected_amount')) != -payment.amount):
        raise ValidationError('原客服操作编号或确认金额待核对')
    for field in ('gift_balance_amount', 'compensation_balance_amount'):
        if int(request_data.get(field, 0)) != convert_coin_units(confirmation[field], LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
            raise ValidationError('原客服选资确认待核对')


def refund_basis(order, state, wallet, amount, *, review=False):
    from engagement.selected_funding_precision import verify_sources
    from .grab_round_facts import pool_exists
    from .models import OrderGrabPoolOpeningIntent

    opening = OrderGrabPoolOpeningIntent.objects.select_related('payment__wallet').filter(order=order).first()
    if (not marked(order) or not opening or opening.paid_amount != amount or amount != order.amount
            or order.status != order.Status.CANCELLED or order.payment_status != order.PaymentStatus.PAID
            or order.provider_account_id or order.provider_id or order.providers.exists() or order.refund_records.exists()
            or order.in_service_at or order.settled_at or hasattr(order, 'precise_settlement')
            or not wallet or wallet.pk != opening.payment.wallet_id or wallet.coin_units_per_coin != COIN_HUNDREDTHS):
        raise ValidationError('客服抢单的原付款或关池状态待核对')
    if state is None:
        valid_close = (opening.state in ('PENDING', 'OBSERVED') or review and opening.state == 'REVIEW') and not pool_exists(order.pk)
    else:
        valid_close = (opening.state == 'OBSERVED' and state.round.pool.order_id == order.pk
                       and state.round.pool.required_provider_count == order.required_provider_count
                       and (state.status in ('OPEN', 'PARKED') or review and state.status == 'REVIEW') and not state.winner_id)
    if not valid_close:
        raise ValidationError('客服抢单的原开池状态待核对')
    verify_sources(order, opening.payment, lock=True)
    return {'round_id': state.round_id if state else None, 'payment_id': opening.payment_id, 'review': review}


def verify_posted_refund(order, refund):
    from engagement.selected_funding_precision import verify_sources
    from wallet.models import Transaction
    from .grab_round_facts import latest_round_state, pool_exists
    from .models import OrderGrabPoolOpeningIntent

    opening = OrderGrabPoolOpeningIntent.objects.select_related('payment__wallet').filter(order=order).first()
    state = latest_round_state(order.pk, seats=order.required_provider_count)
    credit = refund.customer_transaction
    effects = refund.benefit_effects if isinstance(refund.benefit_effects, dict) else {}
    basis = effects.get(REFUND_KEY)
    review = isinstance(basis, dict) and basis.get('review') is True
    operator_cycle = basis.get('operator_cycle') if review else None
    expected_basis = {'round_id': state.round_id if state else None,
                      'payment_id': opening.payment_id if opening else None, 'review': review}
    if review:
        expected_basis['operator_cycle'] = operator_cycle
    action = 'CANCEL' if refund.operator_account_id else 'AUTO_CANCEL'
    if (not marked(order) or not opening or opening.paid_amount != order.amount or order.status != order.Status.CANCELLED
            or order.payment_status != order.PaymentStatus.REFUNDED or order.provider_account_id or order.providers.exists()
            or order.in_service_at or order.settled_at or refund.order_id != order.pk or refund.amount != order.amount
            or ((state or review) and refund.reason != order.cancel_reason) or refund.recovered_amount or not credit or not order.refunded_at
            or credit.order_id != order.pk or credit.wallet_id != opening.payment.wallet_id
            or credit.coin_units_per_coin != COIN_HUNDREDTHS or credit.tx_type != Transaction.TxType.REFUND
            or credit.status != Transaction.Status.SUCCESS or credit.amount != -opening.payment.amount
            or credit.operator_account_id != refund.operator_account_id or credit.operator_id != refund.operator_id
            or credit.balance_after != credit.balance_before + credit.amount or credit.reversal_of_id or credit.reversals.exists()
            or not opening.payment.created_at <= refund.created_at <= credit.created_at <= order.refunded_at
            or basis != expected_basis
            or list(order.refund_records.values_list('pk', flat=True)) != [refund.pk]
            or list(order.transactions.filter(tx_type=Transaction.TxType.REFUND).values_list('pk', flat=True)) != [credit.pk]
            or order.status_logs.filter(action=action, from_status='PENDING', to_status='CANCELLED',
                operator_account_id=refund.operator_account_id,
                reason__in=[refund.reason] if state or review else ['', order.cancel_reason]).count() != 1):
        raise ValidationError('客服抢单的原关池退款凭证待核对')
    if review:
        from console.models import AdminAuditLog

        audit_count = AdminAuditLog.objects.filter(resource='grab-review', object_id=str(order.pk), method='POST',
            status_code=200, operator_account_id=refund.operator_account_id, operator_id=refund.operator_id,
            request_body__client_request_id=refund.client_request_id, request_body__action='CANCEL',
            request_body__reason=refund.reason).count()
        if (not refund.client_request_id or refund.operator_account_id == order.customer_account_id or audit_count != 1
                or type(operator_cycle) is not int or operator_cycle <= 0):
            raise ValidationError('客服抢单的原核对操作待核对')
    if state is None:
        valid_close = (not pool_exists(order.pk) and (opening.state in ('PENDING', 'OBSERVED') or review and opening.state == 'REVIEW')
                       and (review or refund.operator_account_id == order.customer_account_id
                            and refund.client_request_id and refund.reason == '客户取消订单'))
    else:
        valid_close = opening.state == 'OBSERVED' and state.status == 'CANCELLED' and not state.winner_id
    if not valid_close:
        raise ValidationError('客服抢单的原关池状态待核对')
    verify_sources(order, opening.payment, fully_refunded=True)
    return credit
