"""Exact, single-provider add-on receipts linked to the original service split."""
from dataclasses import dataclass, replace
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from wallet.models import Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_LEGACY_UNIT, LEGACY_COIN_UNITS, convert_coin_units
from .models import OrderAddonPayment, OrderAddonRefund, OrderAddonSettlement, OrderOriginalShareTransfer, OrderPointsFundingAllocation
from .precise_settlement_models import OrderPreciseSettlement, OrderPreciseSettlementShare
from .settlement import SettlementError


def _hundredths(amount):
    return convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


PRECISE_PRINCIPAL_SPLIT = 'precise_principal_split'


def precise_principal_split(intent):
    rate = intent.commission_snapshot.get('rate') if isinstance(intent.commission_snapshot, dict) else None
    if (not _principal_intent(intent)
            or not isinstance(intent.commission_snapshot, dict) or intent.commission_snapshot.get('type') != 'PERCENT'
            or type(rate) is not int or not 0 < rate < 100 or not intent.amount * rate % 100):
        return None
    amount = _hundredths(intent.amount)
    shop = amount * rate // 100
    return {'version': 1, 'coin_units_per_coin': COIN_HUNDREDTHS, 'provider_account_id': intent.provider_id,
            'segment_id': intent.segment_id, 'amount': amount, 'commission_rate': rate,
            'provider_income': amount - shop, 'shop_income': shop}


def original_principal_split(payment):
    order = payment.intent.order
    from .points_service_payment import uses_native_payment
    native = uses_native_payment(order) and payment.intent.confirmation_coin_units_per_coin == COIN_HUNDREDTHS
    if native:
        from .points_native_addon import original_split
        expected = original_split(order, payment.intent)
    else:
        expected = precise_principal_split(payment.intent)
    if not isinstance(payment.benefit_terms, dict):
        raise ValidationError('加购原百分位比例分账待核对')
    recorded = payment.benefit_terms.get(PRECISE_PRINCIPAL_SPLIT)
    if (recorded != expected or (expected and (any(type(value) is not int for value in recorded.values())
            or payment.inviter_id or payment.funding_required or payment.intent.gift or payment.intent.compensation
            or payment.principal != payment.intent.amount))):
        raise ValidationError('加购原百分位比例分账待核对')
    if expected and not native:
        from .precise_addon_store_funding import funded_principal_payment

        plan = OrderPreciseSettlement.objects.filter(order=order, coin_units_per_coin=COIN_HUNDREDTHS).first()
        if not plan:
            raise ValidationError('加购缺少原百分位主单分账')
        try:
            _original_provider(order, payment.intent, plan, own_funding=funded_principal_payment(payment))
        except SettlementError as exc:
            raise ValidationError(str(exc)) from exc
    return expected


def _pending_scope_refunds(payment, refunds):
    if is_precise_team_payment(payment):
        return refunds.filter(payment__intent__provider_id=payment.intent.provider_id,
                              payment__intent__segment_id=payment.intent.segment_id)
    return refunds


def _cross_pending_lines(payment, amount, *, before):
    from .addon_payment import addon_payment_period, verify_original_payment

    order = payment.intent.order
    team = is_precise_team_payment(payment)
    refunds = _pending_scope_refunds(payment, order.addon_refunds.all())
    if before is not None:
        refunds = refunds.filter(Q(created_at__lt=before) | Q(buyer_transaction__created_at__lt=before))
    if refunds.exists():
        return []
    payments = OrderAddonPayment.objects.filter(intent__order=order)
    if team:
        payments = payments.filter(intent__provider_id=payment.intent.provider_id,
                                   intent__segment_id=payment.intent.segment_id)
        if before is not None:
            payments = payments.filter(addon_payment_period(end=before))
    payments = list(payments.select_related(
        'intent__segment__attribution', 'buyer_transaction__wallet').order_by('pk'))
    payments.sort(key=lambda row: (row.pk != payment.pk, row.pk))
    if len(payments) < 2 or any(
            (not team and not _principal_intent(row.intent))
            or row.coin_units_per_coin != COIN_HUNDREDTHS or (team and row.funding_required)
            or row.intent.segment_id != payment.intent.segment_id or row.intent.provider_id != payment.intent.provider_id
            or row.handovers.exists() or (before is not None and max(row.paid_at, row.buyer_transaction.created_at) >= before)
            for row in payments):
        return []
    lines, outstanding = [], amount
    for row in payments:
        verify_original_payment(row)
        split = original_principal_split(row)
        income = split['provider_income'] if split else _hundredths(row.provider_income)
        deduction = min(outstanding, income)
        if deduction:
            lines.append([row.pk, row.intent.segment_id, deduction])
            outstanding -= deduction
        if not outstanding:
            return lines
    return []


def prior_cross_contribution(payment, *, before=None):
    """Find what this payment actually contributed to a previous raw refund."""
    from .addon_payment import verify_receipt

    refunds = _pending_scope_refunds(payment, payment.intent.order.addon_refunds.filter(
        proposal__precise_pending_plan__version=2))
    if before is not None:
        refunds = refunds.filter(Q(created_at__lt=before) | Q(buyer_transaction__created_at__lt=before))
    prior = list(refunds.select_related('payment', 'proposal', 'buyer_transaction')[:2])
    if not prior:
        return None
    if len(prior) != 1:
        raise ValidationError('原跨加购退款记录重复')
    refund = prior[0]
    if refund.payment_id == payment.pk:
        return None
    if before is not None and max(refund.created_at, refund.buyer_transaction.created_at) >= before:
        raise ValidationError('原跨加购退款时间待核对')
    verify_receipt(refund.payment, refund_as_of=before if is_precise_team_payment(payment) else None)
    contribution = list(refund.earning_deductions.filter(payment=payment)[:2])
    if not contribution:
        return None
    if (len(contribution) != 1 or contribution[0].coin_units_per_coin != COIN_HUNDREDTHS
            or contribution[0].segment_id != payment.intent.segment_id):
        raise ValidationError('原跨加购待结承担待核对')
    return contribution[0]


def uses_raw_deductions(plan):
    return isinstance(plan, dict) and plan.get('version') in (2, 3, 6)


def uses_cash_deposit(plan):
    return isinstance(plan, dict) and plan.get('version') in (5, 6) and 'wallet_or_deposit_deduction' in plan


def _funded_pending_used(payment, deductions):
    used = 0
    for row in deductions.select_related('refund__proposal'):
        terms = row.refund.proposal.precise_pending_plan
        if terms is None:
            terms = {}
        if (not isinstance(terms, dict) or row.segment_id != payment.intent.segment_id
                or row.refund.order_id != payment.intent.order_id
                or row.participant_id is None):
            raise ValidationError('混合加购原待结承担待核对')
        if row.coin_units_per_coin == COIN_HUNDREDTHS:
            lines = terms.get('addon_deductions')
            if terms.get('version') != 6 or not isinstance(lines, list) or [payment.pk, row.segment_id, row.amount] not in lines:
                raise ValidationError('混合加购逐笔待结承担待核对')
            used += row.amount
        elif row.coin_units_per_coin == LEGACY_COIN_UNITS:
            if row.refund.payment_id != payment.pk or uses_raw_deductions(terms):
                raise ValidationError('混合加购原待结承担单位待核对')
            amount = terms.get('addon_pending_deduction', _hundredths(row.amount))
            if type(amount) is not int or amount < 0:
                raise ValidationError('混合加购原待结承担金额待核对')
            used += amount
        else:
            raise ValidationError('混合加购原待结承担单位待核对')
    return used


def refund_share_income_projection(payment, deductions):
    """Project the exact balance for the refund form's legacy share fields."""
    from .addon_payment import verify_original_payment
    from .precise_addon_store_funding import verify as verify_own_funding

    if funding := verify_own_funding(payment):
        retained = funding['income'] - _funded_pending_used(payment, deductions)
        if retained < 0:
            raise ValidationError('混合加购原待结收益不足')
        return retained // COIN_HUNDREDTHS_PER_LEGACY_UNIT
    if not _principal_intent(payment.intent):
        if not is_precise_team_payment(payment) or payment.funding_required:
            raise ValidationError('百分位跨加购须沿原本金和履约段核对')
        verify_original_payment(payment)
    split = original_principal_split(payment)
    original = split['provider_income'] if split else _hundredths(payment.provider_income)
    used = 0
    for row in deductions.select_related('refund__proposal'):
        if (row.segment_id != payment.intent.segment_id or row.refund.order_id != payment.intent.order_id
                or row.coin_units_per_coin != COIN_HUNDREDTHS or not uses_raw_deductions(row.refund.proposal.precise_pending_plan)):
            raise ValidationError('百分位跨加购原扣减待核对')
        used += row.amount
    if used > original:
        raise ValidationError('百分位加购原待结收益不足')
    return (original - used) // (COIN_HUNDREDTHS // LEGACY_COIN_UNITS)


