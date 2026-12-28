"""Internal ledger primitives for offline pass-refund repayment.

The platform checks the finance grant, store scope and receipt identity before
invoking these functions. Receipt and allocation amounts use integer RMB fen.
"""
from datetime import datetime

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import F, Q, Sum
from django.utils import timezone

from stores.context import current_store
from stores.db import connection, transaction
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_FEN, LEGACY_COIN_UNITS, convert_coin_units
from .models import PassRefundRepaymentAllocation, PassRefundRepaymentReceipt, ProviderPassRefund
from common import db_schema


PRECISE_REFUND_FUNDING = (Q(provider_transaction__coin_units_per_coin=COIN_HUNDREDTHS)
                          | Q(shop_transaction__coin_units_per_coin=COIN_HUNDREDTHS)
                          | Q(funded_tail_hundredths__gt=0)
                          | ~Q(provider_transaction__amount=F('amount')))
REFUND_FUNDING_LINKS = ('provider_transaction__wallet', 'purchase__transaction',
                        'shop_transaction__wallet__user', 'shop_transaction__reversal_of')


def verify_refund_funding(refund):
    returned, debit = refund.provider_transaction, refund.shop_transaction
    if (returned.coin_units_per_coin == LEGACY_COIN_UNITS
            and (debit is None or debit.coin_units_per_coin == LEGACY_COIN_UNITS)
            and not refund.funded_tail_hundredths):
        if returned.amount != refund.amount or (debit and debit.amount != -refund.funded_amount):
            raise ValidationError('通行证原退款流水单位或金额待核对')
        return

    purchase = refund.purchase
    payment = purchase.transaction
    if (returned.coin_units_per_coin != COIN_HUNDREDTHS or returned.tx_type != Transaction.TxType.PASS_PURCHASE
            or returned.amount != refund.amount * COIN_HUNDREDTHS_PER_FEN or returned.reversal_of_id != payment.pk
            or returned.wallet_id != payment.wallet_id or returned.wallet.account_id != refund.account_id
            or returned.wallet.user_id != purchase.provider_id or refund.account_id != purchase.account_id
            or purchase.paid_amount != refund.amount or payment.tx_type != Transaction.TxType.PASS_PURCHASE
            or payment.amount != -convert_coin_units(refund.amount, LEGACY_COIN_UNITS, payment.coin_units_per_coin)
            or returned.created_at < payment.created_at or any(tx.order_id or tx.status != Transaction.Status.SUCCESS
                or tx.balance_after != tx.balance_before + tx.amount for tx in (payment, returned))):
        raise ValidationError('通行证原付款或退款流水待核对')
    funded = refund.funded_coin_hundredths
    debit_ids = list(Transaction.objects.filter(external_tx_id=returned.tx_no, tx_type=Transaction.TxType.PASS_INCOME,
        amount__lt=0, status=Transaction.Status.SUCCESS).values_list('pk', flat=True)[:2])
    if debit_ids != ([debit.pk] if debit else []):
        raise ValidationError('通行证门店出资关联待核对')
    if debit is None and not funded:
        return
    source = debit.reversal_of if debit else None
    if (not debit or not funded or not source or debit.coin_units_per_coin != COIN_HUNDREDTHS
            or debit.amount != -funded or debit.external_tx_id != returned.tx_no or debit.created_at < returned.created_at
            or debit.wallet.account_id or not debit.wallet.user_id
            or debit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
            or source.coin_units_per_coin != payment.coin_units_per_coin or source.wallet_id != debit.wallet_id
            or source.amount != -payment.amount or source.external_tx_id != payment.tx_no
            or not payment.created_at <= source.created_at <= debit.created_at
            or any(tx.order_id or tx.tx_type != Transaction.TxType.PASS_INCOME or tx.status != Transaction.Status.SUCCESS
                   or tx.balance_after != tx.balance_before + tx.amount for tx in (source, debit))):
        raise ValidationError('通行证门店实际出资流水待核对')


def _context(actor, request_key=None):
    if current_store() is None:
        raise ValidationError('必须指定门店上下文')
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 64:
        raise ValidationError('缺少操作人')
    if request_key is not None and (not isinstance(request_key, str) or not request_key.strip() or len(request_key) > 64):
        raise ValidationError('缺少有效请求编号')


def _amount(value):
    if type(value) is not int or not 0 < value <= 2147483647:
        raise ValidationError('金额必须为正整数记账单位')


