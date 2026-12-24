"""Verify the assigned payee on a card order after pre-start replacement."""
from django.core import signing

from club_accounts.models import ClubAccount

from .models import Order, OrderStatusLog
from .prestart_handoff import _snapshot
from .settlement import SettlementError, compute_provider_income
from .state_machine import IllegalTransitionError


_ORIGIN_SALT = 'orders.discounted_card_handoff_origin'


def _origin_facts(order, payment, assignment, event, source):
    return {
        'payment_id': payment.pk,
        'price_signature': order.funding_confirmation['price_signature'],
        'assignment_id': assignment.pk,
        'provider_id': assignment.provider_id,
        'event_id': event.pk,
        'commission_source': source,
    }


def seal_discounted_handoff_origin(order, payment, assignment, event):
    """Preserve the verified purchase-time source before replacing the order payee."""
    return signing.dumps(_origin_facts(order, payment, assignment, event, order.commission_source), salt=_ORIGIN_SALT)


def verify_discounted_handoff_origin(order, payment, handoff, result):
    error = '店存卡服务前改派原付款来源待核对'
    seats = list(order.transfer_limit_seats.all()[:2])
    if len(seats) != 1:
        raise ValueError(error)
    seat = seats[0]
    events = list(seat.events.all()[:2])
    if (seat.slot != 1 or seat.transfer_count != 1 or len(events) != 1
            or (seat.initial_account_id, seat.current_account_id) != (handoff.old_provider_id, handoff.new_provider_id)):
        raise ValueError(error)
    event = events[0]
    assignments = list(order.providers.filter(provider_account_id=seat.initial_account_id)[:2])
    if (len(assignments) != 1 or event.sequence != 1
            or (event.old_account_id, event.new_account_id) != (handoff.old_provider_id, handoff.new_provider_id)
            or not payment.created_at <= event.created_at <= handoff.created_at):
        raise ValueError(error)
    original = assignments[0]
    signature = handoff.old_snapshot.get('card_payment_origin') if isinstance(handoff.old_snapshot, dict) else None
    if not original.released_at or original.provider_id != result['provider']['id'] or not isinstance(signature, str):
        raise ValueError(error)
    try:
        facts = signing.loads(signature, salt=_ORIGIN_SALT)
    except signing.BadSignature as exc:
        raise ValueError(error) from exc
    if facts != _origin_facts(order, payment, original, event, result['commission_source']):
        raise ValueError(error)


def _share_matches(snapshot, assignment, amount, original_amount):
    if not isinstance(snapshot, dict) or assignment is None:
        return False
    if 'provider_business_cycle' in snapshot:
        cycle = snapshot['provider_business_cycle']
        if type(cycle) is not int or cycle <= 0 or cycle != assignment.provider_business_cycle:
            return False
    if any(type(snapshot.get(key)) is not int for key in
           ('provider_account_id', 'settlement_base', 'commission_fixed', 'provider_income', 'commission_rate')):
        return False
    rate = snapshot['commission_rate']
    return (snapshot.get('provider_account_id') == assignment.provider_account_id
            and snapshot.get('settlement_base') == amount
            and snapshot.get('commission_type') == 'PERCENT' and snapshot.get('commission_fixed') == 0
            and 0 <= rate <= 100
            and (amount == original_amount or original_amount * rate % 100 == 0)
            and snapshot.get('provider_income') == compute_provider_income(original_amount, commission_rate=rate)
            and 'subsidy_amount' not in snapshot)