def precise_pending_plan(payment, amount, *, refunded_before=None, before=None, allow_cash_deposit=False):
    from .precise_addon_store_funding import TERMS, funded_principal_payment

    if funded_principal_payment(payment):
        if refunded_before is None:
            refunded_before = sum(payment.refund_records.values_list('amount', flat=True))
        return _mixed_pending_plan(payment, amount, refunded_before, before=before, allow_cash_deposit=allow_cash_deposit)
    split = original_principal_split(payment)
    team = is_precise_team_payment(payment)
    principal = _principal_intent(payment.intent)
    team_pending = team and not payment.funding_required
    multiple = (principal or team_pending) and has_other_paid_addons(payment)
    if split is None:
        if not (multiple or team):
            if (payment.coin_units_per_coin != COIN_HUNDREDTHS
                    or not (payment.intent.gift or payment.intent.compensation)
                    or (TERMS not in payment.benefit_terms and has_other_paid_addons(payment))):
                return None
            if refunded_before is None:
                refunded_before = sum(payment.refund_records.values_list('amount', flat=True))
            return _mixed_pending_plan(payment, amount, refunded_before, before=before, allow_cash_deposit=allow_cash_deposit)
        split = {'amount': _hundredths(payment.intent.amount), 'provider_income': _hundredths(payment.provider_income),
                 'provider_account_id': payment.intent.provider_id, 'segment_id': payment.intent.segment_id}
    if refunded_before is None:
        refunded_before = sum(payment.refund_records.values_list('amount', flat=True))
    raw, previously_refunded = _hundredths(amount), _hundredths(refunded_before)
    if previously_refunded < 0 or not 0 < raw <= split['amount'] - previously_refunded:
        raise ValidationError('加购待结承担金额待核对')
    contribution = prior_cross_contribution(payment, before=before) if multiple else None
    used = contribution.amount if contribution else 0
    available = max(split['provider_income'] - previously_refunded - used, 0)
    addon = min(raw, available)
    if team and addon != raw:
        from .precise_team_retained_addon import staff_order

        order = payment.intent.order
        if staff_order(order, getattr(order, 'precise_settlement', None)):
            return None
    plan = {'version': 1, 'coin_units_per_coin': COIN_HUNDREDTHS, 'payment_id': payment.pk,
            'provider_account_id': split['provider_account_id'], 'segment_id': split['segment_id'],
            'amount': raw, 'refunded_before': previously_refunded, 'provider_income_before': available,
            'addon_pending_deduction': addon, 'main_pending_deduction': raw - addon}
    from .points_service_payment import uses_native_payment
    if raw > addon and uses_native_payment(payment.intent.order):
        from .points_native_addon import original_main_income

        main_before = max(original_main_income(payment.intent.order)
                          - max(previously_refunded - split['provider_income'], 0), 0)
        main = min(raw - addon, main_before)
        if raw > addon + main:
            plan.update(main_pending_deduction=main, main_income_before=main_before)
            if allow_cash_deposit:
                plan.update(version=5, wallet_or_deposit_deduction=raw - addon - main)
            else:
                plan.update(version=4, wallet_deduction=raw - addon - main)
    if contribution and addon == raw:
        plan.update(version=3, prior_cross_deduction_id=contribution.pk,
                    addon_deductions=[[payment.pk, payment.intent.segment_id, raw]])
    elif (multiple and not contribution and addon < raw and not previously_refunded
          and (principal or amount == payment.intent.amount)):
        lines = _cross_pending_lines(payment, raw, before=before)
        if lines:
            plan.update(version=2, addon_pending_deduction=raw, main_pending_deduction=0, addon_deductions=lines)
    if team and plan['main_pending_deduction']:
        return None
    return plan


def _mixed_pending_plan(payment, amount, refunded_before, *, before, allow_cash_deposit):
    from .precise_discount_funding import recorded
    from .precise_addon_store_funding import TERMS

    pending = _mixed_pending(payment, amount, refunded_before, before=before)
    if not pending:
        return None
    addon, addon_before, main, main_before, lines = pending
    raw = _hundredths(amount)
    intent = payment.intent
    if lines is not None:
        total_addons = sum(line[2] for line in lines)
        wallet = raw - total_addons - main
        remainder = {}
        if wallet:
            remainder['wallet_or_deposit_deduction' if allow_cash_deposit else 'wallet_deduction'] = wallet
        return {'version': 6, 'coin_units_per_coin': COIN_HUNDREDTHS, 'payment_id': payment.pk,
                'provider_account_id': intent.provider_id, 'segment_id': intent.segment_id,
                'amount': raw, 'refunded_before': _hundredths(refunded_before),
                'provider_income_before': addon_before, 'addon_pending_deduction': total_addons,
                'main_pending_deduction': main, 'main_income_before': main_before, 'addon_deductions': lines,
                **remainder}
    wallet = raw - addon - main
    if not wallet and not (main > 0 and (main == main_before or recorded(payment.intent.order)
                                        or TERMS in payment.benefit_terms)):
        return None  # Previously confirmed mixed refunds have no precise plan.
    cash = allow_cash_deposit and wallet > 0
    return {'version': 5 if cash else 4, 'coin_units_per_coin': COIN_HUNDREDTHS, 'payment_id': payment.pk,
            'provider_account_id': intent.provider_id, 'segment_id': intent.segment_id,
            'amount': raw, 'refunded_before': _hundredths(refunded_before),
            'provider_income_before': addon_before, 'addon_pending_deduction': addon,
            'main_pending_deduction': main, 'main_income_before': main_before,
            ('wallet_or_deposit_deduction' if cash else 'wallet_deduction'): wallet}


def verify_pending_plan(proposal, *, refunded_before=None):
    recorded = proposal.precise_pending_plan
    expected = precise_pending_plan(proposal.payment, proposal.amount, refunded_before=refunded_before,
                                    before=proposal.created_at,
                                    allow_cash_deposit=uses_cash_deposit(recorded))
    if recorded != expected or (expected and (
            any(type(value) is not int for key, value in recorded.items() if key != 'addon_deductions')
            or any(type(value) is not int for line in recorded.get('addon_deductions', []) for value in line))):
        raise ValidationError('原加购退款的百分位待结承担待核对')
    return expected


def team_addons_supported(order, plan):
    from .precise_settlement import _ordinary_service
    from .precise_team_retained_addon import staff_order

    if staff_order(order, plan):
        return order.addon_intents.filter(payment__isnull=False).exists()
    return (order.required_provider_count == 2 and _ordinary_service(order)
            and order.funding_terms is None and plan.discount_terms is None and plan.vip_discount_terms is None
            and not plan.finalized_handoff_id and not hasattr(order, 'reservation'))


def is_precise_team_payment(payment):
    order = payment.intent.order
    if order.required_provider_count != 2:
        return False
    plan = getattr(order, 'precise_settlement', None)
    return bool(plan and team_addons_supported(order, plan))


def _original_provider(order, intent, plan, *, own_funding=False):
    from .precise_discount_funding import recorded
    from .precise_team_retained_addon import independent_staff_intent, staff_order

    funded = recorded(order)
    staff = staff_order(order, plan)
    if staff and not independent_staff_intent(intent):
        raise SettlementError('客服双陪的加购本金与本人原收益待核对')
    team = staff or team_addons_supported(order, plan)
    if order.refund_records.exists():
        from .precise_team_retained_addon import matches_original_intent

        if not team or not matches_original_intent(order, intent):
            raise SettlementError('加购原付款、陪玩或比例抽成待核对')
    shares = plan.shares.select_related('assignment')
    if team:
        shares = shares.filter(provider_account_id=intent.provider_id)
    shares = list(shares[:2])
    if ((order.required_provider_count != 1 and not team)
            or (team and (own_funding or funded))
            or order.service_clock_version is None or plan.vip_discount_terms is not None
            or (funded and (not plan.discount_terms or _principal_intent(intent)))
            or (not funded and plan.discount_terms is not None)
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL
            or (not funded and not own_funding and not staff and OrderPointsFundingAllocation.objects.filter(service_order=order).exists())
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
            or len(shares) != 1 or shares[0].provider_account_id != intent.provider_id
            or shares[0].commission_type != 'PERCENT'
            or shares[0].provider_business_cycle != intent.segment.provider_business_cycle
            or intent.segment.provider_account_id != intent.provider_id
            or intent.segment.attribution.order_id != order.pk
            or intent.buyer_id != order.customer_account_id
            or intent.confirmation_coin_units_per_coin != COIN_HUNDREDTHS
            or not isinstance(intent.commission_snapshot, dict)
            or intent.commission_snapshot.get('type') != 'PERCENT'
            or intent.commission_snapshot.get('rate') != shares[0].commission_rate
            or (not own_funding and (intent.gift or intent.compensation) and intent.amount * shares[0].commission_rate % 100)):
        raise SettlementError('加购原付款、陪玩或比例抽成待核对')
    share = shares[0]
    if team and (share.version or share.handoff_id or share.transfer_event_id or share.assignment.order_id != order.pk
            or share.assignment.released_at or intent.segment.released_at or not intent.segment.started_at
            or (not staff and intent.segment.original_share != share.assignment.settlement_base)):
        raise SettlementError('加购与原双陪席位待核对')
    if staff:
        from .staff_grab_funding import team_agreement_basis

        assignments = list(order.providers.order_by('pk'))
        work = list(order.work_stints.order_by('account_id'))
        if (len(work) != 2 or any(not row.started_at for row in work)
                or {row.account_id for row in work} != {row.provider_account_id for row in assignments}):
            raise SettlementError('客服双陪的原履约席位待核对')
        team_agreement_basis(order, plan, assignments, work, lock=False)
    return share


