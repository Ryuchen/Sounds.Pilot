"""Isolated net membership confirmation after a transferred points refund."""

from django.conf import settings
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from .refunded_points_confirmation import post_refunded_benefits, verify_refunded_benefits
from .models import TransferRefundPointsConsumptionEvidence


def enabled():
    from orders.points_checkout import points_consumption_enabled, require_isolated_checkout
    from orders.points_transfer_refund_access import permits
    if permits(phase='settlement'):
        return points_consumption_enabled()
    if not (getattr(settings, 'SERVICE_POINTS_TRANSFER_REFUND_CONSUMPTION_TESTING', False)
            and getattr(settings, 'SERVICE_POINTS_REFUNDED_CONSUMPTION_TESTING', False)
            and points_consumption_enabled()):
        return False
    try:
        require_isolated_checkout()
    except ValidationError:
        return False
    return True


def _facts_locked(order):
    """Require final, fully funded service settlement and actual refund proof."""
    from orders.models import OrderAddonPayment, OrderSegmentSettlementManifest, PointsNegotiationPosting
    from orders.points_benefit_snapshot import verify_locked as verify_snapshot
    from orders.points_funding_plan import PointsFundingPlanError
    from orders.points_service_refund import verified_history_locked
    from orders.segment_settlement import verify_finalized
    from orders.settlement import SettlementError
    if not transaction.get_connection().in_atomic_block or not order.settled_at:
        raise ValidationError('转单退款订单尚未完成整单收益结算')
    manifest = OrderSegmentSettlementManifest.objects.select_for_update().filter(order=order).first()
    postings = list(PointsNegotiationPosting.objects.select_for_update().select_related(
        'proposal__points_terms').filter(points_refund__redemption__order=order)
        .order_by('points_refund__refund_id'))
    if not manifest or not postings or manifest.finalized_at != order.settled_at:
        raise ValidationError('转单退款订单缺少最终收益凭证')
    followup = len(postings) >= 2
    third = len(postings) >= 3
    from orders.points_transfer_refund_access import permits
    if followup and not (permits(order, phase='settlement')
                         or (getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_CONSUMPTION_TESTING', False)
                             and getattr(settings, 'SERVICE_POINTS_TRANSFER_FOLLOWUP_SETTLEMENT_TESTING', False))):
        raise ValidationError('转单追加退款后的会员实销尚未开放')
    proof = verified_history_locked(order.pk)
    receipt, proofs = proof.receipt, proof.rows
    if ([row.pk for row in proofs] != [row.points_refund_id for row in postings]
            or receipt.order_id != order.pk or receipt.paid_units != order.amount):
        raise ValidationError('转单退款付款、退款或补资归属不一致')
    posting = postings[-1]
    from orders.points_native_transfer_refund import signed as native_signed
    native = native_signed(posting.proposal)
    try:
        verify_finalized(order, manifest)
        # 已从原始凭证重建并比对最终清单。会员实销独立核对原付款、每轮实退和加购净额。
        terms = manifest.plan.get('points_funding', {})
        if native:
            if len(postings) != 1 or manifest.plan.get('native_wallet_transfer', {}).get('refund', {}).get('posting_id') != posting.pk:
                raise ValidationError('原生积分转单退款结算凭证待核对')
            funded_coin = receipt.paid_units - proof.coin_units
            funded_principal = receipt.paid_units - proof.prepaid_units
        else:
            keys = ('refund_posting_id', 'followup_posting_id', 'third_posting_id')
            posting_ids = ([terms.get(key) for key in keys[:len(postings)]] if len(postings) <= 3
                           else terms.get('round_posting_ids'))
            if posting_ids != [item.pk for item in postings]:
                raise ValidationError('第三轮退款清单的原始事件不一致' if third else '转单退款付款、退款或补资归属不一致')
            calculation = terms.get('calculation', {})
            funded_coin = calculation.get('net_coin_units')
            funded_principal = calculation.get('net_principal_units')
        if len(postings) == 2:
            from orders.models import OrderPointsTransferFollowupFundingRevision
            revision = OrderPointsTransferFollowupFundingRevision.objects.select_for_update().filter(posting=posting).first()
            shares = list(posting.shares.all())
            if (not revision
                    or posting.proposal.points_terms.prior_refund_id != proofs[0].pk
                    or not shares or len({item.account_id for item in shares}) != len(shares)
                    or {item.account_id for item in shares} != set(posting.proposal.affected_accounts)
                    or (revision.prior_manifest and any(
                        item.get('account_id') in {share.account_id for share in shares}
                        for item in revision.prior_manifest.get('people', [])))
                    or any(item.pending_deduction + item.wallet_deduction
                        + item.deposit_deduction != item.burden for item in shares)
                    or proofs[1].refund.recovered_amount != sum(
                        item.wallet_deduction + item.deposit_deduction for item in shares)):
                raise ValidationError('转单追加退款的原支付或退款凭证不一致')
    except (SettlementError, PointsFundingPlanError) as exc:
        raise ValidationError('转单退款订单的结算或补资凭证待核对') from exc
    snapshot = verify_snapshot(receipt)
    paid_principal = proof.paid['PREPAID'] if native else proof.raw_paid['PREPAID']
    refunded_principal = proof.prepaid_units
    net_paid, net_principal = receipt.paid_units - proof.coin_units, paid_principal - refunded_principal
    # The verified funding plan is for the whole order, including separately
    # paid add-ons. Their membership decision is recorded independently, so
    # compare this evidence against the main-order component only.
    addon = terms.get('addon_totals')
    # 第三轮起，结算已逐笔核对所有加购的老板、付款、本金和实退，并与持久化清单比对。
    addon_paid = addon_principal = 0
    if addon is not None:
        if (not isinstance(addon, dict) or any(type(addon.get(key)) is not int or addon[key] < 0
                                               for key in ('paid_units', 'principal_units'))
                or addon['principal_units'] > addon['paid_units']):
            raise ValidationError('加购净付款或本金结算凭证缺失')
        addon_paid, addon_principal = addon['paid_units'], addon['principal_units']
    if not third:
        from orders.addon_payment import verified_receipt_rows
        addons = list(OrderAddonPayment.objects.select_for_update().filter(intent__order=order)
                      .select_related('intent__order', 'buyer_transaction__wallet').order_by('pk'))
        actual_paid = actual_principal = 0
        for item in addons:
            sources, refunds = verified_receipt_rows(item)
            if item.intent.buyer_id != order.customer_account_id:
                raise ValidationError('加购付款老板与主单不一致')
            actual_paid += item.intent.amount - sum(row.amount for row in refunds)
            actual_principal += sum(row.amount - row.refunded_amount for row in sources if row.kind == 'PREPAID')
        if bool(addons) != bool(addon) or (addon_paid, addon_principal) != (actual_paid, actual_principal):
            raise ValidationError('加购退款后净付款或本金来源不一致')
    if (proof.paid['PREPAID'] != paid_principal or refunded_principal > paid_principal
            or proof.coin_units > receipt.paid_units or funded_coin != net_paid + addon_paid
            or funded_principal != net_principal + addon_principal):
        raise ValidationError('转单退款后的净实付或本金来源不一致')
    return manifest, posting, receipt, proof, snapshot, net_paid, net_principal, refunded_principal


