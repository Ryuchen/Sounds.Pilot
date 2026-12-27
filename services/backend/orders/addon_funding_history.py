"""Reconstruct paid add-on cash and obligations at a locked transfer boundary."""
from collections import defaultdict
from dataclasses import asdict, dataclass

from rest_framework.exceptions import ValidationError

from .addon_payment import verified_receipt_rows
from .points_funding_plan import PointsFundingPlanError


def combined_at(order, main, boundary, *, segment_shares=None, exclude_payment_id=None,
                include_refund_id=None, exclude_refund_id=None, _receipt_rows_cache=None):
    evidence = load_addons_at(order, boundary, exclude_payment_id=exclude_payment_id,
                              include_refund_id=include_refund_id, exclude_refund_id=exclude_refund_id,
                              _receipt_rows_cache=_receipt_rows_cache)
    return combine(main, segment_shares, evidence)


@dataclass(frozen=True)
class AddonEvidence:
    margin: int
    facts: list
    deductions: dict
    segments: dict | None


def load_addons_at(order, boundary, *, exclude_payment_id=None, include_refund_id=None, exclude_refund_id=None,
                   _receipt_rows_cache=None):
    """Use only events committed before the transfer; do not post funds."""
    from .points_receipt_usage import addon_payments

    payments = [row for row in addon_payments(order)
                if row.pk != exclude_payment_id and row.buyer_transaction.created_at <= boundary]
    if not payments:
        return None
    principal = provider = inviter = recovery = 0
    main_deductions = defaultdict(int)
    facts = []
    for payment in payments:
        if payment.buyer_transaction.created_at == boundary:
            raise PointsFundingPlanError('加购与转单时序无法区分')
        try:
            cached_rows = _receipt_rows_cache.get(payment.pk) if _receipt_rows_cache is not None else None
            if cached_rows is None:
                cached_rows = verified_receipt_rows(payment)
                if _receipt_rows_cache is not None:
                    _receipt_rows_cache[payment.pk] = cached_rows
            allocations, refunds = cached_rows
        except ValidationError as exc:
            raise PointsFundingPlanError('加购付款或退款凭证待核对') from exc
        rows = {item.pk: item for item in allocations}
        all_refunded = defaultdict(int)
        prior_refunded = defaultdict(int)
        refunds.sort(key=lambda item: item.pk)
        prior = []
        payment_main_deductions = defaultdict(int)
        for refund in refunds:
            if (refund.created_at == boundary and refund.pk != include_refund_id
                    and refund.pk != exclude_refund_id):
                raise PointsFundingPlanError('加购退款与转单时序无法区分')
            included = refund.created_at < boundary or (refund.created_at == boundary and refund.pk == include_refund_id)
            entries = refund.proposal.source_plan
            if not isinstance(entries, list) or sum(item.get('amount_raw', 0) for item in entries) != refund.amount:
                raise PointsFundingPlanError('加购退款来源快照待核对')
            for item in entries:
                source = rows.get(item.get('allocation_id'))
                amount = item.get('amount_raw')
                if not source or source.kind != item.get('kind') or type(amount) is not int or amount <= 0:
                    raise PointsFundingPlanError('加购退款来源快照待核对')
                all_refunded[source.pk] += amount
                if included:
                    prior_refunded[source.pk] += amount
            if included:
                if refund.main_pending_deduction:
                    participants = [person for person in refund.proposal.receipt_people if person.main_pending_deduction > 0]
                    if sum(person.main_pending_deduction for person in participants) != refund.main_pending_deduction:
                        raise PointsFundingPlanError('加购退款的主单扣减凭证待核对')
                    for person in participants:
                        main_deductions[person.account_id] += person.main_pending_deduction
                        payment_main_deductions[person.account_id] += person.main_pending_deduction
                prior.append(refund)
        if any(all_refunded[row.pk] != row.refunded_amount or all_refunded[row.pk] > row.amount for row in rows.values()):
            raise PointsFundingPlanError('加购退款来源累计不一致')
        sources = defaultdict(int)
        for row in rows.values():
            sources[row.kind] += row.amount - prior_refunded[row.pk]
        handovers = payment.handovers.filter(status='ACCEPTED', accepted_at__lte=boundary).order_by('-version')
        handover = handovers.first()
        if handover and handover.accepted_at == boundary:
            raise PointsFundingPlanError('加购换人与转单时序无法区分')
        if handover:
            shares = list(handover.shares.select_related('segment__attribution').order_by('position'))
            expected = {(payment.intent.buyer_id, 'BOSS', True),
                        (handover.source_segment.provider_account_id, 'PROVIDER', True),
                        (handover.target_segment.provider_account_id, 'PROVIDER', True)}
            decisions = set(handover.decisions.values_list('account_id', 'role', 'accepted'))
            before_handover = sum(item.amount for item in prior if item.created_at < handover.accepted_at)
            if (decisions != expected or any(item.created_at == handover.accepted_at for item in prior)
                    or sum(row.basis for row in shares) != payment.intent.amount - before_handover
                    or sum(row.is_current for row in shares) != 1
                    or any(row.segment.attribution.order_id != order.pk for row in shares)):
                raise PointsFundingPlanError('加购换人历史凭证待核对')
            income = sum(row.income for row in shares)
            from django.db.models import Q
            cutoff = Q(refund__created_at__gt=handover.accepted_at, refund__created_at__lt=boundary)
            if include_refund_id is not None:
                cutoff |= Q(refund__created_at__gt=handover.accepted_at,
                            refund_id=include_refund_id, refund__created_at=boundary)
            deductions = payment.refund_earning_deductions.filter(cutoff)
        else:
            income = payment.provider_income
            from django.db.models import Q
            cutoff = Q(refund__created_at__lt=boundary)
            if include_refund_id is not None:
                cutoff |= Q(refund_id=include_refund_id, refund__created_at=boundary)
            deductions = payment.refund_earning_deductions.filter(cutoff)
        deductions = list(deductions.select_related('refund'))
        income -= sum(row.amount for row in deductions)
        net_coin = payment.intent.amount - sum(row.amount for row in prior)
        if income < 0 or income > net_coin or sum(sources.values()) != net_coin:
            raise PointsFundingPlanError('加购历史收益与付款来源不一致')
        addon_inviter = 0  # Referral commission is charged on the main service order only.
        external = sum(item.wallet_deduction + item.deposit_deduction for item in prior)
        from .compensation import collected
        backed = collected(order, sources['COMPENSATION'], payment=payment)
        principal += sources['PREPAID'] + backed
        provider += income
        inviter += addon_inviter
        recovery += external
        facts.append({'payment_id': payment.pk, 'handover_id': handover.pk if handover else None,
                      'refund_ids': [item.pk for item in prior], 'paid_units': net_coin,
                      **({'collected_units': backed} if backed else {}),
                      'principal_units': sources['PREPAID'], 'gift_units': sources['GIFT'],
                      'compensation_units': sources['COMPENSATION'], 'provider_units': income,
                      'main_deductions': [list(item) for item in sorted(payment_main_deductions.items())],
                      'inviter_units': addon_inviter, 'recovery_units': external})
    used = None
    if main_deductions:
        # The deduction was committed against a particular service segment;
        # another stint of the same account cannot silently absorb it.
        from .models import OrderOriginalShareTransfer
        if OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order,
                                                      created_at__lte=boundary).exists():
            from .addon_main_segment_deduction import verified_deductions
            used = verified_deductions(order, before=boundary, include_refund_id=include_refund_id)
    margin = principal + recovery - provider - inviter + sum(main_deductions.values())
    return AddonEvidence(margin, facts, dict(main_deductions), used)