def _principal_intent(intent):
    return (intent.confirmation_coin_units_per_coin == COIN_HUNDREDTHS and intent.principal == intent.amount
            and not intent.gift and not intent.compensation)


def has_other_paid_addons(payment):
    return OrderAddonPayment.objects.filter(intent__order_id=payment.intent.order_id).exclude(pk=payment.pk).exists()


def mixed_refund_movements(*, end, start=None):
    """A recorded refund or any of its actual movements makes it a report candidate."""
    from wallet.models import RefundDepositDeficit

    def in_period(field):
        dates = {f'{field}__lt': end}
        if start is not None:
            dates[f'{field}__gte'] = start
        return Q(**dates)

    deposits = RefundDepositDeficit.objects.filter(addon_refund_id=OuterRef('pk'), source_kind='DIRECT').filter(
        in_period('created_at') | in_period('source_store_transaction__created_at'))
    return (in_period('created_at') | in_period('buyer_transaction__created_at')
            | in_period('provider_transaction__created_at') | Q(Exists(deposits)))


def verify_multi_refund_links(order, *, cutoff=None):
    credits = Transaction.objects.filter(wallet__account_id=order.customer_account_id, wallet__user_id=order.customer_id,
        tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS, order__isnull=True,
        remark=f'订单 {order.order_no} 加购退款')
    refunds = order.addon_refunds
    if cutoff is not None:
        credits = credits.filter(created_at__lte=cutoff)
        refunds = refunds.filter(Q(created_at__lte=cutoff) | Q(buyer_transaction__created_at__lte=cutoff))
    if set(credits.values_list('pk', flat=True)) != set(refunds.values_list('buyer_transaction_id', flat=True)):
        raise ValidationError('加购实际返款与原退款凭证待核对')


def verify_mixed_refund_links(payment, *, cutoff=None, team=False):
    from wallet.models import RefundDepositDeficit
    from .precise_addon_store_funding import funded_refund_payment

    intent, order = payment.intent, payment.intent.order
    verify_multi_refund_links(order, cutoff=cutoff)
    debits = Transaction.objects.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS,
        order__isnull=True, remark=f'订单 {order.order_no} 加购退款承担')
    if team:
        seat = order.precise_settlement.shares.filter(provider_account_id=OuterRef('wallet__account_id'),
                                                     provider_id=OuterRef('wallet__user_id'))
        debits = debits.filter(Exists(seat))
    else:
        debits = debits.filter(wallet__account_id=intent.provider_id, wallet__user_id=order.provider_id)
    refunds = order.addon_refunds.all() if team or funded_refund_payment(payment) else payment.refund_records.all()
    linked = refunds.filter(provider_transaction__isnull=False)
    if cutoff is not None:
        debits = debits.filter(created_at__lte=cutoff)
        linked = linked.filter(provider_transaction__created_at__lte=cutoff)
    recorded_debits = set(linked.values_list('provider_transaction_id', flat=True))
    if (team and recorded_debits) or set(debits.values_list('pk', flat=True)) != recorded_debits:
        raise ValidationError('混合加购退款的陪玩实际扣款待核对')
    cash_debits = _mixed_deposit_debits().filter(order_id=order.pk)
    gaps = RefundDepositDeficit.objects.filter(addon_refund__in=refunds, source_kind='DIRECT')
    if cutoff is not None:
        cash_debits = cash_debits.filter(created_at__lte=cutoff)
        gaps = gaps.filter(source_store_transaction__created_at__lte=cutoff)
    recorded_gaps = set(gaps.values_list('source_store_transaction_id', flat=True))
    if (team and recorded_gaps) or set(cash_debits.values_list('pk', flat=True)) != recorded_gaps:
        raise ValidationError('混合加购退款的实际押金扣款待核对')


def _mixed_deposit_debits():
    return Transaction.objects.filter(tx_type=Transaction.TxType.DEPOSIT_INCOME, status=Transaction.Status.SUCCESS,
        order__isnull=False, amount__lt=0, remark__startswith='加购退款 ', remark__endswith=' 直接扣陪玩押金')


def unlinked_mixed_refund_orders(start, end, *, cutoff=None):
    """Find actual refund movements without matching receipts in the period."""
    from wallet.models import RefundDepositDeficit

    prefix, credit_suffix, debit_suffix = '订单 ', ' 加购退款', ' 加购退款承担'
    candidates = Transaction.objects.filter(
        Q(amount__gt=0, remark__endswith=credit_suffix) | Q(amount__lt=0, remark__endswith=debit_suffix),
        tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS, order__isnull=True,
        created_at__gte=start, created_at__lt=end, remark__startswith=prefix).exclude(
            pk__in=OrderAddonRefund.objects.values('buyer_transaction_id')).exclude(
            pk__in=OrderAddonRefund.objects.filter(provider_transaction__isnull=False).values('provider_transaction_id'))
    cash_debits = _mixed_deposit_debits().filter(created_at__gte=start, created_at__lt=end).exclude(
        pk__in=RefundDepositDeficit.objects.filter(addon_refund__isnull=False, source_kind='DIRECT')
            .values('source_store_transaction_id'))
    if cutoff is not None:
        candidates = candidates.filter(created_at__lte=cutoff)
        cash_debits = cash_debits.filter(created_at__lte=cutoff)
    credits, debits = set(), set()
    for wallet_id, account_id, user_id, remark in candidates.values_list(
            'wallet_id', 'wallet__account_id', 'wallet__user_id', 'remark'):
        number = remark.removeprefix(prefix)
        if number.endswith(debit_suffix):
            debits.add((account_id, user_id, number.removesuffix(debit_suffix)))
        else:
            credits.add((wallet_id, number.removesuffix(credit_suffix)))
    cash_order_ids = set(cash_debits.values_list('order_id', flat=True))
    if not credits and not debits and not cash_order_ids:
        return set()
    scope = (Q(intent__order__order_no__in={row[-1] for row in credits | debits}) | Q(intent__order_id__in=cash_order_ids))
    payments = OrderAddonPayment.objects.filter(intent__order__direct_payment__isnull=True).filter(scope)
    mixed = payments.filter(
        (Q(intent__confirmation_coin_units_per_coin=COIN_HUNDREDTHS)
         & (Q(intent__gift__gt=0) | Q(intent__compensation__gt=0)))
        | Q(benefit_terms__has_key='mixed_precise_sources'))
    orders = {order_id for order_id, wallet_id, account_id, user_id, number in mixed.values_list(
        'intent__order_id', 'buyer_transaction__wallet_id', 'intent__provider_id',
        'intent__order__provider_id', 'intent__order__order_no')
            if (wallet_id, number) in credits or (account_id, user_id, number) in debits or order_id in cash_order_ids}
    team_payments = payments.filter(intent__order__required_provider_count=2).select_related(
        'intent__order__precise_settlement', 'buyer_transaction')
    team_order_ids = set()
    for payment in team_payments:
        if is_precise_team_payment(payment):
            order = payment.intent.order
            team_order_ids.add(order.pk)
            if (payment.buyer_transaction.wallet_id, order.order_no) in credits or order.pk in cash_order_ids:
                orders.add(order.pk)
    if debits and team_order_ids:
        seats = OrderPreciseSettlementShare.objects.filter(settlement__order_id__in=team_order_ids).values_list(
            'settlement__order_id', 'provider_account_id', 'provider_id', 'settlement__order__order_no')
        orders.update(order_id for order_id, account_id, user_id, number in seats if (account_id, user_id, number) in debits)
    return orders


