"""本店权益写入只允许继承未受影响的历史取证，不能继承结算或平台授权。"""
from contextlib import contextmanager

from users.receipt_usage_guard import history_reads, preserve_sources, transfer_proofs


def _benefit_insert(row, order):
    from .models import (AchievementLicenseEvent, ConsumptionConfirmation, EarnedAchievement, LicenseRefundVipDecision,
                         PointLedger, TransferRefundPointsConsumptionEvidence)

    if type(row) is EarnedAchievement:
        event = row._state.fields_cache.get('source_event')
        return (event is not None and event._state.db == order._state.db and event.order_id == order.pk
                and event.account_id == row.account_id == order.customer_account_id
                and event.business_cycle == row.business_cycle == order.business_cycle)
    if type(row) is TransferRefundPointsConsumptionEvidence:
        return (row.manifest_id is not None and row.account_id == order.customer_account_id
                and row.manifest.order_id == order.pk)
    if type(row) not in (AchievementLicenseEvent, ConsumptionConfirmation, LicenseRefundVipDecision, PointLedger):
        return False
    if row.order_id != order.pk or row.account_id != order.customer_account_id:
        return False
    return type(row) is not PointLedger or (
        row.kind == 'CONSUMPTION' and row.event_key == f'order:{order.pk}:points')


@contextmanager
def posting_benefits(order):
    from .models import MemberProfile

    state = history_reads.get()
    if (not transfer_proofs() or state.order_id != order.pk or state.connection.alias != order._state.db
            or state.capability[5] != 'settlement'):
        yield
        return
    profile_id = MemberProfile.objects.filter(account_id=order.customer_account_id).values_list('pk', flat=True).first()
    updates = {
        type(order): (order.pk, {'funding_award_refunded_principal', 'funding_benefits_resolved_at', 'consumption_confirmed_at'}),
        MemberProfile: (profile_id, {'points_balance', 'updated_at'}),
    }
    with preserve_sources(insert=lambda row: _benefit_insert(row, order), updates=updates) as unchanged:
        yield unchanged
