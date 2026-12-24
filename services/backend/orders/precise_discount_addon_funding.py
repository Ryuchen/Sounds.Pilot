"""Rebalance the original service allocation when its add-on consumes pending income."""
from django.core import signing
from django.core.exceptions import ObjectDoesNotExist, ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import OrderAddonFundingReleaseRun, OrderAddonPayment
from .points_funding_allocation import plan_rebalance
from .precise_discount_funding import SHORTFALL_KEY, recorded
from .settlement import SettlementError


KIND = 'precise_discount_addon_v1'
SALT = 'orders.precise-discount-addon-funding.v1'


def funded_payment(order):
    if not recorded(order) or order.required_provider_count != 1 or order.refund_records.exists():
        return None
    rows = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent', 'buyer_transaction')[:2])
    if len(rows) == 1:
        payment = rows[0]
        if (payment.coin_units_per_coin == COIN_HUNDREDTHS and not payment.funding_required
                and (payment.intent.gift or payment.intent.compensation)):
            return payment
    return None


def applies_to_run(run):
    from .precise_addon_funding_release import applies_to_run as own_release

    snapshot = run.ordinary_refund_snapshot
    return bool(own_release(run) or (run.refund_id and recorded(run.refund.order))
                or (isinstance(snapshot, dict) and snapshot.get('kind') == KIND))


def _original_allocations(order, *, cutoff=None, before_addon=False):
    from stores.platform_pass_repayment import RepaymentError
    from .precise_discount_funding_release import verified_original_allocation

    required = order.funding_terms[SHORTFALL_KEY]
    rows = order.service_funding_allocations.order_by('pk').select_related('receipt')
    if before_addon:
        rows = rows.filter(created_at__lte=cutoff)
    allocations = list(rows)
    if type(required) is not int or required <= 0 or sum(row.amount for row in allocations) != required:
        raise ValidationError('加购付款前的主单补资待核对')
    try:
        for allocation in allocations:
            verified_original_allocation(allocation, order, cutoff=cutoff)
    except (DjangoValidationError, ObjectDoesNotExist, RepaymentError, ValueError) as exc:
        raise ValidationError('加购的原补资到账或分配待核对') from exc
    return required, allocations


def _verify_receipt_usage(order):
    from users.models import PassRefundRepaymentReceipt
    from users.receipt_usage_sources import verify_allocations_for_read

    try:
        receipts = PassRefundRepaymentReceipt.objects.filter(pk__in=order.service_funding_allocations.values('receipt_id'))
        for receipt in receipts.order_by('pk'):
            verify_allocations_for_read(receipt)
    except DjangoValidationError as exc:
        raise ValidationError('加购的原到账用途待核对') from exc


def verify_purchase_funding(order, *, paid_at=None):
    _original_allocations(order, cutoff=paid_at, before_addon=paid_at is not None)
    if paid_at is None:
        _verify_receipt_usage(order)