def verify_purchase(order, intent, wallet, *, lock):
    from engagement.selected_funding_precision import uses_precise_funding, verify_sources as verify_selected_sources
    from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
    from users.models import EscortProfile
    from .addon_payment import _commission_plan
    from .precise_settlement import verify_plan
    from .precise_discount_addon_funding import verify_purchase_funding
    from .precise_discount_funding import recorded, supported_at_checkout, verified_capacity_locked
    from .precise_addon_store_funding import has_funding_terms, principal_group_payment, quote as funding_quote
    from .points_funding_plan import PointsFundingPlanError
    from .precise_team_retained_addon import independent_staff_intent, staff_order, verify_staff_reservation

    if (not getattr(settings, 'ORDINARY_SERVICE_FUNDING_ENABLED', False)
            or order.status != order.Status.IN_SERVICE or order.settled_at
            or not wallet or wallet.coin_units_per_coin != COIN_HUNDREDTHS
            or wallet.account_id != intent.buyer_id or wallet.user_id != order.customer_id
            or order.aftersales.filter(status='OPEN').exists()):
        raise ValidationError('当前订单尚不能按百分位支付加购')
    existing = list(OrderAddonPayment.objects.filter(intent__order=order).select_related('intent'))
    plan = OrderPreciseSettlement.objects.select_related('payment__wallet').filter(order=order).first()
    if not plan:
        raise ValidationError('加购缺少原百分位主单分账')
    fee, funding, covered = _commission_plan(intent, 0, wallet=wallet)
    discount_funded = recorded(order)
    already_funded = any(has_funding_terms(row) for row in existing)
    had_refunds = order.addon_refunds.exists()
    staff = staff_order(order, plan)
    team = staff or team_addons_supported(order, plan)
    if staff and (len(existing) > 1 or not independent_staff_intent(intent) or order.refund_records.exists()
                  or any((row.intent.provider_id, row.intent.segment_id) != (intent.provider_id, intent.segment_id)
                         for row in existing)
                  or order.payment_status != order.PaymentStatus.PAID
                  or order.work_stints.filter(Q(completed_at__isnull=False) | Q(released_at__isnull=False)).exists()
                  or order.providers.filter(settled_at__isnull=False).exists()):
        raise ValidationError('客服双陪须核对同一履约段内至多两笔本金恰能支付本人收益的加购')
    terms = None
    try:
        if funding.additional_store_funding_units and supported_at_checkout(funding.additional_store_funding_units):
            terms = funding_quote(order, intent, plan, covered=_hundredths(covered))
        group_funding = bool(terms or already_funded)
        if existing:
            same_segment = all((row.intent.segment_id, row.intent.provider_id) == (intent.segment_id, intent.provider_id)
                               for row in existing)
            if discount_funded:
                matching = bool(terms) and all(has_funding_terms(row) for row in existing)
            elif group_funding:
                matching = (bool(terms or _principal_intent(intent))
                            and all(has_funding_terms(row) or principal_group_payment(row) for row in existing))
            elif team:
                matching = not funding.additional_store_funding_units and all(not row.funding_required for row in existing)
            else:
                matching = _principal_intent(intent) and all(_principal_intent(row.intent) for row in existing)
            if ((not same_segment and not team)
                    or not matching or (had_refunds and not already_funded)):
                raise ValidationError('继续加购须核对同一履约段的原付款')
        share = _original_provider(order, intent, plan, own_funding=group_funding)
        verify_plan(order, plan, list(order.providers.order_by('pk')))
        if uses_precise_funding(order):
            if plan.payment.wallet_id != wallet.pk:
                raise ValidationError('主单原本金来源待核对')
            sources = verify_selected_sources(order, plan.payment, lock=lock)
            if discount_funded and not already_funded:
                if lock:
                    capacity = verified_capacity_locked(order)
                    if not capacity.fully_funded:
                        raise ValidationError('请先核对主单足额到账补资')
                else:
                    verify_purchase_funding(order)
            elif staff:
                if not all(sources[kind] > 0 for kind in ('PREPAID', 'GIFT', 'COMPENSATION')):
                    raise ValidationError('客服双陪保留加购须核实主单原本金、赠送和赔付')
                verify_staff_reservation(order, plan, cutoff=timezone.now(), verify_usage=True)
            elif not discount_funded and sources['PREPAID'] != -plan.payment.amount:
                raise ValidationError('主单原本金来源待核对')
        else:
            snapshot = verify_default_principal_posting(order, wallet)
            sources = verified_sources(order, snapshot, lock=lock)
            if any(item.kind != 'PREPAID' or item.refunded_amount for item in sources):
                raise ValidationError('主单原本金来源待核对')
        if already_funded and (discount_funded or had_refunds):
            if lock:
                verified_capacity_locked(order)
            else:
                from .precise_addon_funding_release import verify_reporting_history

                verify_reporting_history(order, before=timezone.now(), plan=plan)
    except (SettlementError, PointsFundingPlanError) as exc:
        raise ValidationError(str(exc)) from exc
    if funding.additional_store_funding_units and terms is None:
        raise ValidationError('加购原本金不足以覆盖陪玩收益，须先核对补资')
    split = precise_principal_split(intent)
    shop = split['shop_income'] if split else _hundredths(fee)
    if already_funded and _principal_intent(intent) and order.service_funding_allocations.exists():
        try:
            if lock:
                capacity = verified_capacity_locked(order)
                required, allocated = capacity.required, capacity.allocated
            else:
                required = amounts_for_order(order, plan).store_funding_required
                allocated = sum(order.service_funding_allocations.values_list('amount', flat=True))
            if allocated > max(required - shop, 0):
                raise ValidationError('本次加购会使整单已分配补资超过净缺口')
        except (SettlementError, PointsFundingPlanError) as exc:
            raise ValidationError('本次加购的原补资待核对') from exc
    if not (intent.gift or intent.compensation) and shop and shop >= share.provider_income:
        raise ValidationError('原主单待结收益不足以覆盖加购全退')
    profile = EscortProfile.objects.filter(account_id=share.provider_account_id, user_id=share.provider_id).first()
    if (not profile or profile.deposit_mode != 'CASH' or profile.deposit_paid < profile.effective_deposit_required
            or not Wallet.objects.filter(account_id=share.provider_account_id, user_id=share.provider_id,
                                         is_active=True, coin_units_per_coin=COIN_HUNDREDTHS).exists()
            or not Wallet.objects.filter(account__isnull=True, user__username=settings.PLATFORM_SYSTEM_USERNAME,
                                         is_active=True, coin_units_per_coin=COIN_HUNDREDTHS).exists()):
        raise ValidationError('加购陪玩押金或收款钱包待核对')
    if team:
        from wallet.deposit_amounts import precise_cash_deposit_ready

        if not precise_cash_deposit_ready(profile):
            raise ValidationError('双陪加购的原席位押金待核对')
    return terms


@dataclass(frozen=True)
class AddonAmounts:
    payment: OrderAddonPayment
    provider: int
    shop: int
    main_deduction: int
    zero_main_refund_id: int | None = None
    cash_deficit: int = 0


@dataclass(frozen=True)
class AddonTotals:
    lines: tuple[AddonAmounts, ...]
    funding_released: int = 0
    store_funding_required: int | None = None
    main_shop_used: int = 0
    main_shortfall_reduced: int = 0

    @property
    def provider(self):
        return sum(line.provider for line in self.lines)

    @property
    def shop(self):
        return sum(line.shop for line in self.lines)

    @property
    def main_deduction(self):
        return sum(line.main_deduction for line in self.lines)

    @property
    def main_shop_credit(self):
        return self.main_deduction - self.funding_released - self.main_shop_used - self.main_shortfall_reduced

    @property
    def zero_main_refund_id(self):
        return next((line.zero_main_refund_id for line in self.lines if line.zero_main_refund_id), None)


