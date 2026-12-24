"""已锁定订单和售后后，按双方确认的方案入账。"""
from rest_framework.exceptions import ValidationError

from .negotiation_posting import debit_provider_locked


def post_locked(order, case, proposal_id, *, operator, legacy_operator, request_id, later):
    from django.utils import timezone
    from club_accounts.models import LegacyAccountMap
    from .models import NegotiationProposal, OrderRefund, PointsFollowupTransferRevision
    from .negotiation_proposals import _verified, _decisions
    from .points_negotiation_preview import asset_terms, verified_asset_terms
    from .points_negotiation_execution import post_points_refund_locked
    from .points_transfer_refund_evidence import digest as transfer_digest
    from .points_round_refund_release import record_locked as record_release

    if legacy_operator is not None and not LegacyAccountMap.objects.select_for_update().filter(
            account=operator, legacy_user_id=legacy_operator.pk).exists():
        raise ValidationError('退款经办人的业务账号与历史身份不一致')
    proposal = NegotiationProposal.objects.select_for_update().filter(pk=proposal_id, case=case).first()
    if not proposal:
        raise ValidationError('退款方案不存在')
    if OrderRefund.objects.filter(order=order, client_request_id=request_id).exists():
        raise ValidationError('操作凭证已用于其他退款')
    latest = NegotiationProposal.objects.select_for_update().filter(case=case).order_by('-version').first()
    if not latest or latest.pk != proposal.pk or proposal.status != 'ACCEPTED':
        raise ValidationError('第三轮退款方案尚未由双方确认或已更新')
    _verified(case, proposal)
    _decisions(case, proposal, lock=True)
    from .points_round_refund_preview import _plan_locked
    calculation, before_state = _plan_locked(order, case, refund_equivalent_units=proposal.refund_units, later=later)
    if (calculation['provider_terms'] != proposal.provider_terms
            or asset_terms(calculation) != verified_asset_terms(proposal)
            or calculation['shortfall_units']):
        raise ValidationError('第三轮确认金额或可用资金已变化')
    if calculation['deposit_units']:
        from wallet.refund_deposit import enabled as deposit_enabled
        from wallet.refund_recovery_order import enabled as recovery_enabled
        if not deposit_enabled() or not recovery_enabled():
            raise ValidationError('第三轮退款押金扣款尚未启用')
    transfer = PointsFollowupTransferRevision.objects.select_for_update().select_related(
        'transfer__next_segment__attribution').get(pk=calculation['prior_version_id'], order=order)
    if later:
        from .points_transfer_refund_evidence import _facts
        facts = _facts(order)
    else:
        facts = transfer.snapshot['facts']
    participants = {'facts': facts, 'digest': transfer_digest(facts)}
    posting = post_points_refund_locked(order, proposal, calculation, participants, operator=operator,
        legacy_operator=legacy_operator, request_id=request_id, created_at=timezone.now())
    refund = posting.points_refund.refund
    _post_round_shares(order, posting, refund, calculation, operator, legacy_operator, later_round=later)
    record_release(order, posting, calculation, transfer_revision=transfer, before_state=before_state)
    return posting


