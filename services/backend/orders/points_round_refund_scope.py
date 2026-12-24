"""Order and receipt locks for a later points-refund operation."""
from contextlib import contextmanager
from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import ValidationError
from stores.context import current_store
from stores.db import transaction


@contextmanager
def locked(order_id, *, phase='refund', read_only=False, extra_receipt_id=None, allocation_request_key=None):
    from .models import Order, OrderPointsFundingAllocation
    from .financial_lock import lock_order_money, lock_existing_order_money
    from .points_business_access import _bind
    from .points_round_funding import current_locked
    from users.models import PassRefundRepaymentReceipt
    connection, store = transaction.get_connection(), current_store()
    if (not connection.in_atomic_block or connection.vendor != 'mysql' or not store
            or store.database_alias != connection.alias
            or getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is not True
            or phase not in ('refund', 'settlement', 'report') or (read_only and phase == 'refund')):
        raise ValidationError('多轮退款须在本店资金事务中办理')
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order or order.refund_records.count() < 3:
        raise ValidationError('多轮退款原订单或历史轮次缺失')
    if read_only:
        from .settlement import SettlementError
        try:
            lock_existing_order_money()
        except SettlementError as exc:
            raise ValidationError(str(exc)) from exc
    else:
        lock_order_money()
    receipt_ids = set(OrderPointsFundingAllocation.objects.filter(
        Q(redemption__order=order) | Q(service_order=order)).values_list('receipt_id', flat=True))
    if extra_receipt_id is not None:
        if phase != 'settlement' or read_only or type(extra_receipt_id) is not int or extra_receipt_id <= 0:
            raise ValidationError('多轮退款新增补资的到账凭证无效')
        receipt_ids.add(extra_receipt_id)
    receipts = list(PassRefundRepaymentReceipt.objects.select_for_update().filter(pk__in=receipt_ids).order_by('pk'))
    if len(receipts) != len(receipt_ids):
        raise ValidationError('多轮退款到账凭证缺失')
    with _bind(phase='refund', kind='transfer', order_id=order.pk,
               account_id=order.customer_account_id, service_id=order.service_id):
        replay = None
        if extra_receipt_id is not None and allocation_request_key:
            from .points_funding_write import has_allocation_replay
            if has_allocation_replay(order, extra_receipt_id, allocation_request_key):
                replay = (allocation_request_key, extra_receipt_id)
        from .points_addon_receipt_usage import reuse_history_locked
        with reuse_history_locked(order, receipt_ids, replay_releases=True):
            state = current_locked(order, allocation_replay=replay)
            if phase == 'report':
                from .settlement import SettlementError
                from django.core.exceptions import ValidationError as DjangoValidationError
                try:
                    if state['round'].previous_id:
                        from .points_round_receipt_usage import verify_locked
                        verify_locked(state['round'])
                    else:
                        from .points_round_settlement_plan import prepare_locked
                        prepare_locked(order.pk, allow_finalized=bool(order.settled_at), funding_only=True,
                                       third_only=True)
                except (SettlementError, DjangoValidationError) as exc:
                    raise ValidationError('多轮退款报单资金凭证待核对') from exc
            if phase == 'refund':
                yield order
                return
        with (_bind(phase=phase, kind='transfer', order_id=order.pk,
                    account_id=order.customer_account_id, service_id=order.service_id),
              reuse_history_locked(order, receipt_ids, replay_releases=True)):
            yield order