def _mixed_pending(payment, amount, refunded_before, *, before):
    from .addon_payment import verify_original_payment
    from .precise_addon_store_funding import funded_principal_payment, funding_group, group_share, verify as verify_own_funding

    own = verify_own_funding(payment)
    grouped_principal = funded_principal_payment(payment)
    funded = bool(own) or grouped_principal
    if (refunded_before < 0 or (payment.funding_required and not own)
            or not 0 < amount <= payment.intent.amount - refunded_before):
        return None
    terms = group_share(payment) if grouped_principal else own
    provider_income = terms['income'] if terms else _hundredths(payment.provider_income)
    prior, raw = _hundredths(refunded_before), _hundredths(amount)

    def pending_rows(candidate):
        deductions = candidate.refund_earning_deductions.all()
        if before is not None:
            deductions = deductions.filter(refund__buyer_transaction__created_at__lt=before)
        return deductions

    own_rows = pending_rows(payment)
    used = _funded_pending_used(payment, own_rows) if funded else prior
    replay_raw = grouped_principal or (funded and own_rows.filter(coin_units_per_coin=COIN_HUNDREDTHS).exists())
    intent = payment.intent
    addon_before = max(provider_income - used, 0)
    addon = min(raw, addon_before)
    lines = [[payment.pk, intent.segment_id, addon]] if addon else []
    if addon == raw:
        return addon, addon_before, 0, 0, lines if replay_raw else None
    plan = OrderPreciseSettlement.objects.filter(
        order_id=intent.order_id, coin_units_per_coin=COIN_HUNDREDTHS).first()
    if not plan:
        return None
    try:
        share = _original_provider(intent.order, intent, plan, own_funding=funded)
    except SettlementError:
        return None
    main_used = max(prior - provider_income, 0)
    if funded:
        refunds = intent.order.addon_refunds.all()
        if before is not None:
            refunds = refunds.filter(buyer_transaction__created_at__lt=before)
        main_used = 0
        for terms, legacy in refunds.values_list('proposal__precise_pending_plan', 'main_pending_deduction'):
            if terms is not None and not isinstance(terms, dict):
                raise ValidationError('混合加购原主单待结承担待核对')
            amount_used = (terms or {}).get('main_pending_deduction', _hundredths(legacy))
            if type(amount_used) is not int or amount_used < 0:
                raise ValidationError('混合加购原主单待结承担金额待核对')
            main_used += amount_used
    main_before = max(share.current_income - main_used, 0)
    main = min(raw - addon, main_before)
    remaining = raw - addon - main
    if funded and remaining:
        supporting = []
        for sibling in funding_group(intent.order, before=before):
            if sibling.pk == payment.pk:
                continue
            verify_original_payment(sibling)
            terms = group_share(sibling)
            take = min(remaining, max(terms['income'] - _funded_pending_used(sibling, pending_rows(sibling)), 0))
            if take:
                supporting.append([sibling.pk, sibling.intent.segment_id, take])
                remaining -= take
            if not remaining:
                return addon, addon_before, main, main_before, lines + supporting
        if supporting:
            return addon, addon_before, main, main_before, lines + supporting
    return addon, addon_before, main, main_before, lines if replay_raw else None