def _post_round_shares(order, posting, refund, calculation, operator, legacy_operator, *, later_round):
    """Post each confirmed provider's actual pending, wallet and deposit use."""
    from .models import OrderProvider, OrderParticipationSegment, OrderAddonPayment, PointsNegotiationPostingShare
    from .negotiation_models import PointsNegotiationSegmentDeduction, PointsNegotiationAddonDeduction
    if later_round:
        from .points_third_addon_responsibilities import current as current_responsibilities
        recoveries = calculation['provider_recoveries']
    else:
        from .addon_handover import current_responsibilities
        recoveries = [calculation]
    from .addon_payment import verify_receipt, verify_order_debit_links
    from users.models import EscortProfile
    from wallet.services import get_wallet, WalletAddressingError

    terms = posting.proposal.provider_terms
    main, addons = calculation.get('segment_pending_plan'), calculation.get('addon_pending_plan', [])
    if (not isinstance(recoveries, list) or not recoveries or not isinstance(terms, list)
            or not isinstance(main, list) or not isinstance(addons, list)
            or [r.get('account_id') for r in recoveries] != sorted(set(r.get('account_id') for r in recoveries))
            or {r['account_id'] for r in recoveries} != {t.get('account_id') for t in terms}
            or {r['account_id'] for r in recoveries} != set(posting.proposal.affected_accounts)):
        raise ValidationError('多轮退款逐人承担计划异常')
    for field in ('pending_units', 'wallet_units', 'deposit_units', 'shortfall_units'):
        if any(type(r.get(field)) is not int or r[field] < 0 for r in recoveries) or sum(r[field] for r in recoveries) != calculation[field]:
            raise ValidationError('多轮退款逐人资金合计异常')
    accounts = set(posting.proposal.affected_accounts)
    if any(not isinstance(item, dict) or type(item.get('segment_id')) is not int
           or type(item.get('amount')) is not int or item['amount'] <= 0 for item in main + addons):
        raise ValidationError('多轮退款逐段承担金额异常')
    if any(item.get('account_id') not in accounts or not later_round and item['segment_id'] != calculation['segment_id']
           for item in main):
        raise ValidationError('主单逐段承担范围异常')
    seen = set()
    for item in addons:
        if (set(item) != {'payment_id', 'segment_id', 'addon_share_id', 'income_before', 'amount'}
                or type(item['payment_id']) is not int or item['payment_id'] <= 0
                or type(item['income_before']) is not int or item['income_before'] < item['amount']
                or (item['addon_share_id'] is not None and
                    (type(item['addon_share_id']) is not int or item['addon_share_id'] <= 0))):
            raise ValidationError('加购承担份额异常')
        key = (item['payment_id'], item['segment_id'], item['addon_share_id'])
        if key in seen:
            raise ValidationError('加购承担份额重复')
        seen.add(key)
    segment_ids = {item['segment_id'] for item in main + addons}
    segments = {s.pk: s for s in OrderParticipationSegment.objects.select_for_update().filter(
        pk__in=segment_ids, attribution__order=order)}
    if set(segments) != segment_ids or any(s.provider_account_id not in accounts for s in segments.values()):
        raise ValidationError('多轮退款承担段不属于本单')
    payments = {}
    if 'addon_pending_plan' in calculation:
        verify_order_debit_links(order, table_exists=True, lock=True)
        for payment in OrderAddonPayment.objects.select_for_update().filter(
                pk__in={item['payment_id'] for item in addons}, intent__order=order).order_by('pk'):
            verify_receipt(payment)
            _, rows = current_responsibilities(payment, lock=True, with_share_id=True)
            payments[payment.pk] = payment, rows
    for recovery in recoveries:
        account = recovery['account_id']
        matching_terms = [t for t in terms if t.get('account_id') == account]
        assignment_query = OrderProvider.objects.select_for_update().filter(
            order=order, provider_account_id=account, settled_at__isnull=True)
        if not later_round or order.status != order.Status.COMPLETED:
            assignment_query = assignment_query.filter(released_at__isnull=True)
        assignments = list(assignment_query)
        if len(matching_terms) != 1 or len(assignments) != 1 or recovery['shortfall_units']:
            raise ValidationError('多轮退款本人方案或履约席位异常')
        term, assignment = matching_terms[0], assignments[0]
        own_main = [item for item in main if item.get('account_id') == account]
        own_addons = [item for item in addons if segments[item['segment_id']].provider_account_id == account]
        if (any(segments[item['segment_id']].provider_account_id != account for item in own_main)
                or sum(item['amount'] for item in own_main + own_addons) != recovery['pending_units']
                or recovery['pending_units'] + recovery['wallet_units'] + recovery['deposit_units'] != term['burden_units']):
            raise ValidationError('多轮退款本人逐段承担不一致')
        wallet_tx = deficit = None
        if recovery['wallet_units']:
            try:
                wallet = get_wallet(account_id=account, user_id=assignment.provider_id, for_update=True, create=False)
            except WalletAddressingError as exc:
                raise ValidationError('陪玩钱包归属待核对') from exc
            if not wallet or wallet.balance != recovery['wallet_available_before'] or wallet.balance < recovery['wallet_units']:
                raise ValidationError('陪玩钱包余额已变化')
            wallet_tx = debit_provider_locked(refund, assignment, wallet, recovery['wallet_units'], points=True)
        if recovery['deposit_units']:
            from wallet.refund_deposit import charge_refund_deposit
            profile = EscortProfile.objects.select_for_update().get(account_id=account)
            if profile.deposit_paid != recovery['deposit_paid_before']:
                raise ValidationError('陪玩押金余额已变化')
            try:
                deficit = charge_refund_deposit(refund=refund, profile=profile, amount=recovery['deposit_units'],
                                                operator=legacy_operator, operator_account=operator)
            except ValueError as exc:
                raise ValidationError('陪玩押金扣款待核对') from exc
        share = PointsNegotiationPostingShare.objects.create(posting=posting, assignment=assignment,
            account_id=account, original_income=term['original_income_units'], burden=term['burden_units'],
            pending_deduction=recovery['pending_units'], retained_income=term['retained_units'],
            wallet_deduction=recovery['wallet_units'], deposit_deduction=recovery['deposit_units'],
            wallet_transaction=wallet_tx, deposit_deficit=deficit,
            wallet_available_before=recovery['wallet_available_before'], deposit_paid_before=recovery['deposit_paid_before'])
        for item in own_main:
            PointsNegotiationSegmentDeduction.objects.create(share=share, segment_id=item['segment_id'], amount=item['amount'])
        for position, item in enumerate(own_addons):
            if item['payment_id'] not in payments:
                raise ValidationError('加购付款不存在')
            payment, rows = payments[item['payment_id']]
            matching = [row for row in rows if row['provider_id'] == account and row['segment_id'] == item['segment_id']
                        and row.get('share_id') == item['addon_share_id']]
            if (len(matching) != 1 or matching[0]['income'] != item['income_before']
                    or not 0 < item['amount'] <= item['income_before']):
                raise ValidationError('加购实际剩余份额已变化')
            PointsNegotiationAddonDeduction.objects.create(share=share, payment=payment,
                segment_id=item['segment_id'], addon_share_id=item['addon_share_id'], position=position,
                income_before=item['income_before'], amount=item['amount'])
    refund.recovered_amount = calculation['wallet_units'] + calculation['deposit_units']
    refund.save(update_fields=['recovered_amount'])
