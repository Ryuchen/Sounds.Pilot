"""Enforce two committed handoffs per purchased participant seat."""
from stores.db import transaction

from .models import OrderParticipationSegment, OrderTransferSeat, OrderTransferSeatEvent
from .state_machine import IllegalTransitionError
from common import db_schema


def verified_terminated_segment(order, execution):
    """Identify the original segment ended by a verified positive pre-transfer refund."""
    account_id, = execution.proposal.affected_accounts
    error = '协商终止席位与原履约记录不一致，请先核对'
    share = execution.shares.filter(account_id=account_id).first()
    ended = execution.accepted_at
    if (execution.refund.order_id != order.pk or execution.completed_by_negotiation or not share
            or not order.providers.filter(pk=share.assignment_id, provider_account_id=account_id,
                                          released_at=ended).exists()):
        raise IllegalTransitionError(error)
    closed = list(OrderParticipationSegment.objects.filter(attribution__order=order,
        provider_account_id=account_id, accepted_at__lt=ended, released_at=ended, started_at__lte=ended))
    if len(closed) != 1 or order.work_stints.filter(account_id=account_id,
            started_at=closed[0].started_at, released_at=ended).count() != 1:
        raise IllegalTransitionError(error)
    return closed[0]


def _terminated_team_seats(order, rows, closed):
    from .models import OrderOriginalShareTransfer

    error = '协商终止席位与原履约记录不一致，请先核对'
    segments = OrderParticipationSegment.objects.filter(attribution__order=order)
    from .points_transfer_refund_access import permits
    points = permits(order, phase='transfer') and order.refund_records.count() >= 3
    originals = segments.filter(accepted_at__lt=closed.released_at)
    if points:
        originals = originals.filter(original_transfer_in__isnull=True)
    original = list(originals.order_by('slot'))
    active = list(segments.filter(released_at__isnull=True))
    if (len(rows) != 1 or len(active) != 1 or [segment.slot for segment in original] != [1, 2]
            or active[0].provider_account_id != rows[0].provider_account_id):
        raise IllegalTransitionError(error)
    surviving = active[0]
    if ((not points and closed not in original) or {closed.slot, surviving.slot} != {1, 2}
            or list(order.work_stints.filter(released_at__isnull=True).values_list('account_id', 'started_at'))
                != [(surviving.provider_account_id, surviving.started_at)]):
        raise IllegalTransitionError(error)
    initial_accounts = {segment.slot: segment.provider_account_id for segment in original}
    current_accounts = {closed.slot: closed.provider_account_id, surviving.slot: surviving.provider_account_id}
    changes = OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order)
    history = list(changes.order_by('created_at', 'pk').values_list(
        'previous_segment__slot', 'previous_segment__provider_account_id', 'next_segment__provider_account_id'))
    if not points and any(slot != surviving.slot for slot, _, _ in history):
        raise IllegalTransitionError(error)
    return initial_accounts, current_accounts, history


def record_locked(order, commands, *, terminated_segment=None):
    """Caller holds the order lock; all changes roll back with the transfer."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('转单上限必须在订单事务内核对')
    connection = transaction.get_connection()
    with connection.cursor() as cursor:
        tables = set(db_schema.table_names(connection, cursor))
    if not {OrderTransferSeat._meta.db_table, OrderTransferSeatEvent._meta.db_table} <= tables:
        raise IllegalTransitionError('转单次数记录尚未就绪，请联系管理员')
    from .team_rules import required_team_size
    rows = list(order.providers.select_for_update().filter(released_at__isnull=True).order_by('pk'))
    active = [row.provider_account_id for row in rows]
    team_size = required_team_size(order)
    expected_active = 1 if terminated_segment is not None else team_size
    if (len(active) != expected_active or len(set(active)) != len(active)
            or any(not account for account in active)):
        raise IllegalTransitionError('订单席位与陪玩记录不一致，请先核对')
    if (not commands or len({old for old, _ in commands}) != len(commands)
            or len({new for _, new in commands}) != len(commands)
            or any(type(old) is not int or type(new) is not int or old not in active or new in active
                   or old == new for old, new in commands)):
        raise IllegalTransitionError('转单席位或接替陪玩已变化，请刷新后核对')
    initial_accounts = current_accounts = dict(enumerate(active, start=1))
    if terminated_segment is not None:
        if team_size != 2:
            raise IllegalTransitionError('协商终止席位仅适用于双陪订单')
        initial_accounts, current_accounts, history = _terminated_team_seats(order, rows, terminated_segment)
        if any(new in current_accounts.values() for _, new in commands):
            raise IllegalTransitionError('接替陪玩已占用原订单席位')
    seats = list(OrderTransferSeat.objects.select_for_update().filter(order=order).order_by('slot'))
    if not seats:
        from .models import OrderOriginalShareTransfer, OrderPrestartHandoff, OrderStatusLog
        if (OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
                or OrderPrestartHandoff.objects.filter(order=order).exists()
                or OrderStatusLog.objects.filter(order=order, action=OrderStatusLog.Action.TRANSFER).exists()):
            raise IllegalTransitionError('订单已有未核对转单记录，请先联系管理员')
        seats = [OrderTransferSeat.objects.create(order=order, slot=slot, initial_account_id=account,
                                                  current_account_id=account)
                 for slot, account in initial_accounts.items()]
    if (len(seats) != team_size
            or {seat.current_account_id for seat in seats} != set(current_accounts.values())):
        raise IllegalTransitionError('订单转单席位记录异常，请先核对')
    if terminated_segment is not None and (
            {seat.slot: seat.initial_account_id for seat in seats} != initial_accounts
            or {seat.slot: seat.current_account_id for seat in seats} != current_accounts):
        raise IllegalTransitionError('订单转单席位与原履约席位不一致，请先核对')
    for seat in seats:
        events = list(seat.events.select_for_update().order_by('sequence'))
        current = seat.initial_account_id
        for sequence, event in enumerate(events, start=1):
            if event.sequence != sequence or event.old_account_id != current or event.new_account_id == current:
                raise IllegalTransitionError('订单转单次数凭证异常，请先核对')
            current = event.new_account_id
        if len(events) != seat.transfer_count or current != seat.current_account_id:
            raise IllegalTransitionError('订单转单次数凭证异常，请先核对')
        if terminated_segment is not None and (
                [(seat.slot, event.old_account_id, event.new_account_id) for event in events]
                != [entry for entry in history if entry[0] == seat.slot]):
            raise IllegalTransitionError('订单转单次数与原履约记录不一致，请先核对')
    by_account = {seat.current_account_id:seat for seat in seats}
    created_events = []
    for old, new in commands:
        seat = by_account[old]
        if seat.transfer_count >= 2:
            raise IllegalTransitionError('该席位已转单两次，不能继续更换陪玩')
        sequence = seat.transfer_count + 1
        created_events.append(OrderTransferSeatEvent.objects.create(
            seat=seat, sequence=sequence, old_account_id=old, new_account_id=new))
        seat.transfer_count = sequence; seat.current_account_id = new
        seat.save(update_fields=['transfer_count', 'current_account'])
    return created_events