def pending_refund_deductions(payment, amount, *, refunded_before=None, before=None):
    """Allocate a refund against the original provider's remaining pending income."""
    if refunded_before is None:
        refunded_before = sum(payment.refund_records.values_list('amount', flat=True))
    if not 0 < amount <= payment.intent.amount - refunded_before or amount % LEGACY_COIN_UNITS:
        return None
    if is_precise_team_payment(payment):
        plan = precise_pending_plan(payment, amount, refunded_before=refunded_before, before=before)
        return (amount, 0) if plan else None
    from .points_service_payment import uses_native_payment
    from .precise_addon_store_funding import TERMS, funded_principal_payment
    if uses_native_payment(payment.intent.order):
        from .points_native_addon import legacy_income_projection, original_main_income

        split = original_principal_split(payment)
        if not split or refunded_before < 0:
            return None
        addon_pending = min(amount, max(payment.provider_income - refunded_before, 0))
        main_available = max(legacy_income_projection(original_main_income(payment.intent.order))
                             - max(refunded_before - payment.provider_income, 0), 0)
        return addon_pending, min(amount - addon_pending, main_available)
    grouped_principal = funded_principal_payment(payment)
    if payment.intent.gift or payment.intent.compensation or grouped_principal:
        if not grouped_principal and TERMS not in payment.benefit_terms and has_other_paid_addons(payment):
            return None
        pending = _mixed_pending(payment, amount, refunded_before, before=before)
        if pending is None:
            return None
        addon, _, main, _, lines = pending
        if lines is not None:
            total_addons = sum(line[2] for line in lines)
            projected_addon = total_addons // COIN_HUNDREDTHS_PER_LEGACY_UNIT
            return projected_addon, (amount - projected_addon if total_addons + main == _hundredths(amount)
                                     else main // COIN_HUNDREDTHS_PER_LEGACY_UNIT)
        projected_addon = addon // COIN_HUNDREDTHS_PER_LEGACY_UNIT
        if TERMS in payment.benefit_terms and addon + main == _hundredths(amount):
            return projected_addon, amount - projected_addon
        return projected_addon, main // COIN_HUNDREDTHS_PER_LEGACY_UNIT
    if has_other_paid_addons(payment):
        if not _principal_intent(payment.intent):
            return None
        plan = precise_pending_plan(payment, amount, refunded_before=refunded_before, before=before)
        return (amount, 0) if not plan['main_pending_deduction'] else None
    addon_pending = min(amount, max(payment.provider_income - refunded_before, 0))
    return addon_pending, amount - addon_pending


def refund_terms_digest(proposal, plan):
    if not uses_cash_deposit(plan) and (not isinstance(plan, dict) or plan.get('version') != 6):
        return ''
    from stores.context import current_store
    from .points_addon_receipt_usage import digest

    return digest({'store': current_store().slug, 'proposal': proposal.pk, 'case': proposal.case_id,
                   'case_opened_at': proposal.case_opened_at.isoformat(), 'case_request_id': proposal.case_request_id,
                   'plan': plan, 'sources': proposal.source_plan, 'explanation': proposal.explanation})


def verify_refund_terms_decisions(proposal, plan):
    expected = refund_terms_digest(proposal, plan)
    if any(recorded != (expected if accepted is not None else '')
           for accepted, recorded in proposal.decisions.values_list('accepted', 'cash_terms_digest')):
        raise ValidationError('百分位加购原退款承担确认凭证待核对')


def verify_precise_refund_decisions(proposal, decisions, *, before):
    intent = proposal.payment.intent
    decision_times = [row[3] for row in decisions]
    if ({row[:3] for row in decisions} != {(intent.buyer_id, 'BOSS', True),
                                          (intent.provider_id, 'PROVIDER', True)}
            or len(decision_times) != 2 or any(not at or timezone.is_naive(at)
            or not proposal.created_at <= at <= before for at in decision_times)
            or max(decision_times) != proposal.accepted_at):
        raise ValidationError('百分位加购原双方确认及时间待核对')
    verify_refund_terms_decisions(proposal, proposal.precise_pending_plan)


def timely_case_opening(order, opened_at):
    from engagement.confirmation import aftersale_deadline

    if opened_at is None or timezone.is_naive(opened_at):
        return False
    if order.completed_at is None:
        return order.status != order.Status.COMPLETED
    deadline = aftersale_deadline(order)
    return bool(deadline and opened_at < deadline)


def _mature_team_refund_share(payment, cutoff):
    from wallet.settlement_clocks import receipt, validate_receipt

    intent = payment.intent
    order = intent.order
    share = order.precise_settlement.shares.select_related('assignment').filter(
        provider_account_id=intent.provider_id, assignment__provider_account_id=intent.provider_id,
        assignment__order=order, version=0).first()
    if share is None:
        raise ValidationError('双陪加购的原席位待核对')
    clock = receipt(order, 'PRECISE_SHARE', share.pk, 'PERSON')
    posted_at = share.posted_at
    observations = (posted_at, share.assignment.settled_at, clock.observed_at if clock else None)
    if not any(at is not None and (cutoff is None or at < cutoff) for at in observations):
        return None
    try:
        if (not posted_at or share.assignment.settled_at != posted_at or not clock
                or clock.observed_at != posted_at or clock.deadline_at is not None):
            raise SettlementError('原席位和实际入账时点不一致')
        validate_receipt(clock.clock_evidence, posted_at, None)
    except SettlementError as exc:
        raise ValidationError('双陪加购的逐席入账时钟待核对') from exc
    return share


def verify_refund_episode(payment, refund, *, next_opened_at=None, refund_as_of=None):
    from .addon_refund import case_opening_records
    from .addon_payment import addon_payment_period
    from .points_service_payment import uses_native_payment
    from .precise_addon_store_funding import funded_refund_payment

    proposal = refund.proposal
    case, opened = proposal.case, proposal.case_opened_at
    if (case.order_id != payment.intent.order_id or not timely_case_opening(payment.intent.order, opened)
            or not proposal.case_request_id
            or not proposal.accepted_at or not opened <= proposal.created_at <= proposal.accepted_at
                <= refund.buyer_transaction.created_at <= refund.created_at):
        raise ValidationError('百分位加购退款时点或原售后待核对')
    precise_plan = proposal.precise_pending_plan
    mixed = bool(payment.intent.gift or payment.intent.compensation)
    posted_at = refund.created_at
    funded = funded_refund_payment(payment)
    order = payment.intent.order
    team = is_precise_team_payment(payment)
    matured_at = order.settled_at if funded or (mixed and precise_plan) else None
    ordered_tie = False
    if team:
        share = _mature_team_refund_share(payment, refund_as_of)
        matured_at = share.posted_at if share else None
        if share and matured_at == refund.created_at:
            from .precise_staff_addon_refund import original_payments, tied_payout_follows_refund

            ordered_tie = (payment.pk in {row.pk for row in original_payments(order, order.precise_settlement)}
                           and tied_payout_follows_refund(refund, share))
    if matured_at and ((refund.created_at >= matured_at and not ordered_tie)
            or (refund.provider_transaction_id and refund.provider_transaction.created_at >= matured_at)):
        raise ValidationError('加购退款晚于原收益成熟时点')
    payments = OrderAddonPayment.objects.filter(intent__order=order)
    if refund_as_of is not None:
        payments = payments.filter(addon_payment_period(end=refund_as_of))
    later_payments = payments.filter(Q(paid_at__gt=opened) | Q(buyer_transaction__created_at__gt=opened))
    multiple = payments.exclude(pk=payment.pk).exists()
    if multiple:
        previous = order.addon_refunds.exclude(pk=refund.pk).filter(
            Q(proposal__case_opened_at__lt=opened) | Q(created_at__lte=refund.created_at)
            | Q(buyer_transaction__created_at__lte=refund.created_at))
        if (not order.addon_refunds.filter(pk=refund.pk, payment=payment).exists()
                or previous.filter(Q(created_at__gte=opened) | Q(buyer_transaction__created_at__gte=opened)
                                   | Q(proposal__case_opened_at__gte=opened)
                                   | ~Q(proposal__case_id=case.pk)).exists()
                or (later_payments.filter(pk=payment.pk).exists() if funded else later_payments.exists())
                or (not funded and (not precise_plan or not (_principal_intent(payment.intent) or team)
                    or refund.amount != refund.addon_pending_deduction or refund.main_pending_deduction
                    or refund.wallet_deduction or refund.deposit_deduction or refund.rounding_surplus
                    or (precise_plan.get('version') == 2 and _pending_scope_refunds(payment, previous).exists())))
                or (order.settled_at and refund.created_at > order.settled_at)):
            raise ValidationError('各笔加购退款的原付款、售后顺序或待结承担待核对')
    if payment.intent.gift or payment.intent.compensation or precise_plan:
        from console.models import AdminAuditLog
        from .addon_refund import _wallet_execution_receipt
        decisions = list(proposal.decisions.values_list('account_id', 'role', 'accepted', 'decided_at'))
        verify_precise_refund_decisions(proposal, decisions, before=refund.buyer_transaction.created_at)
        path = f'/api/admin/orders/{refund.order_id}/addons/payments/{payment.pk}/refund-proposals/{proposal.pk}/execute/'
        audit = list(AdminAuditLog.objects.filter(resource='addon-refund', object_id=str(refund.pk),
            method='POST', path=path, status_code=200).values_list('operator_account_id', 'request_body', 'created_at')[:2])
        expected = {'order_id': refund.order_id, 'payment_id': payment.pk, 'proposal_id': proposal.pk,
                    'amount': refund.amount, 'buyer_transaction_id': refund.buyer_transaction_id,
                    'coin_units_per_coin': COIN_HUNDREDTHS,
                    **({'precise_pending_plan': precise_plan} if precise_plan else {})}
        if (len(audit) != 1 or audit[0][:2] != (refund.operator_id, expected)
                or not _wallet_execution_receipt(proposal, refund, verify_payment=False)):
            raise ValidationError('百分位加购原退款流水及操作凭证待核对')
        if mixed and uses_cash_deposit(precise_plan):
            posted_at = audit[0][2]
            if (posted_at < refund.created_at or refund.deposit_deficits.filter(
                    Q(created_at__gt=posted_at) | Q(source_store_transaction__created_at__gt=posted_at)).exists()):
                raise ValidationError('混合加购的现金押金扣款晚于原退款执行凭证')
    entries = case_opening_records(case, payment.pk, proposal.case_request_id, opened)
    if (len(entries) != 1 or entries[0].get('affected_segment_ids') != [payment.intent.segment_id]
            or entries[0].get('affected_provider_account_ids') != [payment.intent.provider_id]):
        raise ValidationError('百分位加购退款的原付款售后待核对')
    opening_index = case.history.index(entries[0])
    if multiple or uses_native_payment(payment.intent.order):
        following = next((entry for entry in case.history[opening_index + 1:] if entry.get('status') == 'OPEN'), None)
        if following:
            stamp = following.get('created_at')
            try:
                next_opened_at = parse_datetime(stamp) if isinstance(stamp, str) else None
            except ValueError:
                next_opened_at = None
            if not next_opened_at or timezone.is_naive(next_opened_at) or next_opened_at <= opened:
                raise ValidationError('各笔加购的原售后轮次顺序待核对')
            if next_opened_at <= refund.created_at:
                raise ValidationError('加购返款晚于下轮开案')
    if next_opened_at is None and case.created_at != opened:
        next_opened_at = case.created_at
    if next_opened_at is None and case.status == 'OPEN':
        if matured_at or (funded and later_payments.exists()):
            raise ValidationError('混合加购原售后尚未结案，收益成熟待核对')
        return
    end_index = len(case.history)
    if next_opened_at is not None:
        following_openings = [index for index, entry in enumerate(case.history) if entry.get('status') == 'OPEN'
                              and entry.get('created_at') == next_opened_at.isoformat()]
        if len(following_openings) != 1 or following_openings[0] <= opening_index:
            raise ValidationError('百分位加购缺少下轮开案凭证')
        end_index = following_openings[0]
    closures = [entry for entry in case.history[opening_index + 1:end_index]
                if entry.get('status') == 'RESOLVED'
                and entry.get('client_request_id') == proposal.case_request_id
                and entry.get('created_at') == opened.isoformat() and entry.get('addon_payment_id') == payment.pk]
    if len(closures) != 1:
        raise ValidationError('百分位加购原售后结案待核对')
    closure = closures[0]
    try:
        resolved = parse_datetime(closure.get('resolved_at', ''))
    except (TypeError, ValueError) as exc:
        raise ValidationError('百分位加购上轮结案时间待核对') from exc
    if (not resolved or timezone.is_naive(resolved) or resolved < posted_at
            or (funded and resolved > timezone.now())
            or not closure.get('operator_id')
            or closure.get('affected_segment_ids') != entries[0].get('affected_segment_ids')
            or closure.get('affected_provider_account_ids') != entries[0].get('affected_provider_account_ids')
            or (next_opened_at is not None and resolved >= next_opened_at)
            or (funded and later_payments.filter(Q(paid_at__lte=resolved)
                                                | Q(buyer_transaction__created_at__lte=resolved)).exists())
            or (matured_at is not None and resolved > matured_at)
            or (next_opened_at is None and (case.status != 'RESOLVED' or resolved != case.resolved_at
                                          or closure.get('operator_id') != case.operator_id))):
        raise ValidationError('百分位加购须核对原结案以及再次开案的顺序')


def amounts_for_order(order, plan, *, mixed_refund_cutoff=None, team_period_end=None):
    """Verify each independent payment and keep the original main share."""
    from .addon_payment import addon_payment_period, verify_order_debit_links
    from .precise_addon_store_funding import funding_group, has_funding_terms

    purchase_rows = OrderAddonPayment.objects.filter(intent__order=order)
    settlements = plan.addon_settlements.all()
    refunds = order.addon_refunds.all()
    if team_period_end is not None:
        purchase_rows = purchase_rows.filter(addon_payment_period(end=team_period_end))
        settlements = _team_settlements_before(settlements, team_period_end)
        refunds = refunds.filter(mixed_refund_movements(end=team_period_end))
    payments = list(purchase_rows.select_related('intent__segment__attribution', 'buyer_transaction__wallet').order_by('pk'))
    try:
        verify_order_debit_links(order, table_exists=True, before=team_period_end)
    except ValidationError as exc:
        raise SettlementError(str(exc)) from exc
    if not payments:
        if settlements.exists():
            raise SettlementError('缺少已结算加购的原付款')
        return None
    from .precise_team_retained_addon import staff_order, verify_staff_reservation

    if staff_order(order, plan):
        if (len(payments) > 2
                or len({(row.intent.provider_id, row.intent.segment_id) for row in payments}) != 1
                or any(row.funding_required for row in payments)):
            raise SettlementError('客服双陪须核对同一履约段内至多两笔自足原加购付款')
        try:
            if refund := refunds.first():
                from .precise_staff_addon_refund import verify

                verify(refund)
            for payment in payments:
                verify_staff_reservation(order, plan, cutoff=payment.paid_at, verify_usage=False)
        except ValidationError as exc:
            raise SettlementError('客服双陪加购前的主单补资待核对') from exc
    funded = any(has_funding_terms(payment) for payment in payments)
    team = team_addons_supported(order, plan)
    if len(payments) > 1:
        try:
            if funded:
                funding_group(order, payments=payments)
            elif (not team and (len({payment.intent.segment_id for payment in payments}) != 1
                    or not all(_principal_intent(payment.intent) for payment in payments))):
                raise ValidationError('多笔百分位加购须核对同一履约段的原本金付款')
            if refunds.exclude(payment_id__in={payment.pk for payment in payments}).exists():
                raise ValidationError('多笔百分位加购须核对原退款付款')
            cutoff = team_period_end - timedelta(microseconds=1) if team_period_end is not None else None
            verify_multi_refund_links(order, cutoff=cutoff)
        except ValidationError as exc:
            raise SettlementError(str(exc)) from exc
    parts = tuple(_payment_amounts(order, plan, payment, group_funded=funded,
                                  mixed_refund_cutoff=mixed_refund_cutoff, team_period_end=team_period_end)
                  for payment in payments)
    if team and (funded or any(part.main_deduction for part in parts)):
        raise SettlementError('双陪加购须分别核对各自的原本金')
    if funded:
        from .precise_discount_funding import SHORTFALL_KEY, recorded

        main_shortfall = order.funding_terms[SHORTFALL_KEY] if recorded(order) else 0
        main_deduction = sum(line.main_deduction for line in parts)
        main_shortfall_reduced = min(main_shortfall, main_deduction)
        deficit = sum(line.cash_deficit for line in parts)
        main_used = min(plan.shop_income + main_deduction - main_shortfall_reduced, deficit)
        remaining = deficit - main_used
        net = []
        for line in parts:
            used = min(remaining, line.shop)
            net.append(replace(line, shop=line.shop - used))
            remaining -= used
        return AddonTotals(tuple(net), store_funding_required=remaining + main_shortfall - main_shortfall_reduced,
                          main_shop_used=main_used, main_shortfall_reduced=main_shortfall_reduced)
    from .precise_discount_funding import recorded
    if not recorded(order):
        return AddonTotals(parts)
    from .precise_discount_addon_funding import funded_payment, funding_reduction
    payment = funded_payment(order)
    if len(parts) != 1 or not payment:
        raise SettlementError('补资主单须核对唯一原混合加购付款')
    try:
        released = funding_reduction(order, payment, cutoff=mixed_refund_cutoff)
    except ValidationError as exc:
        raise SettlementError('加购实际退款的补资释放待核对') from exc
    if released > parts[0].main_deduction:
        raise SettlementError('原补资释放超过加购实际冲减的主单收益')
    return AddonTotals(parts, released)


def _payment_amounts(order, plan, payment, *, group_funded=False, mixed_refund_cutoff=None, team_period_end=None):
    from .addon_payment import _verify_intent, verify_receipt
    from .precise_addon_store_funding import verify as verify_own_funding
    try:
        _verify_intent(payment.intent, order)
        verify_receipt(payment, mixed_refund_cutoff=mixed_refund_cutoff, refund_as_of=team_period_end)
        funding = verify_own_funding(payment)
        split = original_principal_split(payment)
    except ValidationError as exc:
        raise SettlementError(str(exc)) from exc
    share = _original_provider(order, payment.intent, plan, own_funding=group_funded)
    if (payment.buyer_transaction.wallet_id != plan.payment.wallet_id
            or payment.buyer_transaction.created_at < plan.payment.created_at
            or payment.inviter_id or payment.funding_required and not funding or payment.handovers.exists()):
        raise SettlementError('百分位加购原资金或履约归属待核对')
    original_provider = funding['income'] if funding else split['provider_income'] if split else _hundredths(payment.provider_income)
    original_shop = split['shop_income'] if split else _hundredths(payment.store_income)
    refund_rows = payment.refund_records.select_related('proposal', 'buyer_transaction')
    deductions = payment.refund_earning_deductions.all()
    if team_period_end is not None:
        refund_rows = refund_rows.filter(mixed_refund_movements(end=team_period_end))
        deductions = deductions.filter(refund__buyer_transaction__created_at__lt=team_period_end)
    refunds = list(refund_rows)
    mixed = bool(payment.intent.gift or payment.intent.compensation)
    exact = list(deductions.filter(coin_units_per_coin=COIN_HUNDREDTHS).select_related('refund__proposal', 'refund__payment'))
    if exact and not group_funded:
        deduction = sum(row.amount for row in exact)
        if (deduction > original_provider or deductions.exclude(coin_units_per_coin=COIN_HUNDREDTHS).exists()
                or any(row.refund.order_id != order.pk or row.segment_id != payment.intent.segment_id
                       or not uses_raw_deductions(row.refund.proposal.precise_pending_plan) for row in exact)):
            raise SettlementError('百分位跨加购原扣减待核对')
        try:
            for row in exact:
                if row.refund.payment_id != payment.pk:
                    verify_receipt(row.refund.payment, refund_as_of=team_period_end)
        except ValidationError as exc:
            raise SettlementError(str(exc)) from exc
        if mixed:
            from .compensation import returned_addon_collection
            original_shop += sum(sum(entry['amount_raw'] for entry in refund.proposal.source_plan
                                     if entry['kind'] in ('GIFT', 'COMPENSATION'))
                                 - returned_addon_collection(payment, refund.proposal.source_plan) for refund in refunds)
        return AddonAmounts(payment, original_provider - deduction, original_shop, 0)
    if not refunds and not group_funded:
        return AddonAmounts(payment, original_provider, original_shop, 0)
    from .addon_refund import _execution_receipt
    from .addon_refund_share_allocation import verify as verify_share_allocations
    main_deduction = sum(refund.proposal.precise_pending_plan['main_pending_deduction'] if
                         (split or ((mixed or group_funded) and refund.proposal.precise_pending_plan))
                         else _hundredths(refund.main_pending_deduction) for refund in refunds)
    zero_main = None
    if ((group_funded and main_deduction > 0) or (mixed and main_deduction == share.current_income > 0)):
        exhaustion = [refund.pk for refund in refunds if (terms := refund.proposal.precise_pending_plan)
                      and terms['main_pending_deduction'] == terms['main_income_before'] > 0]
        if len(exhaustion) == 1:
            zero_main = exhaustion[0]
    if main_deduction >= share.current_income > 0 and zero_main is None:
        raise SettlementError('百分位加购退款的主单待结余额待核对')
    for refund in refunds:
        if not _execution_receipt(refund.proposal, refund, verify_payment=False):
            raise SettlementError('百分位加购退款原凭证待核对')
        try:
            verify_share_allocations(refund)
        except DjangoValidationError as exc:
            raise SettlementError('百分位加购退款的原份额待核对') from exc
    if group_funded:
        try:
            addon_deduction = _funded_pending_used(payment, payment.refund_earning_deductions.all())
        except ValidationError as exc:
            raise SettlementError(str(exc)) from exc
    else:
        addon_deduction = sum(refund.proposal.precise_pending_plan['addon_pending_deduction'] if split
                              else _hundredths(refund.addon_pending_deduction) for refund in refunds)
    provider = original_provider - addon_deduction
    shop = original_shop - main_deduction
    if mixed or group_funded:
        # Principal and the provider's verified wallet debits back the net split.
        sources = list(payment.allocations.filter(kind='PREPAID').values_list('amount', 'refunded_amount'))
        backing = sum(terms.get('wallet_or_deposit_deduction', terms.get('wallet_deduction', 0))
                      for refund in refunds if (terms := refund.proposal.precise_pending_plan))
        if team_period_end is not None:
            returned = sum(entry['amount_raw'] for refund in refunds for entry in refund.proposal.source_plan
                           if entry['kind'] == 'PREPAID')
        else:
            returned = sum(refunded for _, refunded in sources)
        from .compensation import collected, returned_addon_collection
        covered = collected(order, _hundredths(payment.intent.compensation), payment=payment, units=COIN_HUNDREDTHS)
        covered -= sum(returned_addon_collection(payment, r.proposal.source_plan) for r in refunds)
        shop = sum(paid for paid, _ in sources) - returned + covered + backing - provider
    if provider < 0 or (shop < 0 and not group_funded):
        raise SettlementError('百分位加购退款后的本金分账待核对')
    return AddonAmounts(payment, provider, max(shop, 0), main_deduction, zero_main, max(-shop, 0))


def refundable(order, payment, *, case=None):
    if (payment.coin_units_per_coin != COIN_HUNDREDTHS or order.settled_at
            or order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED)
            or sum(payment.refund_records.values_list('amount', flat=True)) >= payment.intent.amount
            or (case and (case.addon_payment_id != payment.pk or case.status != 'OPEN'
                          or not timely_case_opening(order, case.created_at)
                          or case.affected_provider_account_ids != [payment.intent.provider_id]
                          or case.affected_segment_ids != [payment.intent.segment_id]
                          or payment.refund_records.filter(proposal__case=case,
                              proposal__case_opened_at=case.created_at).exists()))):
        return False
    from .points_service_payment import uses_native_payment
    if uses_native_payment(order):
        from .points_native_addon import refundable as native_refundable
        return native_refundable(order, payment, case=case)
    from .staff_grab_funding import marked, recorded_shortfall

    if order.required_provider_count == 2 and marked(order) and recorded_shortfall(order):
        from .precise_staff_addon_refund import original_payments

        plan = getattr(order, 'precise_settlement', None)
        if (order.addon_refunds.exists() or order.providers.filter(settled_at__isnull=False).exists()
                or payment.pk not in {row.pk for row in original_payments(order, plan)}):
            return False
    team = is_precise_team_payment(payment)
    if order.required_provider_count == 2 and (not team
            or not pending_refund_deductions(payment, LEGACY_COIN_UNITS)):
        return False
    if has_other_paid_addons(payment):
        cutoff = case.created_at if case else timezone.now()
        if (order.addon_refunds.filter(
                Q(created_at__gte=cutoff) | Q(buyer_transaction__created_at__gte=cutoff)).exists()
                or OrderAddonPayment.objects.filter(intent__order=order).filter(
                Q(paid_at__gt=cutoff) | Q(buyer_transaction__created_at__gt=cutoff)).exists()):
            return False
        if not team and order.addon_refunds.filter(proposal__precise_pending_plan__version=2).exists():
            try:
                if not prior_cross_contribution(payment, before=cutoff):
                    return False
            except ValidationError:
                return False
    plan = OrderPreciseSettlement.objects.select_related('payment__wallet').filter(order=order).first()
    if not plan:
        return False
    try:
        from .precise_settlement import verify_plan
        shares = verify_plan(order, plan, list(order.providers.order_by('pk')))
    except SettlementError:
        return False
    if team:
        own = [row for row in shares.values() if row.provider_account_id == payment.intent.provider_id]
        return len(own) == 1 and not own[0].posted_at
    return bool(shares and all(not row.posted_at for row in shares.values()))