def _history(order, payment, *, until=None, cutoff=None, write=False):
    from .addon_payment import verify_receipt
    from .precise_discount import verify_terms

    if payment != funded_payment(order):
        raise ValidationError('加购与原补资主单不一致')
    precision = getattr(order, 'precise_settlement', None)
    if precision is None:
        raise ValidationError('补资主单缺少原百分位分账')
    verify_terms(order, precision, list(order.providers.order_by('pk')))
    verify_receipt(payment, mixed_refund_cutoff=cutoff)
    required, allocations = _original_allocations(order, cutoff=payment.paid_at)
    refunds = payment.refund_records.order_by('buyer_transaction_id').select_related('proposal', 'buyer_transaction')
    if until is not None:
        refunds = refunds.filter(buyer_transaction_id__lte=until.buyer_transaction_id)
    prior = {row.pk: 0 for row in allocations}
    cumulative = 0
    checked = None
    for refund in refunds:
        pending = refund.proposal.precise_pending_plan or {}
        legacy = convert_coin_units(refund.main_pending_deduction, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
        cumulative += pending.get('main_pending_deduction', legacy)
        snapshot = [[row.pk, row.receipt_id, row.amount, prior[row.pk]] for row in allocations]
        try:
            plan = plan_rebalance(allocations=[(pk, amount, used) for pk, _, amount, used in snapshot],
                                  required=max(required - cumulative, 0))
        except ValueError as exc:
            raise ValidationError('加购退款的原补资释放金额待核对') from exc
        parts = [[part.allocation_id, part.amount] for part in plan.release_parts]
        released = sum(amount for _, amount in parts)
        facts = {'kind': KIND, 'store': current_store().slug, 'order_id': order.pk,
                 'main_payment_id': precision.payment_id, 'addon_payment_id': payment.pk,
                 'refund_id': refund.pk, 'credit_id': refund.buyer_transaction_id,
                 'proposal_id': refund.proposal_id, 'required': plan.required, 'before': plan.allocated_before,
                 'main_pending_consumed': cumulative, 'allocations': snapshot, 'releases': parts}
        run = OrderAddonFundingReleaseRun.objects.filter(refund=refund).first()
        if run is None and write and until is not None and refund.pk == until.pk:
            run = OrderAddonFundingReleaseRun.objects.create(refund=refund, required_amount=plan.required,
                allocated_before=plan.allocated_before, released_amount=released, allocation_snapshot=snapshot,
                ordinary_refund_snapshot={'kind': KIND, 'signature': signing.dumps(facts, salt=SALT)})
            run.record_parts(plan.release_parts)
        try:
            saved = run.ordinary_refund_snapshot if run else None
            signed = signing.loads(saved['signature'], salt=SALT) if isinstance(saved, dict) and saved.get('kind') == KIND else None
        except (KeyError, signing.BadSignature, TypeError, ValueError) as exc:
            raise ValidationError('加购退款的精确补资释放签名待核对') from exc
        if (signed != facts or run.allocation_snapshot != snapshot
                or run.created_at < max(refund.created_at, refund.buyer_transaction.created_at)
                or order.settled_at and run.created_at > order.settled_at
                or (run.required_amount, run.allocated_before, run.released_amount) !=
                    (plan.required, plan.allocated_before, released)
                or list(run.releases.order_by('-allocation_id').values_list('allocation_id', 'amount')) !=
                    [tuple(part) for part in parts]):
            raise ValidationError('加购退款的精确补资释放凭证待核对')
        for pk, amount in parts:
            prior[pk] += amount
        checked = run
    if until is not None and (checked is None or checked.refund_id != until.pk):
        raise ValidationError('缺少该笔加购的补资释放凭证')
    return sum(prior.values()), checked


def funding_reduction(order, payment, *, cutoff=None):
    if not payment.refund_records.exists():
        return 0
    if cutoff is None:
        return _history(order, payment)[0]
    latest = payment.refund_records.filter(buyer_transaction__created_at__lte=cutoff).order_by('-buyer_transaction_id').first()
    if latest is None:
        return 0
    released, checked = _history(order, payment, until=latest, cutoff=cutoff)
    if checked.created_at > cutoff:
        raise ValidationError('补资释放晚于原结算时点')
    return released


def verify_run(run, *, cutoff=None):
    from .precise_addon_funding_release import applies_to_run as own_release, verify_run as verify_own

    if own_release(run):
        return verify_own(run, cutoff=cutoff)
    if not run.refund_id:
        raise ValidationError('补资释放缺少原加购退款')
    refund = run.refund
    _, checked = _history(refund.order, refund.payment, until=refund, cutoff=cutoff)
    if checked.pk != run.pk:
        raise ValidationError('补资释放与原加购退款不一致')
    return checked


def verify_refund_funding(refund, *, cutoff=None):
    run = OrderAddonFundingReleaseRun.objects.filter(refund=refund).first()
    if run is None:
        raise ValidationError('原加购退款缺少百分位补资释放记录')
    verify_run(run, cutoff=cutoff)
    _verify_receipt_usage(refund.order)


def release_facts(row):
    from users.receipt_usage_sources import _digest
    from .precise_addon_funding_release import applies_to_run as own_release, release_facts as own_facts

    if own_release(row.run):
        return own_facts(row)

    try:
        run = verify_run(row.run, cutoff=row.run.created_at)
    except (ValidationError, SettlementError) as exc:
        raise DjangoValidationError('精确加购到账释放依据待核对') from exc
    allocation = row.allocation
    if not run.releases.filter(pk=row.pk, allocation=allocation, amount=row.amount).exists():
        raise DjangoValidationError('原加购到账释放行待核对')
    return ('RELEASE_100', f'order:{allocation.pk}', f'precise-addon-release:{row.pk}', row.amount,
            _digest([KIND, row.pk, allocation.pk, allocation.receipt_id, run.pk, run.refund_id,
                     row.amount, run.ordinary_refund_snapshot['signature']]))


def record(order, refund):
    from .addon_funding_release import record_precise_releases_locked

    _, run = _history(order, refund.payment, until=refund, write=True)
    try:
        record_precise_releases_locked(run, release_facts)
    except DjangoValidationError as exc:
        raise ValidationError('原到账补资释放未能登记') from exc
    return run
