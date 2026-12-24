"""逐段结算的已付凭证。写入快照和历史核验共用字段，所有查询沿用调用方的店库和事务。"""
from datetime import timedelta

from django.conf import settings
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from .settlement import SettlementError


def person_snapshot(row):
    return {'id': row.pk, 'account_id': row.account_id, 'amount': row.amount,
            'segment_ids': row.segment_ids, 'report_versions': row.report_versions,
            'income_transaction_id': row.income_transaction_id, 'deposit_debit_id': row.deposit_debit_id,
            'deposit_credit_id': row.deposit_credit_id, 'settled_at': row.settled_at.isoformat()}


def addon_snapshot(row):
    return {'id': row.pk, 'payment_id': row.payment_id, 'segment_id': row.segment_id,
            'account_id': row.segment.provider_account_id, 'amount': row.amount,
            'report_id': row.report_id, 'income_transaction_id': row.income_transaction_id,
            'settled_at': row.settled_at.isoformat() if row.settled_at else None}


def paid_rows(manifest_id, **scope):
    from .models import OrderSegmentPersonSettlement
    return list(OrderSegmentPersonSettlement.objects.filter(manifest_id=manifest_id, **scope)
                .select_related('income_transaction__wallet', 'deposit_debit__wallet', 'deposit_credit__wallet__user')
                .prefetch_related('income_transaction__reversals', 'deposit_debit__reversals', 'deposit_credit__reversals')
                .order_by('pk'))


def reports_for(order, rows, *, error, message):
    from wallet.settlement_clocks import require_clock
    from .segment_settlement import _reports_by_account
    try:
        return _reports_by_account(order, rows, require_clock())
    except SettlementError as exc:
        raise error(message) from exc


def verify_report_times(order, row, *, error, message):
    for report in row.report_versions:
        submitted = parse_datetime(report.get('submitted_at') or '')
        reviewed = parse_datetime(report.get('reviewed_at') or '')
        if (not submitted or not reviewed or reviewed < submitted or reviewed > row.settled_at
                or order.service_freeze_hours is None
                or submitted + timedelta(hours=order.service_freeze_hours) > row.settled_at):
            raise error(message)


def verify_historical_people(order, snapshot, cutoff, *, label, start_for, affected=()):
    from wallet.models import Transaction
    from .segment_settlement import _valid_tx

    rows = paid_rows(snapshot['manifest_id'], manifest__order=order, settled_at__lte=cutoff)
    person_label = '已付退款人员' if label == '已付退款' else f'{label}已付人员'
    if [row.pk for row in rows] != [item.get('id') for item in snapshot['people']]:
        raise ValidationError('已付退款人员清单不完整' if label == '已付退款' else f'{person_label}不完整')
    people = {item['account_id']: item for item in snapshot['plan'].get('people', [])}
    for row, saved in zip(rows, snapshot['people']):
        person = people.get(row.account_id)
        start = start_for(row)
        if (not row.settled_at or person_snapshot(row) != saved or not person or row.account_id in affected
                or person.get('income') != row.amount or person.get('segment_ids') != row.segment_ids
                or not start or order.service_aftersale_hours is None or row.settled_at < order.completed_at
                or row.settled_at < start + timedelta(hours=order.service_aftersale_hours)):
            raise ValidationError(f'{person_label}收益异常')
    reports = reports_for(order, rows, error=ValidationError, message=f'{label}报单凭证异常')
    for row in rows:
        if reports[row.account_id] != row.report_versions:
            raise ValidationError(f'{label}报单版本异常')
        verify_report_times(order, row, error=ValidationError,
                            message='已付退款报单时间异常' if label == '已付退款' else f'{label}报单时钟异常')
        if row.amount:
            if (not _valid_tx(row.income_transaction, order=order, account_id=row.account_id,
                    amount=row.amount, kind=Transaction.TxType.INCOME)
                    or not row.income_transaction.created_at or row.income_transaction.created_at > row.settled_at):
                raise ValidationError('首次退款前已付收益流水异常' if label == '首次退款前' else f'{label}收益流水异常')
        elif row.income_transaction_id:
            raise ValidationError('零收益已付人员存在流水' if label == '首次退款前' else '零收益人员存在收益流水')
        debit, credit = row.deposit_debit, row.deposit_credit
        if bool(debit) != bool(credit):
            raise ValidationError(f'{label}押金流水缺少配对')
        if debit and (not _valid_tx(debit, order=order, account_id=row.account_id,
                amount=debit.amount, kind=Transaction.TxType.DEPOSIT)
                or not -row.amount <= debit.amount < 0 or credit.order_id != order.pk
                or credit.tx_type != Transaction.TxType.DEPOSIT_INCOME or credit.status != 'SUCCESS'
                or not credit.wallet.user_id or credit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                or credit.amount != -debit.amount or credit.balance_after != credit.balance_before + credit.amount
                or not debit.created_at or debit.created_at > row.settled_at
                or not credit.created_at or credit.created_at > row.settled_at
                or credit.reversal_of_id or credit.reversals.exists()):
            raise ValidationError(f'{label}押金流水异常')
    return rows
