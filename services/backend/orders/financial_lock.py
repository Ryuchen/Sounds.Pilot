"""Serialize cross-wallet order money operations before any wallet/profile lock.

An order's customer may be another order's inviter, so a customer-first lock
cannot be globally sorted. This short transaction mutex removes that cycle.
Single-wallet withdrawal/release operations never acquire or wait on this row.
"""
from django.conf import settings

from stores.db import transaction
from .models import OrderFinancialLock


def lock_payroll_if_enabled():
    """在原付款或退款入口取得共享锁，不能推迟到订单或钱包加锁之后。"""
    if getattr(settings, 'PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED', False):
        from console.payroll_event_barrier import lock_payment_refund_events
        lock_payment_refund_events()


def lock_order_money():
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('订单资金互斥必须在业务事务内')
    OrderFinancialLock.objects.select_for_update().get_or_create(pk=1)


def lock_existing_order_money():
    """Read paths must not create a mutex if accounting evidence is missing."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('订单资金互斥必须在业务事务内')
    if not OrderFinancialLock.objects.select_for_update().filter(pk=1).exists():
        from .settlement import SettlementError
        raise SettlementError('订单资金互斥记录缺失，请联系管理员核对')
