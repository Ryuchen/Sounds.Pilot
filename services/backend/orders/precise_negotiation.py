"""Original payment and income proof for an unpaid ordinary single-service agreement."""
from datetime import timedelta

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import has_precise_payment, verified_sources, verify_default_principal_posting
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.models import Transaction

from .precise_settlement_models import OrderPreciseSettlement
from .settlement import SettlementError, compute_provider_income


FIXED_REFUND_VERSION = 'precise_fixed_refund_version'
SELECTED_PRINCIPAL_REFUND_VERSION = 'precise_selected_principal_refund_version'
CASH_DEPOSIT_RECOVERY_VERSION = 'precise_cash_deposit_recovery_version'
VIP_RENEWAL_REFUND_VERSION = 'precise_vip_renewal_refund_version'
VIP_RENEWAL_FULL_WALLET_EVIDENCE = 'precise_vip_renewal_full_wallet'
ORDINARY_DISCOUNT_REFUND_VERSION = 'precise_ordinary_discount_refund_version'
ORDINARY_DISCOUNT_FULL_WALLET_EVIDENCE = 'precise_ordinary_discount_full_wallet'
STAFF_GRAB_FULL_WALLET_EVIDENCE = 'precise_staff_grab_full_wallet'


def applies(order):
    return OrderPreciseSettlement.objects.filter(order=order).exists()


def request_amount(order, amount, units, *, api_units=None):
    if api_units is None and not applies(order):
        if units not in (None, LEGACY_COIN_UNITS):
            raise ValidationError('协商金额单位待核对')
        return amount
    if type(units) is not int or units != COIN_HUNDREDTHS or type(amount) is not int or amount % COIN_HUNDREDTHS:
        raise ValidationError('请按百分位重新确认协商的整数店币金额')
    return convert_coin_units(amount, COIN_HUNDREDTHS, LEGACY_COIN_UNITS)


def exact_terms(basis):
    if not isinstance(basis, dict):
        return None
    return basis.get('partial_refund') or basis.get('commissioned_full_refund')


def terms_unit(basis):
    return COIN_HUNDREDTHS if exact_terms(basis) or (
        isinstance(basis, dict) and 'native_points_transfer' in basis) else LEGACY_COIN_UNITS


def is_mixed_full_refund(basis):
    selected = basis.get('selected_principal') if isinstance(basis, dict) else None
    return isinstance(selected, dict) and selected.get('version') == 3


def releases_funding_after_partial_refund(basis):
    selected = basis.get('selected_principal') if isinstance(basis, dict) else None
    return isinstance(selected, dict) and selected.get('version') == 4


def cash_deposit_recovery_allowed(order, basis):
    from .precise_team_recovery import needs_team_recovery

    if needs_team_recovery(basis):
        from .staff_grab_funding import marked

        return order.required_provider_count == 2 and marked(order)
    full = basis.get('commissioned_full_refund') if isinstance(basis, dict) else None
    if not full:
        return False
    selected = basis.get('selected_principal')
    default_principal = not selected and order.funding_terms is None
    discount = basis.get('ordinary_discount')
    selected_discount = discount and isinstance(selected, dict) and (
        selected.get('version') == 1 or is_mixed_full_refund(basis))
    staff_grab = basis.get('staff_grab') and is_mixed_full_refund(basis)
    return bool(isinstance(full, dict) and type(full.get('commission_rate')) is int and full['commission_rate'] > 0
        and not basis.get('partial_refund') and not basis.get('fixed_commission')
        and (default_principal or selected_discount or staff_grab)
        and order.required_provider_count == 1 and not hasattr(order, 'reservation'))


def agreement_cycles(basis):
    return (basis.get('team') or basis.get('selected_principal') or basis.get('fixed_commission')
            or basis.get('vip_renewal') or basis.get('ordinary_discount')) if isinstance(basis, dict) else None


def full_refund_wallet_key(basis):
    if not isinstance(basis, dict) or not basis.get('commissioned_full_refund'):
        return None
    if basis.get('vip_renewal'):
        return VIP_RENEWAL_FULL_WALLET_EVIDENCE
    if basis.get('ordinary_discount'):
        return ORDINARY_DISCOUNT_FULL_WALLET_EVIDENCE
    if basis.get('staff_grab') and is_mixed_full_refund(basis):
        return STAFF_GRAB_FULL_WALLET_EVIDENCE
    return None


def full_wallet_evidence(wallet, assignment, observed_at):
    return {'wallet_id': wallet.pk, 'account_id': assignment.provider_account_id,
            'provider_business_cycle': assignment.provider_business_cycle, 'available_before': wallet.balance,
            'coin_units_per_coin': wallet.coin_units_per_coin, 'observed_at': observed_at.isoformat()}


def _vip_renewal_basis(order, plan, assignment, *, returned, verified_before):
    from .models import OrderContinuation
    from .precise_vip_discount import verify_terms

    claim = OrderContinuation.objects.filter(continuation_order=order,
        verified_by__account_type='STAFF').select_related('original_order').first()
    participants = [{'provider_account_id': assignment.provider_account_id, 'provider_id': assignment.provider_id,
                     'provider_business_cycle': assignment.provider_business_cycle}]
    if (not claim or not claim.has_staff_verification() or not claim.verification_request_id
            or claim.participants != participants or not order.business_cycle or order.funding_terms is not None
            or claim.customer_id != order.customer_account_id or claim.business_cycle != order.business_cycle
            or claim.original_order.customer_account_id != claim.customer_id
            or claim.original_order.business_cycle != claim.business_cycle or claim.original_order.is_gift_snapshot
            or claim.original_order.source_order_id or not claim.original_order.created_at < order.created_at
            or not plan.payment.created_at <= claim.submitted_at <= claim.verified_at <= verified_before):
        raise ValidationError('百分位协商退款的原续单关联待核对')
    try:
        terms = verify_terms(order, plan, [assignment], returned=returned)
    except SettlementError as exc:
        raise ValidationError('百分位协商退款的原折扣签名待核对') from exc
    return terms, {'version': 1, 'continuation_id': claim.pk, 'original_order_id': claim.original_order_id,
                   'verified_by_id': claim.verified_by_id, 'verified_at': claim.verified_at.isoformat(),
                   'verification_request_id': claim.verification_request_id,
                   'customer_business_cycle': claim.business_cycle, 'provider_business_cycle': assignment.provider_business_cycle,
                   'vip_signature': plan.vip_discount_terms['signature']}