def _team_settlements_before(rows, cutoff):
    return rows.filter(Q(settled_at__lt=cutoff) | Q(income_transaction__created_at__lt=cutoff)
                       | Q(shop_income_transaction__created_at__lt=cutoff))


def verified_credits(order, plan, addons, shares, *, team_period_end=None):
    query = plan.addon_settlements.select_related('report', 'income_transaction__wallet', 'shop_income_transaction__wallet__user')
    if team_period_end is not None:
        query = _team_settlements_before(query, team_period_end)
    rows = list(query)
    team = bool(addons and team_addons_supported(order, plan))
    if not addons or (not plan.finalized_at and not team):
        if rows:
            raise SettlementError('存在与主单结算时点不一致的加购收益')
        return set()
    by_account = {share.provider_account_id: share for share in shares.values()}
    lines = [(line, by_account.get(line.payment.intent.provider_id)) for line in addons.lines]
    if any(share is None for _, share in lines):
        raise SettlementError('百分位加购缺少原陪玩席位')
    if team:
        lines = [(line, share) for line, share in lines if share.posted_at]
        if team_period_end is not None:
            lines = [(line, share) for line, share in lines if share.posted_at < team_period_end]
    receipts = {row.payment_id: row for row in rows}
    if len(rows) != len(lines) or set(receipts) != {line.payment.pk for line, _ in lines}:
        raise SettlementError('百分位加购结算缺少原收益凭证')
    credits = set()
    multiple = len(addons.lines) > 1
    for addon, share in lines:
        settled_at = share.posted_at if team else plan.finalized_at
        credits.update(_verified_receipt_credits(order, addon, receipts[addon.payment.pk], share,
                                                 settled_at=settled_at, multiple=multiple))
    return credits


