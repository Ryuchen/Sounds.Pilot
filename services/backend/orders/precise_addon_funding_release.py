"""Certify the change to an add-on's own order-level funding after each refund."""
from collections import defaultdict
from datetime import timedelta

from django.core import signing
from django.core.exceptions import ObjectDoesNotExist, ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from .models import OrderAddonFundingReleaseRun
from .points_funding_allocation import plan_rebalance
from .precise_addon_store_funding import (PRINCIPAL_SOURCES, TERMS, funded_refund_payment, funding_group, group_share,
                                           has_funding_terms)
from .settlement import SettlementError


KIND = 'precise_mixed_addon_release_v1'
SALT = 'orders.precise-mixed-addon-release.v1'


def applies_to_run(run):
    return ((run.refund_id and funded_refund_payment(run.refund.payment))
            or (isinstance(run.ordinary_refund_snapshot, dict) and run.ordinary_refund_snapshot.get('kind') == KIND))


def _history(order, *, payment_id=None, through=None, cutoff=None, refund_as_of=None, payments=None, write=False):
    from stores.platform_pass_repayment import RepaymentError
    from .addon_payment import verify_order_debit_links, verify_receipt
    from .precise_addon import _hundredths, mixed_refund_movements, verify_multi_refund_links
    from .precise_discount_funding import SHORTFALL_KEY, recorded
    from .precise_discount_funding_release import verified_original_allocation
    from .points_addon_receipt_usage import digest

    if payments is None:
        payments = funding_group(order)
    if refund_as_of is not None:
        cutoff = refund_as_of - timedelta(microseconds=1)
    if payment_id is not None and payment_id not in {row.pk for row in payments}:
        raise ValidationError('缺少原混合加购补资凭证')
    verify_order_debit_links(order, table_exists=True, before=refund_as_of)
    terms = {}
    for paid in payments:
        verify_receipt(paid, mixed_refund_cutoff=cutoff, refund_as_of=refund_as_of)
        terms[paid.pk] = group_share(paid)
    main_terms = next((terms[row.pk] for row in payments if has_funding_terms(row)), None)
    sources = {row.pk: row.benefit_terms[TERMS if has_funding_terms(row) else PRINCIPAL_SOURCES] for row in payments}
    refunds = order.addon_refunds.select_related('payment', 'proposal', 'buyer_transaction').order_by('buyer_transaction_id')
    if through is not None:
        refunds = refunds.filter(buyer_transaction_id__lte=through.buyer_transaction_id)
    if refund_as_of is not None:
        refunds = refunds.filter(mixed_refund_movements(end=refund_as_of))
    elif cutoff is not None:
        refunds = refunds.filter(buyer_transaction__created_at__lte=cutoff)
    refunds = list(refunds)
    if not refunds and through is None and refund_as_of is None:
        return 0, None
    allocations = list(order.service_funding_allocations.order_by('pk').select_related('receipt'))
    if main_terms is None:
        verify_multi_refund_links(order, cutoff=cutoff)
        initial_shortfall = order.funding_terms[SHORTFALL_KEY] if recorded(order) else 0
        if (refunds or refund_as_of is None
                or sum(row.amount for row in allocations if row.created_at < refund_as_of) > initial_shortfall):
            raise ValidationError('经营截止前的补资或退款缺少原混合加购付款')
        _verify_period_usage(order, allocations, (), before=refund_as_of)
        return 0, None
    prior = {row.pk: 0 for row in allocations}
    checked = None
    checked_runs = []
    main_margin = main_terms['main_shop'] - main_terms.get('main_shortfall', 0)
    total_refund_movement = 0
    for refund in refunds:
        opened = refund.proposal.case_opened_at
        paid_before = [row for row in payments if opened and row.paid_at <= opened
                       and row.buyer_transaction_id < refund.buyer_transaction_id]
        if (refund.payment_id not in {row.pk for row in paid_before}
                or not any(has_funding_terms(row) for row in paid_before)):
            raise ValidationError('退款与原混合加购凭证不一致')
        pending = refund.proposal.precise_pending_plan or {}
        refunded_principal = sum(row['amount_raw'] for row in refund.proposal.source_plan if row['kind'] == 'PREPAID')
        from .compensation import returned_addon_collection
        refunded_principal += returned_addon_collection(refund.payment, refund.proposal.source_plan)
        total_refund_movement += (pending.get('addon_pending_deduction', _hundredths(refund.addon_pending_deduction))
                                  + pending.get('main_pending_deduction', _hundredths(refund.main_pending_deduction))
                                  + pending.get('wallet_or_deposit_deduction', pending.get('wallet_deduction', 0))
                                  - refunded_principal)
        addon_margin = sum(terms[row.pk]['principal'] + terms[row.pk].get('collected', 0) - terms[row.pk]['income'] for row in paid_before)
        margin = main_margin + addon_margin + total_refund_movement
        before = [row for row in allocations if row.created_at <= refund.buyer_transaction.created_at]
        snapshot = [[row.pk, row.receipt_id, row.amount, prior[row.pk]] for row in before]
        try:
            for allocation in before:
                verified_original_allocation(allocation, order, cutoff=refund.buyer_transaction.created_at)
            plan = plan_rebalance(allocations=[(pk, amount, used) for pk, _, amount, used in snapshot],
                                  required=max(-margin, 0))
        except (DjangoValidationError, ObjectDoesNotExist, RepaymentError, ValueError) as exc:
            raise ValidationError('混合加购退款的原到账分配待核对') from exc
        parts = [[part.allocation_id, part.amount] for part in plan.release_parts]
        facts = {'payment_terms': sources[refund.payment_id], 'refund': refund.pk,
                 'credit': refund.buyer_transaction_id, 'proposal': refund.proposal_id,
                 'allocated_before': plan.allocated_before, 'required': plan.required,
                 'allocations': snapshot, 'releases': parts}
        if len(paid_before) > 1:
            facts['purchases_digest'] = digest([[row.pk, sources[row.pk]] for row in paid_before])
        run = OrderAddonFundingReleaseRun.objects.filter(refund=refund).first()
        released = sum(amount for _, amount in parts)
        if run is None and write and through is not None and refund.pk == through.pk:
            run = OrderAddonFundingReleaseRun.objects.create(refund=refund, required_amount=plan.required,
                allocated_before=plan.allocated_before, released_amount=released, allocation_snapshot=snapshot,
                ordinary_refund_snapshot={'kind': KIND, 'signature': signing.dumps(facts, salt=SALT)})
            run.record_parts(plan.release_parts)
        try:
            saved = run.ordinary_refund_snapshot if run else None
            signed = signing.loads(saved['signature'], salt=SALT) if isinstance(saved, dict) and saved.get('kind') == KIND else None
        except (KeyError, signing.BadSignature, TypeError, ValueError) as exc:
            raise ValidationError('混合加购退款的补资释放签名待核对') from exc
        if (signed != facts or run.allocation_snapshot != snapshot or run.created_at < refund.created_at
                or (cutoff is not None and run.created_at > cutoff)
                or (order.settled_at and run.created_at > order.settled_at)
                or (run.required_amount, run.allocated_before, run.released_amount) !=
                   (plan.required, plan.allocated_before, released)
                or list(run.releases.order_by('-allocation_id').values_list('allocation_id', 'amount')) !=
                   [tuple(part) for part in parts]):
            raise ValidationError('混合加购退款的补资释放凭证待核对')
        for pk, amount in parts:
            prior[pk] += amount
        checked = run
        if refund_as_of is not None:
            checked_runs.append(run)
    if through is not None and (checked is None or checked.refund_id != through.pk):
        raise ValidationError('缺少该笔加购退款的补资释放凭证')
    if refund_as_of is not None:
        _verify_period_usage(order, allocations, checked_runs, before=refund_as_of)
    return sum(prior.values()), checked