def points_funding_table_exists():
    # Older installations lack this table; once present, errors reading it
    # must propagate rather than silently making its allocations disappear.
    from orders.models import OrderPointsFundingAllocation
    with connection.cursor() as cursor:
        tables = db_schema.table_names(connection, cursor)
    if OrderPointsFundingAllocation._meta.db_table in tables:
        return True
    # A missing table is only compatible with databases that have not applied
    # this migration. Otherwise treating missing records as zero could spend
    # funds already allocated to points orders.
    from stores.context import current_database
    recorder = MigrationRecorder.Migration.objects.using(current_database())
    if 'django_migrations' not in tables or recorder.filter(app='orders', name='0124_orderpointsfundingallocation').exists():
        raise DatabaseError('积分补资分配表缺失，须先核对数据库')
    return False


def register_receipt(*, actor, request_key, external_reference, amount, received_at, evidence):
    _context(actor, request_key)
    _amount(amount)
    if (not isinstance(external_reference, str) or not external_reference.strip() or len(external_reference) > 128
            or not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 4000
            or not isinstance(received_at, datetime) or timezone.is_naive(received_at)):
        raise ValidationError('请填写到账时间、凭证和外部流水号')
    external_reference, evidence = external_reference.strip(), evidence.strip()
    with transaction.atomic():
        existing = PassRefundRepaymentReceipt.objects.filter(request_key=request_key).first()
        if existing:
            if (existing.external_reference, existing.amount, existing.received_at, existing.evidence, existing.registered_by) != (
                    external_reference, amount, received_at, evidence, actor):
                raise ValidationError('请求编号已用于其他到账记录')
            return existing
        if PassRefundRepaymentReceipt.objects.filter(external_reference=external_reference).exists():
            raise ValidationError('该门店已登记此外部流水号')
        return PassRefundRepaymentReceipt.objects.create(request_key=request_key, external_reference=external_reference,
            amount=amount, received_at=received_at, evidence=evidence, registered_by=actor)


def verify_receipt(*, actor, receipt_id):
    _context(actor)
    with transaction.atomic():
        receipt = PassRefundRepaymentReceipt.objects.select_for_update().get(pk=receipt_id)
        if not receipt.verified_at:
            receipt.verified_by, receipt.verified_at = actor, timezone.now()
            receipt.save(update_fields=['verified_by', 'verified_at'])
        if getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is True:
            from .receipt_usage_ledger import initialize_empty_locked
            initialize_empty_locked(receipt.pk)
        return receipt


def allocate(*, actor, request_key, receipt_id, refund_id, amount):
    _context(actor, request_key)
    _amount(amount)
    with transaction.atomic():
        # Lock order is receipt then refund, consistently for every allocation.
        receipt = PassRefundRepaymentReceipt.objects.select_for_update().get(pk=receipt_id)
        if getattr(settings, 'RECEIPT_USAGE_LEDGER_ENABLED', False) is True and receipt.usage_version is None:
            raise ValidationError('到账用途账本尚未建立，请先核对到账')
        from .receipt_usage_guard import isolated_allocation_state_locked
        ledger = isolated_allocation_state_locked(receipt)
        refund = ProviderPassRefund.objects.select_for_update().get(pk=refund_id)
        verify_refund_funding(refund)
        existing_query = PassRefundRepaymentAllocation.objects.filter(request_key=request_key)
        existing = (existing_query.select_for_update() if ledger else existing_query).first()
        if existing:
            if (existing.receipt_id, existing.refund_id, existing.amount, existing.allocated_by) != (
                    receipt_id, refund_id, amount, actor):
                raise ValidationError('请求编号已用于其他核销')
            return existing
        if not receipt.verified_at:
            raise ValidationError('到账尚未核实')
        from .receipt_usage_guard import used_legacy_units
        used = sum(used_legacy_units(ledger)) if ledger else (
            receipt.allocations.aggregate(value=Sum('amount'))['value'] or 0)
        if ledger is None and points_funding_table_exists():
            from orders.points_funding_release import receipt_points_used_locked
            from rest_framework.exceptions import ValidationError as RestValidationError
            try:
                used += receipt_points_used_locked(receipt)
            except RestValidationError as exc:
                raise ValidationError('订单补资释放凭证待核对') from exc
        repaid = (sum(refund.repayment_allocations.select_for_update().values_list('amount', flat=True)) if ledger
                  else refund.repayment_allocations.aggregate(value=Sum('amount'))['value'] or 0)
        if amount > receipt.amount - used:
            raise ValidationError('核销金额超过到账未分配金额')
        if (repaid + amount) * COIN_HUNDREDTHS_PER_FEN > refund.shortfall_coin_hundredths:
            raise ValidationError('核销金额超过退款剩余缺口')
        allocation = PassRefundRepaymentAllocation.objects.create(request_key=request_key, receipt=receipt,
            refund=refund, amount=amount, allocated_by=actor)
        if ledger:
            from .receipt_usage_sources import record_pass_locked, verify_allocations_locked
            record_pass_locked(allocation)
            verify_allocations_locked(receipt.pk)
        return allocation