def _income_remark(order, payment, kind, *, multiple):
    name = '加购收益' if kind == Transaction.TxType.INCOME else '加购门店收益'
    suffix = f'（付款 {payment.pk}）' if multiple else ''
    return f'订单 {order.order_no} {name}{suffix}'


def _verified_receipt_credits(order, addon, row, share, *, settled_at, multiple):
    from .precise_settlement import _valid_credit

    if (row.segment_id != addon.payment.intent.segment_id
            or row.amount != addon.provider or row.settled_at != settled_at
            or row.report.order_id != order.pk or row.report.provider_id != share.provider_id
            or row.report.provider_account_id != share.provider_account_id):
        raise SettlementError('百分位加购收益与原履约不一致')
    intent = addon.payment.intent
    team = order.required_provider_count == 2
    precise_refund = (addon.payment.refund_earning_deductions.filter(refund__proposal__precise_pending_plan__version=6).exists()
        or ((intent.gift or intent.compensation)
            and addon.payment.refund_records.filter(proposal__precise_pending_plan__version__in=(4, 5, 6)).exists()))
    credits = set()
    for amount, tx, kind in (
        (addon.provider, row.income_transaction, Transaction.TxType.INCOME),
        (addon.shop, row.shop_income_transaction, Transaction.TxType.SHOP_INCOME),
    ):
        if not amount and tx is None:
            continue
        if (not amount or not _valid_credit(tx, order_id=order.pk, amount=amount, kind=kind, units=COIN_HUNDREDTHS)
                or tx.created_at < addon.payment.buyer_transaction.created_at
                or (team and tx.created_at != settled_at)
                or (precise_refund and tx.created_at < row.settled_at)
                or ((team or multiple or precise_refund)
                    and tx.remark != _income_remark(order, addon.payment, kind, multiple=multiple))):
            raise SettlementError('百分位加购实际收益流水待核对')
        if (kind == Transaction.TxType.INCOME
                and (tx.wallet.account_id != share.provider_account_id or tx.wallet.user_id != share.provider_id)
                or kind == Transaction.TxType.SHOP_INCOME
                and (tx.wallet.account_id or not tx.wallet.user_id or tx.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME)):
            raise SettlementError('百分位加购入账钱包归属待核对')
        credits.add(tx.pk)
    return credits


def post_addon(order, plan, addon, report, trace_id, *, share, settled_at, multiple, posting_clock=None):
    from stores.db import transaction
    from wallet.notifier import notify_wallet_update
    from .services import _credit_wallet

    income = _credit_wallet(order=order, amount=addon.provider, tx_type=Transaction.TxType.INCOME,
        remark=_income_remark(order, addon.payment, Transaction.TxType.INCOME, multiple=multiple),
        event='order.settle.addon.provider', trace_id=trace_id,
        user_id=share.provider_id, account_id=share.provider_account_id, coin_units_per_coin=COIN_HUNDREDTHS,
        posting_clock=posting_clock)
    shop = _credit_wallet(order=order, amount=addon.shop, tx_type=Transaction.TxType.SHOP_INCOME,
        remark=_income_remark(order, addon.payment, Transaction.TxType.SHOP_INCOME, multiple=multiple),
        event='order.settle.addon.shop', trace_id=trace_id,
        platform=True, coin_units_per_coin=COIN_HUNDREDTHS, posting_clock=posting_clock)
    row = OrderAddonSettlement.objects.create(payment=addon.payment, segment_id=addon.payment.intent.segment_id,
        precise_settlement=plan, report=report, amount=addon.provider, income_transaction=income,
        shop_income_transaction=shop, settled_at=settled_at)
    for credit in (income, shop):
        if credit:
            transaction.on_commit(lambda wallet=credit.wallet: notify_wallet_update(wallet))
    return row


from .verify_memo import (  # noqa: E402
    memoized_result as _memoized_result,
    model_sig as _model_sig,
    obj_key as _obj_key,
    scoped_call as _scoped_call,
)

precise_pending_plan = _memoized_result(
    precise_pending_plan,
    lambda payment, amount, *, refunded_before=None, before=None, allow_cash_deposit=False: (
        _obj_key(payment), amount, refunded_before, before, allow_cash_deposit, _model_sig(getattr(payment, 'intent', None))),
)
_cross_pending_lines = _memoized_result(
    _cross_pending_lines,
    lambda payment, amount, *, before: (_obj_key(payment), amount, before, _model_sig(getattr(payment, 'intent', None))),
)
prior_cross_contribution = _memoized_result(
    prior_cross_contribution,
    lambda payment, *, before=None: (_obj_key(payment), before),
)
original_principal_split = _memoized_result(
    original_principal_split,
    lambda payment: (_obj_key(payment), _model_sig(getattr(payment, 'intent', None))),
)
is_precise_team_payment = _memoized_result(
    is_precise_team_payment,
    lambda payment: (_obj_key(payment), _obj_key(getattr(getattr(payment, 'intent', None), 'order', None))),
)
has_other_paid_addons = _memoized_result(
    has_other_paid_addons,
    lambda payment: (_obj_key(payment), getattr(getattr(payment, 'intent', None), 'order_id', None)),
)
amounts_for_order = _scoped_call(amounts_for_order)
pending_refund_deductions = _memoized_result(
    pending_refund_deductions,
    lambda payment, amount, *, refunded_before=None, before=None: (
        _obj_key(payment), amount, refunded_before, before, _model_sig(getattr(payment, 'intent', None))),
)
verify_pending_plan = _memoized_result(
    verify_pending_plan,
    lambda proposal, *, refunded_before=None: (_obj_key(proposal), refunded_before, _model_sig(proposal)),
)
team_addons_supported = _memoized_result(
    team_addons_supported,
    lambda order, plan: (_obj_key(order), _obj_key(plan), _model_sig(order), _model_sig(plan)),
)
