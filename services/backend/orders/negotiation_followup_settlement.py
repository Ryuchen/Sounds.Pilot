"""Internal settlement for a completed, linked pair of negotiations.

The settlement entry invokes this for linked receipts. The caller must lock the
order and perform all writes in one tenant transaction. Creating links remains
behind the follow-up execution gate.
"""
from datetime import timedelta
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from stores.db import transaction

from club_accounts.models import LegacyAccountMap
from users.models import EscortProfile
from wallet.models import ProviderReport
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS
from .report_eligibility import assignment_report_error, settlement_wait_reason
from .financial_lock import lock_existing_order_money
from .models import NegotiationFollowupLink
from .negotiation_followup_accounting import verify_followup_accounting, verify_followup_termination
from .settlement import SettlementError


def settle_followup_internal(order, link, *, now=None, trace_id=None):
    """Pay each person's verified net share after their own overlapping clocks."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('追加协商结算必须在门店事务内执行')
    if order.status != order.Status.COMPLETED or not order.completed_at:
        return []
    lock_existing_order_money()
    from .negotiation_settlement import (_check_credit, _verify_settled_assignment, post_negotiated_income,
                                         negotiated_aftersale_start, require_principal_funding_locked)
    from .precise_discount_funding import prelock_receipts, verified_capacity_locked
    from .precise_team_negotiation import required_team_funding, team_rebalances_funding

    prelock_receipts(order)
    link = NegotiationFollowupLink.objects.select_for_update().select_related(
        'previous', 'execution', 'order').get(pk=link.pk)
    if link.order_id != order.pk:
        raise SettlementError('追加协商订单归属待核对')
    try:
        previous_share, current_share = verify_followup_accounting(link)
        verify_followup_termination(link)
    except (ValidationError, ValueError) as exc:
        raise SettlementError('追加协商凭证待核对') from exc
    previous, current = link.previous, link.execution
    precise = link.projected_ledger.get('coin_units_per_coin') == COIN_HUNDREDTHS
    units = COIN_HUNDREDTHS if precise else LEGACY_COIN_UNITS
    clock = None
    if precise:
        from wallet.settlement_clocks import require_clock
        clock = require_clock()
        basis = current.proposal.precise_basis
        if required_team_funding(basis) or team_rebalances_funding(basis):
            from .points_funding_plan import PointsFundingPlanError

            try:
                funding = verified_capacity_locked(order, cutoff=clock.at, staff_agreement=current)
            except (PointsFundingPlanError, ValidationError) as exc:
                raise SettlementError('双陪协商退款后的门店补资待核对') from exc
            if not funding.fully_funded:
                return []
    else:
        from .models import OrderOriginalShareTransfer
        from .points_service_payment import needs_integrated_processing
        if (needs_integrated_processing(order) or order.addon_intents.filter(payment__isnull=False).exists()
                or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
            raise SettlementError('追加协商的积分、加购或转单须按原付款分别核对')
        require_principal_funding_locked(order)
    if (previous.finalized_at or previous.shop_transaction_id or previous.inviter_transaction_id
            or previous.unaffected_report_evidence or current.unaffected_report_evidence
            or order.service_clock_version is None or order.service_aftersale_hours is None
            or order.service_freeze_hours is None or order.service_deposit_percent is None
            or not 0 <= order.service_deposit_percent <= 100):
        raise SettlementError('追加协商结算快照待核对')
    from .services import _credit_wallet, finish_provider_settlement
    from wallet.refund_recovery_order import close_for_zero_negotiated
    pairs = [(previous, previous_share), (current, current_share)]
    rows = list(order.providers.select_for_update().order_by('pk'))
    if len(rows) != 2 or {row.pk for row in rows} != {share.assignment_id for _, share in pairs}:
        raise SettlementError('追加协商陪玩份额待核对')
    reports = {row.provider_account_id:row for row in ProviderReport.objects.select_for_update().filter(order=order)}
    open_cases = list(order.aftersales.filter(status='OPEN'))
    now = clock.at if clock else now or timezone.now()
    if now < order.completed_at:
        return []
    settled_users, settled_accounts = [], []
    for receipt, share in pairs:
        assignment = next(row for row in rows if row.pk == share.assignment_id)
        account_id, user_id = assignment.provider_account_id, assignment.provider_id
        if LegacyAccountMap.objects.filter(account_id=account_id, legacy_user_id=user_id).count() != 1:
            raise SettlementError('陪玩结算身份待核对')
        report = reports.get(account_id)
        if assignment.settled_at:
            _verify_settled_assignment(order, receipt, assignment, share, report)
            continue
        if share.settled_at:
            raise SettlementError('追加协商陪玩结算状态不一致')
        # A post-completion agreement cannot restart B's service-completion
        # clock; the independent first termination retains its original clock.
        if precise:
            aftersale_start = negotiated_aftersale_start(order, receipt, assignment, share)
        else:
            aftersale_start = (order.completed_at if receipt.pk == current.pk
                               and link.projected_ledger.get('completion_evidence') is not None else receipt.accepted_at)
        if settlement_wait_reason(order, report, account_id=account_id, open_cases=open_cases, now=now,
                deadline=aftersale_start + timedelta(hours=order.service_aftersale_hours)):
            continue
        if assignment_report_error(order, report, assignment, now):
            raise SettlementError('陪玩报单或原收益凭证待核对')
        if order.transactions.filter(tx_type='INCOME', status='SUCCESS', wallet__account_id=account_id,
                                     remark=f'订单收入：{order.order_no}').exists():
            raise SettlementError('陪玩已有未关联的收益流水')
        profile = EscortProfile.objects.select_for_update().filter(account_id=account_id, user_id=user_id).first()
        if not profile:
            raise SettlementError('陪玩资料与收益归属不一致')
        if precise:
            from wallet.deposit_amounts import precise_cash_deposit_ready
            from wallet.services import get_wallet
            from .precise_negotiation import verify_precise_refund_report

            verify_precise_refund_report(order, assignment, report, clock)
            wallet = get_wallet(account_id=account_id, user_id=user_id, for_update=True, create=False, bind_missing=False)
            if (not wallet or not wallet.is_active or share.retained_income and not precise_cash_deposit_ready(profile)
                    or (wallet.account_id, wallet.user_id, wallet.coin_units_per_coin) != (account_id, user_id, units)
                    or assignment.provider_business_cycle != assignment.provider_account.business_cycle):
                raise SettlementError('追加协商的百分位钱包、押金或账号周期待核对')
        income = post_negotiated_income(order, assignment, profile, share.retained_income, units, now, clock, trace_id)
        if precise:
            from wallet.settlement_clocks import record
            record(order, 'PRECISE_SHARE', receipt.proposal.precise_basis['share_id'], 'PERSON', clock)
        share.settled_at = now; share.income_transaction = income
        share.settled_report = report; share.report_submitted_at = report.submitted_at
        share.save(update_fields=['settled_at', 'income_transaction', 'settled_report', 'report_submitted_at'])
        retained = (receipt.proposal.precise_basis or {}).get('team', {}).get('retained_addon')
        if retained and receipt.pk == current.pk:
            from .platform_service_fee import record_team_addon_fee
            from .precise_addon import post_addon
            from .precise_team_retained_addon import posting_line, retained_parts

            parts = retained_parts(retained)
            for terms in parts:
                if terms['provider_id'] == account_id:
                    addon = post_addon(order, order.precise_settlement, posting_line(order, terms), report, trace_id,
                                       share=assignment, settled_at=now, multiple=len(parts) > 1, posting_clock=clock)
                    record_team_addon_fee(order, addon)
        if not income:
            close_for_zero_negotiated(profile, share)
        settled_users.append(user_id); settled_accounts.append(account_id)
    if settled_users:
        finish_provider_settlement(order, settled_users, settled_accounts)
    if not open_cases and all(row.settled_at for row in rows):
        inviter_income = link.projected_ledger['inviter_income_units']
        store_income = link.projected_ledger['store_income_units']
        if current.finalized_at or order.settled_at:
            if current.finalized_at != order.settled_at:
                raise SettlementError('追加协商订单最终结算状态不一致')
            if precise:
                return settled_users
            _check_credit(current.shop_transaction, order=order, amount=store_income, kind='SHOP_INCOME', platform=True)
            for receipt in (previous, current):
                _check_credit(receipt.rounding_transaction, order=order, amount=receipt.rounding_to_store_units,
                              kind='SHOP_INCOME', platform=True)
            _check_credit(current.inviter_transaction, order=order, amount=inviter_income,
                          account_id=order.inviter_account_id, user_id=order.inviter_id)
        else:
            if order.transactions.filter(Q(tx_type='SHOP_INCOME') | Q(tx_type='INCOME', remark=f'推荐分佣：{order.order_no}'),
                                         status='SUCCESS', reversal_of__isnull=True).exists():
                raise SettlementError('门店或推荐收益已有未关联流水')
            if inviter_income and not (order.inviter_id or order.inviter_account_id):
                raise SettlementError('推荐收益身份待核对')
            current.inviter_transaction = _credit_wallet(order=order, amount=inviter_income, tx_type='INCOME',
                remark=f'推荐分佣：{order.order_no}', event='order.settle.inviter', trace_id=trace_id,
                account_id=order.inviter_account_id, user_id=order.inviter_id)
            if current.inviter_transaction and current.inviter_transaction.wallet.account_id:
                from club_accounts.models import ClubAccount
                if ClubAccount.objects.filter(pk=current.inviter_transaction.wallet.account_id,
                        account_type=ClubAccount.AccountType.BOSS).exists():
                    from engagement.models import PointFundingLot
                    PointFundingLot.objects.create(account_id=current.inviter_transaction.wallet.account_id,
                        source_key=f'negotiation-referral:{current.pk}', kind=PointFundingLot.Kind.PREPAID,
                        remaining=inviter_income)
            current.shop_transaction = _credit_wallet(order=order, amount=store_income, tx_type='SHOP_INCOME',
                remark=f'平台收入：{order.order_no}', event='order.settle.platform', trace_id=trace_id, platform=True,
                coin_units_per_coin=units, posting_clock=clock)
            for receipt in (previous, current):
                receipt.rounding_transaction = _credit_wallet(order=order, amount=receipt.rounding_to_store_units,
                    tx_type='SHOP_INCOME', remark=f'退款取整差额：{order.order_no}（协商 {receipt.pk}）',
                    event='order.settle.rounding', trace_id=trace_id, platform=True)
                receipt.save(update_fields=['rounding_transaction'])
            current.finalized_at = now
            current.save(update_fields=['inviter_transaction', 'shop_transaction', 'finalized_at'])
            order.settled_at = now; order.save(update_fields=['settled_at'])
            if precise:
                from wallet.settlement_clocks import record
                from .platform_service_fee import record_at_settlement

                record(order, 'PRECISE_REFUND', current.pk, 'FINALIZE', clock)
                verify_followup_accounting(link)
                if (current.proposal.precise_basis or {}).get('team'):
                    record_at_settlement(order, order.precise_settlement.payment, now,
                                         prior_refunds=(previous.refund, current.refund))
    return settled_users