def released_amount(payment, *, cutoff=None):
    return _history(payment.intent.order, payment_id=payment.pk, cutoff=cutoff)[0]


def verify_run(run, *, cutoff=None):
    if not run.refund_id:
        raise ValidationError('加购补资释放缺少原退款')
    _, checked = _history(run.refund.order, payment_id=run.refund.payment_id, through=run.refund, cutoff=cutoff)
    if checked.pk != run.pk:
        raise ValidationError('加购补资释放与原退款不一致')
    return checked


def verify_reporting_history(order, *, before, plan=None):
    from .precise_addon import _original_provider
    from .precise_addon_store_funding import verify_main_payment
    from .precise_settlement_models import OrderPreciseSettlement

    if plan is None:
        plan = OrderPreciseSettlement.objects.select_related('payment__wallet').filter(order=order).first()
    if plan is None:
        raise ValidationError('混合加购缺少原百分位主单付款')
    payments = funding_group(order, before=before)
    try:
        verify_main_payment(order, plan)
        for paid in payments:
            if (paid.buyer_transaction.wallet_id != plan.payment.wallet_id
                    or paid.buyer_transaction.created_at < plan.payment.created_at):
                raise SettlementError('加购原付款与主单钱包或时点不符')
            _original_provider(order, paid.intent, plan, own_funding=True)
    except SettlementError as exc:
        raise ValidationError(str(exc)) from exc
    _history(order, refund_as_of=before, payments=payments)
    return payments