def combine(main, segment_shares, evidence):
    if evidence is None:
        return asdict(main)
    main_deductions, used = evidence.deductions, evidence.segments
    if main_deductions:
        if segment_shares is None:
            raise PointsFundingPlanError('转单时主单收益份额缺失')
        incomes = defaultdict(int)
        for _, account_id, _, _, income in segment_shares:
            incomes[account_id] += income
        if any(amount > incomes[account_id] for account_id, amount in main_deductions.items()):
            raise PointsFundingPlanError('转单后原陪玩保留收益不足以承担已确认退款')
        if used is not None:
            segment_income = {segment_id: income for segment_id, _, _, _, income in segment_shares}
            if (sum(used.values()) != sum(main_deductions.values())
                    or any(amount > segment_income.get(segment_id, 0) for segment_id, amount in used.items())):
                raise PointsFundingPlanError('转单后已占用的履约段收益不足')
    # Refund funding uses `required_units`; initial funding uses
    # `additional_store_funding_units`. Both represent the same net funding
    # requirement at this boundary. Preserve the actual margin before adding
    # the add-on rather than deriving it from either component alone.
    from .points_negotiation_preview import RefundedFunding
    main_required = (main.required_units if isinstance(main, RefundedFunding)
                     else main.additional_store_funding_units)
    margin = main.store_income_units - main_required + evidence.margin
    result = asdict(main)
    reserved = getattr(main, 'rounding_reserved_units', 0)
    from .payment_calculation import funding
    cash = funding(margin, reserved=reserved)
    result.update(additional_store_funding_units=cash.required, store_income_units=cash.shop,
                  addon_history=evidence.facts, main_deductions=[list(item) for item in sorted(main_deductions.items())])
    return result