def _evidence():
    return TransferRefundPointsConsumptionEvidence.objects.select_for_update().select_related(
        'manifest__order', 'posting', 'benefit_snapshot', 'points_ledger', 'confirmation')


def verify_evidence_locked(row):
    if not transaction.get_connection().in_atomic_block:
        raise ValidationError('转单退款会员凭证须在门店事务内核对')
    row = _evidence().get(pk=row.pk)
    order = row.manifest.order
    return _verify_benefits(order, row, *_facts_locked(order))


def _verify_benefits(order, row, manifest, posting, receipt, proof, snapshot, net_paid, principal, returned):
    if row.manifest_id != manifest.pk or row.posting_id != posting.pk:
        raise ValidationError('转单退款后的会员实销或积分凭证不一致')
    return verify_refunded_benefits(order, row, snapshot, receipt, proof, net_paid=net_paid, principal=principal,
                                    returned=returned, finalized_at=manifest.finalized_at)


def confirm_refunded_transfer(order):
    """由消费确认入口传入同一店库事务内已锁定、入账后刷新的订单。"""
    from orders.points_receipt_usage import refund_ids
    from orders.points_transfer_refund_access import permits, verification_scope
    db = transaction.get_connection()
    formal = permits(order, phase='settlement')
    if not db.in_atomic_block or order._state.db != db.alias or not (formal or enabled()):
        raise ValidationError('转单退款后的会员实销尚未开放')
    if formal and len(refund_ids(order)) == 1:
        with verification_scope(order):
            return _confirm_locked(order)
    return _confirm_locked(order)


def _confirm_locked(order):
    from orders.financial_lock import lock_order_money
    from wallet.services import get_wallet
    lock_order_money()
    if order.status != 'COMPLETED' or not order.customer_account_id or not order.settled_at:
        return False
    facts = _facts_locked(order)
    manifest, posting, receipt, proof, snapshot, net_paid, principal, returned = facts
    account = order.customer_account
    wallet = get_wallet(account_id=account.pk, user_id=order.customer_id, for_update=True, create=False)
    account.refresh_from_db(fields=['business_cycle', 'is_active'])
    if (not account.is_active or account.business_cycle != order.business_cycle or not wallet
            or not wallet.is_active or wallet.pk != receipt.payment.wallet_id):
        return False
    existing = _evidence().filter(manifest=manifest).first()
    if existing:
        _verify_benefits(order, existing, *facts)
        return False
    row = TransferRefundPointsConsumptionEvidence(manifest=manifest, posting=posting, benefit_snapshot=snapshot,
        paid_units=receipt.paid_units, refunded_coin_units=proof.coin_units, net_paid_units=net_paid,
        net_principal_units=principal, refunded_principal_units=returned)
    from .benefit_posting import posting_benefits
    from orders.points_addon_receipt_usage import locked_proofs
    from orders.points_receipt_usage import local_event
    from orders.points_funding_evidence import _verified_allocations_for_locked_order
    from orders.points_funding_plan import PointsFundingPlanError

    with posting_benefits(order) as unchanged:
        post_refunded_benefits(order, row)
    proofs = locked_proofs(order.pk)
    # 只有本店历史未变且仅写入权益，才复用本次核清的净额。平台到账和新写回执仍独立回查。
    if (unchanged and unchanged() and proofs and proofs.get(local_event)
            and 'third_posting_id' in manifest.plan.get('points_funding', {})):
        stored = _evidence().get(pk=row.pk)
        try:
            _verified_allocations_for_locked_order(stored.manifest.order)
        except PointsFundingPlanError as exc:
            raise ValidationError('转单退款订单的结算或补资凭证待核对') from exc
        _verify_benefits(stored.manifest.order, stored, *facts)
    else:
        verify_evidence_locked(row)
    return bool(row.confirmation_id)