def _verify_period_usage(order, allocations, runs, *, before):
    from stores.platform_pass_repayment import RepaymentError
    from users.models import PassReceiptUsageEvent, PassReceiptUsageState
    from users.receipt_usage_ledger import _validate_state
    from users.receipt_usage_sources import order_facts
    from .models import OrderPointsFundingAction
    from .precise_discount_funding_release import verified_original_allocation

    allocations_before = [row for row in allocations if row.created_at < before]
    actions = OrderPointsFundingAction.objects.filter(created_at__lt=before, result__order_id=order.pk)
    if set(actions.values_list('allocation_id', flat=True)) != {row.pk for row in allocations_before}:
        raise ValidationError('混合加购经营期间的原到账分配待核对')
    keys = {f'order:{row.pk}': row.receipt_id for row in allocations}
    scoped = defaultdict(list)
    expected = defaultdict(set)
    try:
        for allocation in allocations_before:
            verified_original_allocation(allocation, order, cutoff=before - timedelta(microseconds=1))
            expected[allocation.receipt_id].add(order_facts(allocation))
        for run in runs:
            for row in run.releases.select_related('allocation'):
                expected[row.allocation.receipt_id].add(_release_event(row, run))
        events = PassReceiptUsageEvent.objects.filter(created_at__lt=before, allocation_key__in=keys).values_list(
            'state_id', 'kind', 'allocation_key', 'request_key', 'amount', 'source_digest')
        for state_id, kind, key, request_key, amount, source_digest in events:
            if state_id != keys[key]:
                raise DjangoValidationError('经营期间的原到账与用途错配')
            scoped[state_id].append((kind, key, request_key, amount, source_digest))
        relevant = expected.keys() | scoped.keys()
        states = PassReceiptUsageState.objects.filter(receipt_id__in=relevant).select_related('receipt').in_bulk()
        if states.keys() != relevant:
            raise DjangoValidationError('原到账用途账本缺失')
        for receipt_id, state in states.items():
            _validate_state(state.receipt, state, lock=False, before=before)
            if set(scoped[receipt_id]) != expected[receipt_id]:
                raise DjangoValidationError('原到账分配或释放与期间用途不符')
    except (DjangoValidationError, ObjectDoesNotExist, RepaymentError, ValueError) as exc:
        raise ValidationError('混合加购的经营期间原到账用途待核对') from exc


def _release_event(row, run):
    from users.receipt_usage_sources import _digest

    return ('RELEASE_100', f'order:{row.allocation_id}', f'precise-mixed-addon-release:{row.pk}', row.amount,
            _digest([KIND, row.pk, row.allocation_id, row.allocation.receipt_id, run.pk, run.refund_id,
                     row.amount, run.ordinary_refund_snapshot['signature']]))


def release_facts(row):
    try:
        run = verify_run(row.run, cutoff=row.run.created_at)
    except (ValidationError, SettlementError) as exc:
        raise DjangoValidationError('混合加购补资释放待核对') from exc
    if not run.releases.filter(pk=row.pk, allocation=row.allocation, amount=row.amount).exists():
        raise DjangoValidationError('原加购补资释放行待核对')
    return _release_event(row, run)


def record(refund):
    from .addon_funding_release import record_precise_releases_locked

    _, run = _history(refund.order, payment_id=refund.payment_id, through=refund, write=True)
    try:
        record_precise_releases_locked(run, release_facts)
    except DjangoValidationError as exc:
        raise ValidationError('混合加购的原补资释放未能登记') from exc
    return run