def project_amounts(result, basis, *, api_units=None, amount_fields=(), row_field=None, row_amount_fields=()):
    if basis is None and api_units is None:
        return result
    units = api_units if api_units is not None else basis['coin_units_per_coin']
    result = {**result, 'coin_units_per_coin': units}
    for name in amount_fields:
        if name in result:
            result[name] = convert_coin_units(result[name], LEGACY_COIN_UNITS, units)
    if row_field is not None and row_field in result:
        result[row_field] = [{**row, **{name: convert_coin_units(row[name], terms_unit(basis), units)
                                         for name in row_amount_fields if name in row}} for row in result[row_field]]
    return result


def basis_for(order, *, lock, refund=None, refund_amount=None, settlement_transactions=(), proposal_at=None, scope=(),
              previous=None, returned_total=None, team_case=None, verified_waiver_units=0):
    """Return the signed original inputs, before posting or on receipt recovery."""
    from .models import OrderPlatformSubsidy, OrderPrestartHandoff, OrderStatusLog
    from .precise_discount import requires_proof, verify_terms as verify_discount
    from .precise_discount_funding import SHORTFALL_KEY, recorded
    from .precise_settlement import verify_plan
    from .staff_grab_funding import agreement_basis as staff_agreement_basis, marked as staff_grab_order
    from engagement.selected_funding_precision import fingerprint_rows, verified_source_rows, verify_principal_for_negotiation

    plan = OrderPreciseSettlement.objects.filter(order=order).select_related('payment__wallet').first()
    assignments = list(order.providers.order_by('pk'))
    if order.required_provider_count == 2:
        from .precise_team_negotiation import basis_for as team_basis, is_followup_order, previous_for_case

        if not refund and is_followup_order(order):
            team_case = order.aftersales.filter(status='OPEN').first()
            previous = previous_for_case(order, team_case)
        return team_basis(order, plan, assignments, scope, refund=refund,
                          requested=refund.amount if refund else refund_amount or 0, lock=lock, previous=previous,
                          returned_total=returned_total if returned_total is not None else refund.amount if refund else None,
                          proposal_at=proposal_at, case=team_case)
    if (not plan or len(assignments) != 1 or order.required_provider_count != 1
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL
            or order.status not in (order.Status.IN_SERVICE, order.Status.COMPLETED)
            or not order.in_service_at or not refund and (order.consumption_confirmed_at or order.settled_at)
            or order.inviter_commission
            or order.addon_intents.filter(payment__isnull=False).exists()
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or OrderPrestartHandoff.objects.filter(order=order).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER).exists()):
        raise ValidationError('当前百分位订单的协商资金待核对')
    assignment = assignments[0]
    mode = assignment.commission_type
    fixed = mode == 'FIXED'
    selected = order.funding_terms is not None
    legacy_deduction = assignment.commission_fixed if fixed else 0
    rate = assignment.commission_rate
    requested = refund.amount if refund else refund_amount
    if requested is None:
        requested = order.amount
    partial = requested < order.amount
    vip = plan.vip_discount_terms is not None
    discounted = requires_proof(order, plan)
    staff_grab = staff_grab_order(order)
    if staff_grab and (not selected or fixed or vip or discounted):
        raise ValidationError('客服混合抢单的原付款或抽成待核对')
    if not staff_grab and (partial or selected or vip or discounted) and not order.status_logs.filter(action=OrderStatusLog.Action.ASSIGN,
            operator_account_id=order.customer_account_id, from_status=order.Status.PENDING,
            to_status=order.Status.GRABBED, reason='老板指定陪玩').exists():
        raise ValidationError('当前百分位部分退款须核对原老板指定席位')
    if (assignment.settlement_base != order.amount or mode not in ('PERCENT', 'FIXED')
            or (fixed and rate != 0)
            or not 0 <= rate < 100 or not assignment.provider_business_cycle
            or assignment.provider_income != compute_provider_income(order.amount, mode, rate, legacy_deduction)
            or order.provider_income != assignment.provider_income or order.shop_income != order.amount - order.provider_income
            or ((rate or partial or fixed or selected or vip or discounted) and
                ((order.original_amount != order.amount and not (vip or discounted))
                 or order.inviter_account_id or order.inviter_id))
            or (vip and (fixed or selected or discounted)) or (discounted and fixed)):
        raise ValidationError('陪玩原收益与百分位协商承担不一致')
    requested_hundredths = convert_coin_units(requested, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    to_reconcile = requested_hundredths + verified_waiver_units if refund else 0
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    principal = paid
    sources = None
    full_mixed = False
    release_partial = False
    if selected:
        from engagement.models import PointLedger
        if not refund and (order.funding_benefits_resolved_at or PointLedger.objects.filter(
                event_key=f'order:{order.pk}:points').exists()):
            raise ValidationError('已确认的消费积分须先核对，暂不能执行首次协商退款')
        if (discounted or staff_grab) and not partial:
            sources = verified_source_rows(order, plan.payment, lock=lock, fully_refunded=refund is not None)
            if any(row.lot.coin_units_per_coin != COIN_HUNDREDTHS for row in sources):
                raise ValidationError('已实扣的原资金批次记账单位待核对')
            full_mixed = any(row.kind != 'PREPAID' for row in sources)
            if staff_grab and not full_mixed:
                raise ValidationError('当前客服全退须核对原混合资金')
        else:
            funded_partial = partial and (staff_grab or discounted and recorded(order))
            sources = verify_principal_for_negotiation(order, plan.payment, returned=to_reconcile, lock=lock,
                                                       allow_mixed=partial and not fixed,
                                                       allow_nonprincipal_return=funded_partial)
            release_partial = funded_partial and requested_hundredths > sum(
                row.amount for row in sources if row.kind == 'PREPAID')
        principal = sum(row.amount for row in sources if row.kind == 'PREPAID')
        if requested_hundredths > principal and not (full_mixed or release_partial):
            raise ValidationError('百分位协商实退金额超过原本金')
    if not refund:
        try:
            verify_plan(order, plan, assignments)
        except SettlementError as exc:
            raise ValidationError('百分位原分账待核对') from exc
    fixed_deduction = convert_coin_units(legacy_deduction, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    vip_terms, vip_basis = (_vip_renewal_basis(order, plan, assignment, returned=to_reconcile,
                                            verified_before=proposal_at or timezone.now()) if vip else (None, None))
    discount_terms = None
    if discounted:
        if plan.payment.created_at > order.in_service_at or (refund and plan.payment.created_at > refund.created_at):
            raise ValidationError('百分位优惠订单的原付款或开工时点待核对')
        try:
            discount_terms = verify_discount(order, plan, assignments, refund=refund,
                                             allow_nonprincipal_return=release_partial)
        except SettlementError as exc:
            raise ValidationError(str(exc)) from exc
    price_terms = discount_terms or vip_terms
    original_share_base = discount_terms['original_coin_hundredths'] if discount_terms else paid
    provider_amount = (price_terms['provider_coin_hundredths'] if price_terms
                       else compute_provider_income(paid, mode, rate, fixed_deduction))
    from .payment_policy import native_refund
    split = native_refund(order, plan, requested_hundredths, [assignment.provider_account_id])
    if split and principal != paid:
        raise ValidationError('混合来源须先核对赔偿和补资')
    liability = split['seats'][0]['provider_due'] if split else requested_hundredths
    retained = provider_amount - liability
    shortfall = discount_terms.get(SHORTFALL_KEY, 0) if discount_terms else 0
    if shortfall and not (full_mixed or release_partial
                          or selected and partial and retained == principal - requested_hundredths + shortfall):
        raise ValidationError('当前协商须按原本金退款，并沿用已签名的补资缺口')
    if partial and retained < 0 and not release_partial:
        raise ValidationError('当前百分位部分退款须由本人本单待结收益全额承担')
    share = plan.shares.filter(assignment=assignment).first()
    staff_basis = staff_agreement_basis(order, plan, assignment, share, principal, lock=lock) if staff_grab and share else None
    if staff_basis:
        shortfall = staff_basis['shortfall']
        original_allocations = order.service_funding_allocations.order_by('pk')
        if refund:
            original_allocations = original_allocations.filter(created_at__lte=refund.created_at)
        reserved = [[pk, amount] for pk, amount in original_allocations.values_list('pk', 'amount')]
        total_reserved = sum(amount for _, amount in reserved)
        if total_reserved > shortfall:
            raise ValidationError('客服抢单的原补资超出原缺口')
        if reserved:
            staff_basis['reserved'] = reserved
        required_after_refund = 0 if full_mixed else shortfall if not release_partial else max(retained, 0)
        if full_mixed or total_reserved > required_after_refund:
            staff_basis['release'] = True
    if (not share or plan.shares.count() != 1 or plan.coin_units_per_coin != COIN_HUNDREDTHS
            or plan.shop_income != principal + shortfall - provider_amount
            or (not verified_waiver_units and (plan.shop_transaction_id or plan.finalized_at))
            or plan.paid_amount != paid
            or (not verified_waiver_units and (share.posted_at or share.income_transaction_id))
            or share.settlement_base != original_share_base
            or share.commission_type != mode or share.commission_fixed != fixed_deduction
            or share.commission_rate != rate or share.provider_income != provider_amount
            or (share.provider_id, share.provider_account_id, share.provider_business_cycle) != (
                assignment.provider_id, assignment.provider_account_id, assignment.provider_business_cycle)
            or (order.provider_id, order.provider_account_id) != (share.provider_id, share.provider_account_id)):
        raise ValidationError('百分位协商原分账待核对')
    payment = plan.payment
    if fixed:
        from .fixed_wallet_commission import verify_rule
        try:
            verify_rule(order, assignment, share, payment)
        except SettlementError as exc:
            raise ValidationError('百分位协商的原固定抽成凭证待核对') from exc
    if (payment.wallet.coin_units_per_coin != COIN_HUNDREDTHS
            or payment.wallet.user_id != order.customer_id or payment.amount != -paid
            or order.transactions.filter(tx_type=Transaction.TxType.PAY).exclude(pk=payment.pk).exists()
            or order.transactions.filter(tx_type__in=('INCOME', 'SHOP_INCOME', 'GIFT'), status='SUCCESS')
                .exclude(pk__in=settlement_transactions).exists()):
        raise ValidationError('百分位协商付款或原本金流水待核对')
    result = {'coin_units_per_coin': COIN_HUNDREDTHS, 'plan_id': plan.pk, 'share_id': share.pk,
            'scope': share.provider_account_id, 'payment_id': payment.pk, 'wallet_id': payment.wallet_id,
            'started_at': order.in_service_at.isoformat()}
    if vip_basis:
        result['vip_renewal'] = vip_basis
    if staff_basis:
        result['staff_grab'] = staff_basis
    if discount_terms:
        result['ordinary_discount'] = {'version': 1, 'discount_signature': plan.discount_terms['signature'],
            'paid_at': payment.created_at.isoformat(), 'customer_business_cycle': order.business_cycle,
            'provider_business_cycle': share.provider_business_cycle}
        if shortfall:
            result['ordinary_discount'][SHORTFALL_KEY] = shortfall
    if fixed or selected:
        if not order.business_cycle:
            raise ValidationError('原付款缺少老板业务周期')
        cycles = {'customer_business_cycle': order.business_cycle, 'provider_business_cycle': assignment.provider_business_cycle}
        if fixed:
            result['fixed_commission'] = {'deduction': fixed_deduction, 'rule': share.fixed_rule, **cycles}
    if selected:
        result['selected_principal'] = {'version': 1, **cycles}
        if principal < paid:
            version = 4 if release_partial else 3 if full_mixed else 2
            result['selected_principal'].update(version=version, principal_hundredths=principal,
                gift_hundredths=sum(row.amount for row in sources if row.kind == 'GIFT'),
                compensation_hundredths=sum(row.amount for row in sources if row.kind == 'COMPENSATION'))
        result['sources'] = fingerprint_rows(sources)
    else:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        sources = verified_sources(order, snapshot, lock=lock)
        if snapshot.coin_units_per_coin != COIN_HUNDREDTHS or not sources or any(source.kind != 'PREPAID' for source in sources):
            raise ValidationError('百分位协商付款或原本金流水待核对')
        for source in sources:
            expected = min(source.amount, to_reconcile)
            if source.refunded_amount != expected:
                raise ValidationError('百分位协商的原本金返还顺序或金额待核对')
            to_reconcile -= expected
        if to_reconcile:
            raise ValidationError('百分位协商的原本金返还金额待核对')
        result['snapshot_id'] = snapshot.pk
        result['sources'] = [[source.pk, source.allocation_id, source.allocation.lot_id, source.amount] for source in sources]
    if split:
        result['refund_split'] = split
    if partial:
        result['partial_refund'] = {'commission_rate': rate, 'provider_income': provider_amount,
            'shop_income': max(-retained, 0) if release_partial else plan.shop_income,
            'retained_income': max(retained, 0), 'refund_hundredths': requested_hundredths}
        if release_partial:
            result['partial_refund']['required_after_refund'] = max(retained, 0)
    elif rate or fixed or selected or discounted:
        result['commissioned_full_refund'] = {'commission_rate': rate, 'provider_income': provider_amount,
            'shop_income': requested_hundredths - provider_amount if full_mixed else plan.shop_income}
    if split:
        terms = exact_terms(result)
        if terms is None:
            raise ValidationError('原分账缺少精确退款依据')
        terms['shop_income'] = split['shop_remaining']
    return result


def preview(order, scope, amount, *, lock):
    if not 0 < amount <= order.amount or amount % LEGACY_COIN_UNITS:
        raise ValidationError('百分位协商退款须为不超过原实付的整数店币')
    basis = basis_for(order, lock=lock, refund_amount=amount, scope=scope)
    from .precise_team_negotiation import covers_both_seats
    if covers_both_seats(basis):
        team = basis['team']
        return {'refund_units': amount, 'rounding_to_store_units': team['rounding_to_store_units'],
                'precise_basis': basis, 'provider_terms': team['provider_terms']}
    if scope != [basis['scope']]:
        raise ValidationError('受影响的陪玩与原分账不一致')
    term_units = terms_unit(basis)
    exact = exact_terms(basis)
    burden = convert_coin_units(amount, LEGACY_COIN_UNITS, term_units)
    if basis.get('refund_split'):
        burden = basis['refund_split']['seats'][0]['provider_due']
    original_income = exact['provider_income'] if exact else amount
    return {'refund_units': amount, 'rounding_to_store_units': 0, 'precise_basis': basis,
            'provider_terms': [{'account_id': scope[0], 'retained_units': max(original_income - burden, 0),
                                'additional_units': max(burden - original_income, 0),
                                'original_income_units': original_income, 'burden_units': burden}]}


def verify_precise_refund_report(order, assignment, report, clock):
    from club_accounts.models import LegacyAccountMap
    from .service_settlement import _verify_legacy_report_review
    if (not report or report.order_id != order.pk
            or (report.provider_id, report.provider_account_id) != (assignment.provider_id, assignment.provider_account_id)
            or (report.amount, report.payout_amount, report.commission_rate)
                != (assignment.settlement_base, assignment.provider_income, assignment.commission_rate)
            or not report.auditor_id or not report.auditor_account_id
            or not LegacyAccountMap.objects.filter(
                legacy_user_id=report.auditor_id, account_id=report.auditor_account_id).exists()):
        raise SettlementError('百分位协商的报单或审核归属待核对')
    _verify_legacy_report_review(order, report, clock)


def _exact_credit(tx, order, kind, amount, earliest):
    return bool(tx and tx.order_id == order.pk and tx.tx_type == kind and tx.status == Transaction.Status.SUCCESS
                and tx.coin_units_per_coin == COIN_HUNDREDTHS and tx.amount == amount
                and tx.balance_after == tx.balance_before + tx.amount and tx.created_at >= earliest
                and not tx.reversal_of_id and not tx.reversals.exists())


def _verify_full_wallet(execution, share, recovery, evidence, *, verify_deficit_set=True):
    from wallet.models import Wallet

    if not isinstance(evidence, dict) or type(evidence.get('wallet_id')) is not int:
        raise ValidationError('优惠订单全退缺少原可用钱包凭证')
    wallet = Wallet.objects.filter(pk=evidence['wallet_id']).first()
    before, debit = evidence.get('available_before'), share.wallet_transaction
    if (not wallet or (wallet.account_id, wallet.user_id, wallet.coin_units_per_coin) != (
            share.account_id, share.assignment.provider_id, COIN_HUNDREDTHS)
            or type(before) is not int or before < 0
            or evidence != {**full_wallet_evidence(wallet, share.assignment, execution.created_at),
                            'available_before': before}
            or share.wallet_deduction != min(before, recovery)
            or share.deposit_deduction != recovery - share.wallet_deduction
            or debit and (debit.wallet_id != wallet.pk or debit.balance_before != before
                          or debit.balance_after != before - share.wallet_deduction)
            or verify_deficit_set and set(execution.refund.deposit_deficits.values_list('pk', flat=True))
                != ({share.deposit_deficit_id} if share.deposit_deduction else set())):
        raise ValidationError('优惠订单全退的可用余额或押金承担待核对')


def verify_refund(execution, *, lock_sources=True, verify_staff_funding=True, team_period_end=None):
    proposal, refund, tx = execution.proposal, execution.refund, execution.customer_transaction
    order = refund.order
    from .precise_discount_funding import SHORTFALL_KEY, REFUND_FUNDING_KEY, prelock_receipts, recorded, verify_refund_funding
    from .precise_team_negotiation import BOTH_SEATS_REFUND_VERSION, covers_both_seats, staff_team_basis, verify_team_funding_posted
    from .precise_team_recovery import WALLET_EVIDENCE, verify_recovery
    exact = exact_terms(proposal.precise_basis)
    team = proposal.precise_basis.get('team') if isinstance(proposal.precise_basis, dict) else None
    link = None
    if team:
        from .precise_team_negotiation import linked_rounds, verified_posted_ids, verify_linked_money
        link = linked_rounds(execution)
    if recorded(order) or (proposal.precise_basis or {}).get('staff_grab'):
        if recorded(order) and not lock_sources and not (is_mixed_full_refund(proposal.precise_basis)
                                     or releases_funding_after_partial_refund(proposal.precise_basis)):
            raise ValidationError('含补资的原退款须单独核对')
        if lock_sources:
            from .financial_lock import lock_existing_order_money
            from .models import Order

            order = Order.objects.select_for_update().get(pk=order.pk)
            lock_existing_order_money()
            prelock_receipts(order)
            refund.order = order
    settlement_transactions = ()
    if exact and not covers_both_seats(proposal.precise_basis):
        shares = list(execution.shares.select_related(
            'wallet_transaction', 'assignment', 'settled_report', 'income_transaction__wallet')[:2])
        if len(shares) != 1:
            raise ValidationError('陪玩百分位退款承担记录待核对')
        share = shares[0]
        settlement_transactions = tuple(pk for pk in (execution.shop_transaction_id, share.income_transaction_id) if pk)
    mixed_waivers = None
    later_movements = set()
    if exact and not team and order.required_provider_count == 1 and order.funding_terms is None:
        from .main_order_waiver import has_partial_waivers, verify_partial_waivers

        if has_partial_waivers(order):
            mixed_waivers = verify_partial_waivers(order, checking_execution=execution.pk)
            later_movements = mixed_waivers.transaction_ids - {mixed_waivers.payment.pk, tx.pk}
            if order.settled_at and order.payment_status == order.PaymentStatus.PARTIALLY_REFUNDED:
                from django.core.exceptions import ObjectDoesNotExist, MultipleObjectsReturned
                from .precise_settlement import verify_plan

                try:
                    plan = OrderPreciseSettlement.objects.get(order=order, payment=mixed_waivers.payment)
                    shares = verify_plan(order, plan, list(order.providers.all()), _checked_mixed_waiver=mixed_waivers)
                except (SettlementError, ObjectDoesNotExist, MultipleObjectsReturned, ValueError) as exc:
                    raise ValidationError('续免后原单实际收益待核对') from exc
                # verify_plan checks all posted income and the matching deposit
                # journal against the original provider, cycle and store clock.
                share_income = next(iter(shares.values())).income_transaction_id
                verified_deposits = order.transactions.filter(
                    tx_type__in=(Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME),
                    status=Transaction.Status.SUCCESS,
                ).values_list('pk', flat=True)
                settlement_transactions = tuple(pk for pk in (plan.shop_transaction_id, share_income) if pk)
                settlement_transactions += tuple(verified_deposits)
            from .negotiation_termination import verify_termination_evidence

            verify_termination_evidence(execution)
    episode = None
    if link and execution.pk == link.execution_id:
        from copy import copy
        episode = copy(proposal.case)
        episode.created_at, episode.client_request_id = proposal.case_opened_at, proposal.case_request_id
    basis = basis_for(order, lock=lock_sources, refund=refund,
                      settlement_transactions=(*settlement_transactions, *later_movements),
                      proposal_at=proposal.created_at, scope=proposal.affected_accounts,
                      previous=link.previous if link and execution.pk == link.execution_id else None,
                      returned_total=link.prior_refund_units + link.execution.refund.amount if link else None,
                      team_case=episode, verified_waiver_units=(
                          mixed_waivers.refunded - tx.amount if mixed_waivers else 0))
    paid = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    fixed = bool(basis.get('fixed_commission'))
    selected = basis.get('selected_principal')
    vip = basis.get('vip_renewal')
    discount = basis.get('ordinary_discount')
    effects = refund.benefit_effects
    if (basis != proposal.precise_basis or not isinstance(effects, dict)
            or (effects.get(BOTH_SEATS_REFUND_VERSION) != 1 if covers_both_seats(basis) else BOTH_SEATS_REFUND_VERSION in effects)
            or (effects.get(FIXED_REFUND_VERSION) != 1 if fixed else FIXED_REFUND_VERSION in effects)
            or (effects.get(SELECTED_PRINCIPAL_REFUND_VERSION) != selected['version'] if selected
                else SELECTED_PRINCIPAL_REFUND_VERSION in effects)
            or (effects.get(VIP_RENEWAL_REFUND_VERSION) != vip['version'] if vip else VIP_RENEWAL_REFUND_VERSION in effects)
            or (effects.get(ORDINARY_DISCOUNT_REFUND_VERSION) != discount['version'] if discount
                else ORDINARY_DISCOUNT_REFUND_VERSION in effects)):
        raise ValidationError('百分位协商原确认凭证待核对')
    if WALLET_EVIDENCE in effects and not staff_team_basis(basis):
        raise ValidationError('原退款存在未核对的双陪承担凭证')
    if link:
        cumulative = link.prior_refund_units + link.execution.refund.amount
        expected = order.PaymentStatus.REFUNDED if cumulative == order.amount else order.PaymentStatus.PARTIALLY_REFUNDED
        if (order.payment_status != expected or not order.refunded_at
                or CASH_DEPOSIT_RECOVERY_VERSION in effects and not staff_team_basis(basis)
                or any(key in effects for key in (REFUND_FUNDING_KEY,
                                                   VIP_RENEWAL_FULL_WALLET_EVIDENCE, ORDINARY_DISCOUNT_FULL_WALLET_EVIDENCE,
                                                   STAFF_GRAB_FULL_WALLET_EVIDENCE))):
            raise ValidationError('双陪第二次退款的资金状态待核对')
        verify_linked_money(order, link)
        verify_team_funding_posted(order, link.execution)
        return tx
    if covers_both_seats(basis):
        from .precise_team_negotiation import verify_both_seats_money
        if (CASH_DEPOSIT_RECOVERY_VERSION in effects and not staff_team_basis(basis)
                or any(key in effects for key in (REFUND_FUNDING_KEY, VIP_RENEWAL_FULL_WALLET_EVIDENCE,
                                                  ORDINARY_DISCOUNT_FULL_WALLET_EVIDENCE, STAFF_GRAB_FULL_WALLET_EVIDENCE))):
            raise ValidationError('双陪同单退款的资金范围待核对')
        verify_both_seats_money(order, execution, basis)
        verify_team_funding_posted(order, execution)
        return tx
    affected_later = final_later = False
    if team:
        if team_period_end is not None and 'retained_addon' in team:
            from .precise_team_retained_addon import payouts_after_cutoff

            affected_later, final_later = payouts_after_cutoff(order, execution, share, team_period_end)
        settlement_transactions += tuple(verified_posted_ids(
            order, execution, (share,), later_assignment_id=share.assignment_id if affected_later else None))
        if 'retained_addon' in team:
            from .precise_team_retained_addon import verified_credit_ids

            settlement_transactions += tuple(verified_credit_ids(order, execution, team['retained_addon']))
        verify_team_funding_posted(order, execution)
        if staff_team_basis(basis):
            verify_recovery(execution, shares)
    due = basis['refund_split']['seats'][0]['provider_due'] if basis.get('refund_split') else paid
    recovery = max(0, due - exact['provider_income']) if exact else 0
    wallet_key = full_refund_wallet_key(basis)
    wallet_keys = {VIP_RENEWAL_FULL_WALLET_EVIDENCE, ORDINARY_DISCOUNT_FULL_WALLET_EVIDENCE,
                   STAFF_GRAB_FULL_WALLET_EVIDENCE} & effects.keys()
    if wallet_keys != ({wallet_key} if wallet_key else set()):
        raise ValidationError('优惠订单全退的可用钱包凭证范围不符')
    if wallet_key:
        _verify_full_wallet(execution, share, recovery, effects[wallet_key])
    expected_refund_ids = {tx.pk}
    deposit_ids = set()
    if exact:
        from django.conf import settings
        debit = share.wallet_transaction
        deficit = share.deposit_deficit
        deposit = deficit.source_store_transaction if deficit else None
        mixed_full = is_mixed_full_refund(basis)
        if not execution.accepted_at <= refund.created_at <= tx.created_at <= execution.created_at:
            raise ValidationError('百分位本单退款时间待核对')
        if (mixed_full or releases_funding_after_partial_refund(basis) or basis.get('refund_split')) and (
                share.assignment.order_id != order.pk
                or share.account_id != basis['scope'] or share.assignment.provider_account_id != share.account_id
                or share.coin_units_per_coin != COIN_HUNDREDTHS or share.burden != due
                or share.original_income != exact['provider_income']
                or share.pending_deduction != min(share.original_income, due)
                or share.retained_income != max(share.original_income - due, 0)
                or debit and (not _exact_credit(debit, order, Transaction.TxType.REFUND, -share.wallet_deduction,
                                                execution.created_at)
                    or (debit.operator_id, debit.operator_account_id) != (refund.operator_id, execution.operator_id))):
            raise ValidationError('混合退款的原陪玩承担及钱包扣款待核对')
        if (share.wallet_deduction + share.deposit_deduction != recovery
                or bool(debit) != bool(share.wallet_deduction) or bool(deposit) != bool(share.deposit_deduction)
                or debit and (tx.pk >= debit.pk or execution.created_at > debit.created_at)
                or (effects.get(CASH_DEPOSIT_RECOVERY_VERSION) != 1 if deposit else CASH_DEPOSIT_RECOVERY_VERSION in effects)):
            raise ValidationError('陪玩百分位退款承担流水时间待核对')
        if debit:
            expected_refund_ids.add(debit.pk)
        last_money = debit or tx
        if deposit:
            from wallet.refund_deposit import direct_deficit_debit
            if (not cash_deposit_recovery_allowed(order, basis) or deficit.refund_id != refund.pk
                    or (deficit.account_id, deficit.account_business_cycle) != (
                        share.account_id, share.assignment.provider_business_cycle)
                    or deficit.amount != share.deposit_deduction or deficit.coin_units_per_coin != COIN_HUNDREDTHS
                    or deposit.pk <= last_money.pk or deposit.created_at < max(execution.created_at, last_money.created_at)
                    or (wallet_key and (deposit.balance_after < 0 or deposit.created_at > deficit.created_at
                                 or share.settled_at and deficit.created_at > share.settled_at))
                    or (mixed_full and execution.termination_processed_at and deficit.created_at > execution.termination_processed_at)
                    or deposit.wallet.account_id or not deposit.wallet.user
                    or deposit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME):
                raise ValidationError('百分位现金押金的原协商扣款待核对')
            try:
                direct_deficit_debit(deficit, deposit.wallet)
            except ValueError as exc:
                raise ValidationError(str(exc)) from exc
            deposit_ids.add(deposit.pk)
            last_money = deposit
        shop = execution.shop_transaction
        from wallet.settlement_clocks import receipt, require_clock, verify
        if execution.finalized_at and not final_later:
            retained = exact.get('retained_income', 0)
            income = share.income_transaction
            report = share.settled_report
            if (not share.settled_at or share.assignment.settled_at != share.settled_at
                    or not last_money.created_at <= share.settled_at <= execution.finalized_at
                    or not report or not report.audited_at or not report.submitted_at
                    or not report.submitted_at <= report.audited_at <= share.settled_at
                    or share.report_submitted_at != report.submitted_at
                    or order.service_aftersale_hours is None or order.service_freeze_hours is None):
                raise ValidationError('百分位协商逐席成熟时间待核对')
            from .negotiation_settlement import negotiated_aftersale_start
            due = negotiated_aftersale_start(order, execution, share.assignment, share)
            if (not due or share.settled_at < due + timedelta(hours=order.service_aftersale_hours)
                    or share.settled_at < report.submitted_at + timedelta(hours=order.service_freeze_hours)):
                raise ValidationError('百分位协商的售后和报单冻结期限待核对')
            if (bool(income) != bool(retained) or income and (not _exact_credit(
                    income, order, Transaction.TxType.INCOME, retained, share.settled_at)
                    or income.pk <= last_money.pk
                    or (income.wallet.account_id, income.wallet.user_id) != (share.account_id, share.assignment.provider_id))):
                raise ValidationError('百分位协商保留收益流水待核对')
            if income:
                from wallet.models import RefundDepositIncomeApplication
                if RefundDepositIncomeApplication.objects.filter(source_transaction=income).exists():
                    raise ValidationError('百分位协商保留收益的扣押金凭证待核对')
            shop_amount = exact['shop_income']
            if (bool(shop) != bool(shop_amount) or shop and (not _exact_credit(
                    shop, order, Transaction.TxType.SHOP_INCOME, shop_amount, execution.finalized_at)
                    or (income or last_money).pk >= shop.pk or shop.wallet.account_id or not shop.wallet.user_id
                    or shop.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME)):
                raise ValidationError('百分位协商门店收入待核对')
            try:
                clock = require_clock()
                verify_precise_refund_report(order, share.assignment, report, clock)
                verify(order, 'PRECISE_REFUND', execution.pk, 'FINALIZE', execution.finalized_at, clock)
            except SettlementError as exc:
                raise ValidationError('百分位协商门店结算时钟待核对') from exc
        elif not final_later and (shop or (not team and share.income_transaction_id)
                                  or receipt(order, 'PRECISE_REFUND', execution.pk, 'FINALIZE')):
            raise ValidationError('百分位协商未成熟时出现门店流水')
        if (basis.get('partial_refund') or fixed or selected or deposit or vip or discount) and order.transactions.exclude(
                pk__in={basis['payment_id'], *expected_refund_ids, *deposit_ids,
                        *settlement_transactions, *later_movements}).exists():
            raise ValidationError('百分位协商退款存在未核对的资金流水')
    total = mixed_waivers.refunded if mixed_waivers else paid
    expected_status = (order.PaymentStatus.REFUNDED if total == convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) else
                       order.PaymentStatus.PARTIALLY_REFUNDED)
    expected_records = [row.pk for row in mixed_waivers.refunds] if mixed_waivers else [refund.pk]
    if mixed_waivers:
        expected_refund_ids.update(order.transactions.filter(pk__in=later_movements, tx_type='REFUND')
                                   .values_list('pk', flat=True))
    if (not 0 < refund.amount <= order.amount or refund.customer_transaction_id != tx.pk
            or order.payment_status != expected_status or refund.recovered_amount != recovery
            or refund.recovered_coin_units_per_coin != terms_unit(basis)
            or execution.rounding_to_store_units or execution.rounding_transaction_id or execution.inviter_transaction_id
            or not exact and execution.shop_transaction_id
            or (not final_later and not mixed_waivers and (execution.finalized_at != order.settled_at
                                     or order.consumption_confirmed_at and not execution.finalized_at))
            or tx.coin_units_per_coin != COIN_HUNDREDTHS or tx.amount != paid
            or tx.wallet_id != basis['wallet_id'] or tx.created_at < execution.accepted_at
            or list(order.refund_records.order_by('pk').values_list('pk', flat=True)) != expected_records
            or set(order.transactions.filter(tx_type='REFUND', status='SUCCESS').values_list('pk', flat=True))
                != expected_refund_ids):
        raise ValidationError('百分位协商退款凭证待核对')
    if discount and SHORTFALL_KEY in discount:
        verify_refund_funding(execution, cutoff=share.settled_at if execution.finalized_at else None,
                              verify_allocations=lock_sources)
    elif REFUND_FUNDING_KEY in effects:
        raise ValidationError('协商退款存在未核对的补资凭证')
    staff_basis = basis.get('staff_grab')
    if staff_basis and verify_staff_funding:
        from .precise_discount_funding import verified_capacity_locked, verify_refund_source_allocations
        from .precise_discount_funding_release import (
            verify_complete_release, verify_complete_release_for_read, verify_staff_retained_for_read,
        )
        from .points_funding_plan import PointsFundingPlanError

        try:
            if staff_basis.get('release'):
                if not execution.termination_processed_at:
                    if not lock_sources or execution.finalized_at:
                        raise ValidationError('客服抢单的已退补资缺少原结案凭证')
                elif lock_sources:
                    verify_complete_release(order, refund)
                else:
                    verify_complete_release_for_read(order, refund, tx)
            elif not lock_sources:
                if not execution.finalized_at:
                    raise ValidationError('客服抢单补资须在原订单资金锁内核对')
                verify_staff_retained_for_read(order, execution, cutoff=share.settled_at)
            elif staff_basis.get('reserved') and execution.termination_processed_at and not execution.finalized_at:
                verify_refund_source_allocations(order, require_confirmed=True,
                    allocation_ids=[pk for pk, _ in staff_basis['reserved']])
            elif execution.finalized_at and not verified_capacity_locked(
                    order, cutoff=share.settled_at, staff_agreement=execution).fully_funded:
                raise ValidationError('已结算的客服抢单缺少足额补资')
        except (PointsFundingPlanError, SettlementError) as exc:
            raise ValidationError('客服抢单的原补资或释放待核对') from exc
    return tx


def verify_mixed_full_deposit_origin(deficit):
    from .models import NegotiationExecution
    from .precise_discount_funding import recorded
    from .staff_grab_funding import marked as paid_by_staff

    refund = deficit.refund
    execution = NegotiationExecution.objects.filter(refund=refund).select_related(
        'proposal__case', 'customer_transaction__wallet').first()
    from .precise_team_recovery import WALLET_EVIDENCE, needs_team_recovery, verify_deposit_origin
    if ((refund.order.required_provider_count == 2 and paid_by_staff(refund.order))
            or (isinstance(refund.benefit_effects, dict) and WALLET_EVIDENCE in refund.benefit_effects)
            or (execution and needs_team_recovery(execution.proposal.precise_basis))):
        if not execution or not needs_team_recovery(execution.proposal.precise_basis):
            raise ValidationError('双陪原押金承担缺少执行记录')
        verify_deposit_origin(execution, deficit)
        return
    marked = (isinstance(refund.benefit_effects, dict)
              and refund.benefit_effects.get(SELECTED_PRINCIPAL_REFUND_VERSION) == 3)
    signed = execution and is_mixed_full_refund(execution.proposal.precise_basis)
    funded = recorded(refund.order) or (execution and (execution.proposal.precise_basis or {}).get('staff_grab', {}).get('release'))
    if not marked and not signed and not funded:
        return
    if (not marked or not signed or not execution.customer_transaction_id
            or not execution.shares.filter(deposit_deficit=deficit, account_id=deficit.account_id,
                                           deposit_deduction=deficit.amount).exists()):
        raise ValidationError('混合退款的原押金承担待核对')
    credit = verify_mixed_negotiation_origin(execution)
    if funded:
        from .precise_discount_funding_release import verify_complete_release_for_read

        verify_complete_release_for_read(refund.order, refund, credit)


def verify_mixed_negotiation_origin(execution):
    """Verify a mixed refund without taking new order or funding locks."""
    from copy import copy
    from .negotiation_execution import verify_execution_request
    from .negotiation_proposals import _decisions, _verified
    from .negotiation_termination import verify_termination_evidence

    proposal = execution.proposal
    refund, tx = execution.refund, execution.customer_transaction
    verify_execution_request(execution)
    paid_back = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    if (not (is_mixed_full_refund(proposal.precise_basis) or releases_funding_after_partial_refund(proposal.precise_basis))
            or not _exact_credit(tx, refund.order, Transaction.TxType.REFUND, paid_back, execution.accepted_at)
            or (tx.operator_id, tx.operator_account_id) != (refund.operator_id, refund.operator_account_id)):
        raise ValidationError('混合退款的原执行及老板返款待核对')
    episode = copy(proposal.case)
    episode.created_at, episode.client_request_id = proposal.case_opened_at, proposal.case_request_id
    _verified(episode, proposal)
    _decisions(episode, proposal)
    # Receipt reconstruction already verifies the allocated and released amounts.
    verify_refund(execution, lock_sources=False, verify_staff_funding=False)
    verify_termination_evidence(execution)
    return tx


def settled_refund_evidence(order, *, team_period_end=None):
    """Verify refund evidence, with a cutoff only for the retained add-on fee report."""
    if order.payment_status not in (order.PaymentStatus.REFUNDED, order.PaymentStatus.PARTIALLY_REFUNDED):
        return None
    from stores.db import transaction
    from .financial_lock import lock_existing_order_money
    from .models import NegotiationExecution, Order

    if not NegotiationExecution.objects.filter(refund__order=order, proposal__precise_basis__isnull=False).exists():
        return None
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        try:
            lock_existing_order_money()
            return _verified_share_under_money_lock(order, team_period_end=team_period_end)
        except (ValidationError, SettlementError, ValueError):
            return None


def _verified_share_under_money_lock(order, *, team_period_end=None):
    """Replay the receipt without acquiring another order lock."""
    from .models import NegotiationExecution
    from .negotiation_execution import verify_execution
    from .negotiation_termination import verify_termination_evidence
    from .negotiation_settlement import _verify_settled_assignment
    receipts = list(NegotiationExecution.objects.select_for_update().filter(
        refund__order=order, proposal__precise_basis__isnull=False)[:3])
    if len(receipts) == 2:
        from .negotiation_followup_accounting import verify_followup_accounting, verify_followup_termination
        from .precise_team_negotiation import linked_rounds

        if all(isinstance(row.proposal.precise_basis, dict) and row.proposal.precise_basis.get('team') for row in receipts):
            link = linked_rounds(receipts[0])
            if link:
                first, current = verify_followup_accounting(link)
                verify_followup_termination(link)
                current._verified_previous_share = first
                return current
    if len(receipts) != 1:
        raise ValidationError('百分位协商退款缺少唯一执行凭证')
    receipt = receipts[0]
    if team_period_end is not None:
        basis = receipt.proposal.precise_basis
        team = basis.get('team') if isinstance(basis, dict) else None
        if not isinstance(team, dict) or 'retained_addon' not in team:
            team_period_end = None
    shares = verify_execution(receipt, team_period_end=team_period_end)
    verify_termination_evidence(receipt)
    from .precise_team_negotiation import covers_both_seats
    if covers_both_seats(receipt.proposal.precise_basis):
        share = shares[0]
        share._verified_team_shares = shares
        return share
    if len(shares) != 1:
        raise ValidationError('退款缺少唯一陪玩承担凭证')
    share = shares[0]
    if receipt.finalized_at and team_period_end is None:
        _verify_settled_assignment(order, receipt, share.assignment, share, share.settled_report)
    elif not receipt.proposal.precise_basis.get('team') and (share.settled_at or share.assignment.settled_at):
        raise ValidationError('陪玩和整单结算凭证待核对')
    return share


def requires_fixed_refund_proof(refund, *, funds=None):
    order = refund.order
    effects = refund.benefit_effects
    return (isinstance(effects, dict) and FIXED_REFUND_VERSION in effects
            or order.in_service_at and order.commission_type == 'FIXED' and has_precise_payment(order, funds))


def requires_selected_principal_refund_proof(refund, order=None, *, funds=None):
    order = order or refund.order
    effects = refund.benefit_effects
    return (isinstance(effects, dict) and SELECTED_PRINCIPAL_REFUND_VERSION in effects
            or order.funding_terms is not None and order.in_service_at and bool(refund.negotiated_allocation)
            and has_precise_payment(order, funds))


def requires_vip_renewal_refund_proof(refund, *, funds=None):
    effects = refund.benefit_effects
    return (isinstance(effects, dict) and VIP_RENEWAL_REFUND_VERSION in effects
            or refund.order.in_service_at and uses_precise_vip_payment(refund.order, funds=funds))


def requires_discount_refund_proof(refund, *, funds=None):
    from .precise_discount import requires_proof

    effects = refund.benefit_effects
    return bool((isinstance(effects, dict) and ORDINARY_DISCOUNT_REFUND_VERSION in effects)
                or refund.order.in_service_at and requires_proof(
                    refund.order, getattr(refund.order, 'precise_settlement', None), funds=funds))


def uses_precise_vip_payment(order, *, funds=None):
    if funds is not None:
        plan = getattr(order, 'precise_settlement', None)
        return bool((plan and plan.vip_discount_terms is not None) or order.boss_discount and has_precise_payment(order, funds))
    return (OrderPreciseSettlement.objects.filter(order=order, vip_discount_terms__isnull=False).exists()
            or order.boss_discount and has_precise_payment(order, funds))


def verified_precise_refund_credit(refund, *, basis_key, money_locked=False):
    if money_locked:
        try:
            share = _verified_share_under_money_lock(refund.order)
        except (SettlementError, ValueError) as exc:
            raise ValidationError('原百分位退款凭证待核对') from exc
    else:
        share = settled_refund_evidence(refund.order)
    if share and share.execution.refund_id != refund.pk:
        share = getattr(share, '_verified_previous_share', None)
    if (not share or share.execution.refund_id != refund.pk
            or not share.execution.proposal.precise_basis.get(basis_key)):
        raise ValidationError('原百分位协议、实退和承担流水待核对')
    return share.execution.customer_transaction


def verify_selected_refunds_locked(order, refunds):
    from .precise_team_negotiation import is_followup_order
    from .staff_grab_funding import marked

    if len(refunds) != 1 and not (len(refunds) == 2 and marked(order) and is_followup_order(order)):
        raise ValidationError('选择式本金原退款凭证待核对')
    for refund in refunds:
        verified_precise_refund_credit(refund, basis_key='selected_principal', money_locked=True)