def discounted_handoff_income(order, commands, assignments, plan):
    from wallet.store_card_payment import lock_existing_order_card
    from .addon_settlement import has_paid_addons
    from .models import OrderOriginalShareTransfer

    if (len(commands) != 1 or len(assignments) != 1 or order.prestart_handoffs.exists()
            or order.transfer_limit_seats.exists() or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()):
        raise IllegalTransitionError('折扣店存卡仅支持服务前一次合法改派')
    if (order.funding_terms is not None
            or order.funding_allocations.exists() or order.refund_records.exists() or order.transactions.exists()
            or order.consumption_confirmed_at or has_paid_addons(order)
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        raise IllegalTransitionError('折扣店存卡改派仅支持同店纯卡单陪')
    try:
        payment, card = lock_existing_order_card(order)
        if card.status != card.Status.ACTIVE:
            raise ValueError('原卡状态待核对')
    except ValueError as exc:
        raise IllegalTransitionError(str(exc)) from exc

    old = assignments[0]
    if ((old.provider_id, old.provider_account_id, old.provider_income, old.commission_rate) != (
            order.provider_id, order.provider_account_id, order.provider_income, order.commission_rate)
            or not old.provider_business_cycle
            or not _share_matches(_snapshot(old), old, order.amount, order.original_amount)):
        raise IllegalTransitionError('店存卡服务前改派原分账待核对')

    rate = plan['commission_rate']
    if type(rate) is not int or not 0 <= rate <= 100:
        raise IllegalTransitionError('接替陪玩抽成快照待核对')
    if order.original_amount * rate % 100:
        raise IllegalTransitionError('接替陪玩原价应得无法按当前订单单位入账')
    income = compute_provider_income(order.original_amount, commission_rate=rate)
    if income > order.amount:
        raise IllegalTransitionError('店存卡实付不足以覆盖接替陪玩原价应得，门店补资待核对')
    return income, payment


def verified_card_service_assignment(order, payment, assignments, *, lock=True):
    """Writers hold the tenant order, money and assignment locks. Reports only read."""
    def rows(query):
        return query.select_for_update() if lock else query

    transfers = order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER)
    if (len(assignments) == 1 and not assignments[0].released_at and not transfers.exists()
            and not order.prestart_handoffs.exists() and not order.transfer_limit_seats.exists()):
        return assignments[0]

    error = '店存卡服务前改派原分账待核对'
    if not order.in_service_at:
        raise SettlementError(error)
    handoffs = list(rows(order.prestart_handoffs).order_by('pk')[:3])
    logs = list(rows(transfers).order_by('pk')[:3])
    seats = list(rows(order.transfer_limit_seats).order_by('slot')[:2])
    discounted = order.amount != order.original_amount
    if not 1 <= len(handoffs) <= (1 if discounted else 2) or len(logs) != len(handoffs) or len(seats) != 1:
        raise SettlementError(error)
    seat = seats[0]
    events = list(rows(seat.events).order_by('sequence'))
    by_account = {row.provider_account_id: row for row in assignments}
    initial = by_account.get(seat.initial_account_id)
    current = by_account.get(seat.current_account_id)
    result = payment.request.response['data']
    original_provider = result.get('provider')
    if (seat.slot != 1 or seat.transfer_count != len(handoffs) or len(events) != len(handoffs)
            or not initial or not current or not isinstance(original_provider, dict)
            or (original_provider.get('id'), original_provider.get('account_id'))
                != (initial.provider_id, initial.provider_account_id)
            or (current.provider_id, current.provider_account_id) != (order.provider_id, order.provider_account_id)
            or current.released_at or not current.provider_business_cycle
            or (lock and not ClubAccount.objects.filter(
                pk=current.provider_account_id, account_type=ClubAccount.AccountType.PROVIDER,
                business_cycle=current.provider_business_cycle).exists())):
        raise SettlementError(error)

    account_id = seat.initial_account_id
    participants = {account_id}
    prior = handoffs[0].old_snapshot
    if (not _share_matches(prior, initial, order.amount, order.original_amount)
            or (result.get('commission_type'), result.get('commission_rate'), result.get('expected_income'))
                != (prior['commission_type'], prior['commission_rate'], prior['provider_income'])):
        raise SettlementError(error)
    previous_at = payment.created_at
    current_share = _snapshot(current)
    for sequence, (event, handoff, log) in enumerate(zip(events, handoffs, logs), start=1):
        next_account = handoff.new_provider_id
        reason = f'服务前更换陪玩：{account_id}→{next_account}；{handoff.reason}'[:255]
        if ((event.sequence, event.old_account_id, event.new_account_id) != (sequence, account_id, next_account)
                or handoff.old_provider_id != account_id or next_account == account_id
                or (log.operator_account_id, log.from_status, log.to_status, log.reason)
                    != (handoff.operator_id, Order.Status.GRABBED, Order.Status.GRABBED, reason)
                or not previous_at <= event.created_at <= handoff.created_at <= log.created_at <= order.in_service_at
                or not _share_matches(handoff.old_snapshot, by_account.get(account_id), order.amount, order.original_amount)
                or any(handoff.old_snapshot.get(key) != value for key, value in prior.items())
                or not _share_matches(handoff.new_snapshot, by_account.get(next_account),
                                      order.amount, order.original_amount)
                or ((discounted or not lock) and any('provider_business_cycle' not in snapshot
                                      for snapshot in (handoff.old_snapshot, handoff.new_snapshot)))):
            raise SettlementError(error)
        prior = {key: handoff.new_snapshot.get(key) for key in current_share}
        previous_at = log.created_at
        account_id = next_account
        participants.add(account_id)

    if (account_id != current.provider_account_id or set(by_account) != participants or prior != current_share
            or (discounted and (current.provider_income != order.provider_income or current.provider_income > order.amount
                or (order.commission_override and current.commission_rate != result['commission_rate'])))
            or any(row is not current and (not row.released_at or row.released_at > order.in_service_at
                   or row.settled_at or row.settlement_base or row.provider_income or row.commission_fixed)
                   for row in assignments)
            or order.provider_reports.exclude(provider_id=current.provider_id,
                provider_account_id=account_id, amount=current.settlement_base, payout_amount=current.provider_income,
                commission_rate=current.commission_rate).exists()
            or order.transactions.filter(tx_type='INCOME').exclude(wallet__user_id=current.provider_id,
                                                                  wallet__account_id=account_id).exists()):
        raise SettlementError(error)
    return current
