"""SA07 approval and posting for a completed, directly assigned main order."""
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import MultipleObjectsReturned, ObjectDoesNotExist
from django.db.models import Exists, F, OuterRef, Q
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from club_accounts.models import ClubAccount, LegacyAccountMap
from console.models import AdminAuditLog
from console.permissions import get_account_permissions, is_console_account
from engagement.confirmation import aftersale_deadline
from engagement.default_funding_refunds import refund_default_sources, verified_sources, verify_default_principal_posting
from stores.context import current_store
from stores.db import transaction
from users.models import EscortProfile
from wallet.models import IdempotencyKey, Transaction, get_platform_wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.receipts import fingerprint_for
from wallet.services import claim_idempotency_key, get_wallet
from wallet.settlement_clocks import require_clock

from .financial_lock import lock_order_money
from .models import AfterSale, Order, OrderRefund, PlatformServiceFeeAccrual
from .points_main_order_waiver import FULL_EQUIVALENT, PARTIAL_EQUIVALENT, POINTS_BASIS, POINTS_PROOF
from .refund_math import paid_coin_refund_burden
from .refunds import posted_settlement
from .settlement import compute_provider_income


PERMISSION = 'aftersale:waive_order'
SCOPE = 'order.main_waiver'
SOURCE = 'FREE_ORDER'
PROOF = 'main_order_waiver_v1'
PARTIAL_PROOF = 'main_order_partial_waiver_v1'
DUAL_PROOF = 'main_order_dual_waiver_v1'
WAIVER_PROOFS = (PROOF, PARTIAL_PROOF, DUAL_PROOF, POINTS_PROOF)
AUDIT_RESOURCE = 'main-order-waiver-approval'
WAIVER_REFUND_QUERY = (Q(benefit_effects__source=SOURCE) | Q(benefit_effects__has_key=PROOF)
                      | Q(benefit_effects__has_key=PARTIAL_PROOF) | Q(benefit_effects__has_key=DUAL_PROOF)
                      | Q(benefit_effects__has_key=POINTS_PROOF))
PRIOR_NEGOTIATION = 'prior_negotiation_id'
PARTIAL_STEP = LEGACY_COIN_UNITS  # SA07 specifies 0.1 yuan, or one store coin.


@dataclass(frozen=True)
class PartialWaiverHistory:
    refunds: tuple[OrderRefund, ...]
    payment: Transaction
    refunded: int
    deducted_pending: int
    recovered: int
    transaction_ids: frozenset[int]
    deposit_debit_ids: frozenset[int]
    zero_income_refund: OrderRefund | None
    original_pending_income: int
    prior_execution_id: int | None = None

    @property
    def pending_income(self):
        return self.original_pending_income - self.deducted_pending


class WaiverConflict(APIException):
    status_code = 409
    default_code = 'MAIN_ORDER_WAIVER_CONFLICT'


def current_waiver_staff(actor, legacy_operator):
    store = current_store()
    if not store or not actor or actor._state.db != store.database_alias:
        raise PermissionDenied('无权审批本店免单')
    current = ClubAccount.objects.filter(
        pk=actor.pk, business_cycle=actor.business_cycle, account_type=ClubAccount.AccountType.STAFF,
        is_active=True, can_login=True, license_membership_active=True,
    ).first()
    if (not is_console_account(current) or PERMISSION not in get_account_permissions(current)
            or not legacy_operator or not LegacyAccountMap.objects.filter(
                account=current, legacy_user_id=legacy_operator.pk).exists()):
        raise PermissionDenied('当前账号无权审批本店免单')
    return current


def waiver_evidence(refund):
    terms = refund.benefit_effects
    if isinstance(terms, dict) and terms.get('source') == SOURCE:
        proofs = [terms[key] for key in WAIVER_PROOFS if key in terms]
        if len(proofs) == 1 and isinstance(proofs[0], dict):
            return proofs[0]
    return None


def is_waiver_refund(refund):
    terms = refund.benefit_effects
    return isinstance(terms, dict) and (terms.get('source') == SOURCE or any(key in terms for key in WAIVER_PROOFS))


def has_partial_waivers(order):
    return order.refund_records.filter(benefit_effects__has_key=PARTIAL_PROOF).exists()


def has_pending_waiver(order, *, posted_points_approval_id=None):
    if not order.completed_at or order.payment_status not in (
            Order.PaymentStatus.PAID, Order.PaymentStatus.PARTIALLY_REFUNDED):
        return False
    completed = set()
    if posted_points_approval_id is not None:
        completed.add(posted_points_approval_id)
    if order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED:
        for refund in order.refund_records.filter(benefit_effects__has_key=PARTIAL_PROOF):
            proof = waiver_evidence(refund)
            if proof and type(proof.get('approval_id')) is int:
                completed.add(proof['approval_id'])
    return AdminAuditLog.objects.filter(resource=AUDIT_RESOURCE, object_id=str(order.pk)).exclude(pk__in=completed).exists()


def posted_waivers():
    other_refunds = OrderRefund.objects.filter(order_id=OuterRef('order_id')).exclude(pk=OuterRef('pk'))
    return OrderRefund.objects.filter(
        Q(Q(benefit_effects__has_key=PROOF) | Q(benefit_effects__has_key=POINTS_PROOF), order__required_provider_count=1)
        | Q(benefit_effects__has_key=DUAL_PROOF, order__required_provider_count=2),
        benefit_effects__source=SOURCE,
        order__status=Order.Status.COMPLETED, order__payment_status=Order.PaymentStatus.REFUNDED,
        order__refunded_at=F('created_at'), amount=F('order__amount'),
        customer_transaction__status=Transaction.Status.SUCCESS, customer_transaction__tx_type=Transaction.TxType.REFUND,
        customer_transaction__order_id=F('order_id'),
        customer_transaction__wallet__account_id=F('order__customer_account_id'),
        customer_transaction__balance_after=F('customer_transaction__balance_before') + F('customer_transaction__amount'),
        customer_transaction__reversal_of__isnull=True, customer_transaction__reversals__isnull=True,
    ).filter(
        Q(customer_transaction__coin_units_per_coin=LEGACY_COIN_UNITS, customer_transaction__amount=F('amount'))
        | Q(customer_transaction__coin_units_per_coin=COIN_HUNDREDTHS,
            customer_transaction__amount=F('amount') * (COIN_HUNDREDTHS // LEGACY_COIN_UNITS)),
    ).filter(~Exists(other_refunds))


def _original_shares(order, history=None, *, dual=False, points=False):
    expected_status = Order.PaymentStatus.PARTIALLY_REFUNDED if history else Order.PaymentStatus.PAID
    expected_mode, count = (Order.EscortMode.DOUBLE, 2) if dual else (Order.EscortMode.SINGLE, 1)
    routes = (Order.DispatchRoute.PUBLIC, Order.DispatchRoute.STAFF) if dual else (Order.DispatchRoute.PUBLIC,)
    if (order.status != Order.Status.COMPLETED or order.payment_status != expected_status
            or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
            or not order.in_service_at or not order.completed_at or order.in_service_at > order.completed_at
            or order.escort_mode != expected_mode or order.required_provider_count != count
            or order.dispatch_route not in routes or (not dual and order.requires_boss_selection)
            or order.is_gift_snapshot or order.source_order_id or order.experience_kind
            or order.amount <= 0
            or (not points and (order.amount != order.original_amount or order.funding_terms is not None))
            or order.inviter_id or order.inviter_account_id or order.inviter_commission or order.promotion_id
            or order.boss_discount or order.promo_discount or order.coupon_discount or order.commission_allocation_pending
            or order.consumption_confirmed_at or posted_settlement(order)
            or (not history and (order.refunded_at or order.refund_records.exists()))
            or (not points and hasattr(order, 'points_redemption')) or hasattr(order, 'reservation')
            or hasattr(order, 'platform_subsidy') or hasattr(order, 'direct_payment') or order.used_coupons.exists()
            or order.addon_intents.filter(payment__isnull=False).exists()
            or order.status_logs.filter(action__in=(['GRAB'] if dual else ['GRAB', 'TRANSFER'])).exists()
            or not order.status_logs.filter(action='START', to_status=Order.Status.IN_SERVICE).exists()
            or not order.status_logs.filter(action='COMPLETE', to_status=Order.Status.COMPLETED).exists()):
        kind = '普通无转单双陪主单' if dual else '普通指定单陪主单'
        raise ValidationError(f'只可免除已完成、未结算和未退款的{kind}')
    rows = list(order.providers.select_for_update().order_by('provider_account_id')[:count + 1])
    if points:
        if dual or len(rows) != 1:
            raise ValidationError('积分主单首次免单仅支持原指定单陪')
    else:
        _verify_shares(order, rows, count)
    return rows


def _share_income(share, units=LEGACY_COIN_UNITS):
    base = convert_coin_units(share.settlement_base, LEGACY_COIN_UNITS, units)
    fixed = convert_coin_units(share.commission_fixed, LEGACY_COIN_UNITS, units)
    return compute_provider_income(base, share.commission_type, share.commission_rate, fixed)


def _verify_shares(order, shares, count):
    if (len(shares) != count or len({row.provider_account_id for row in shares}) != count
            or (order.provider_id, order.provider_account_id) not in {
                (row.provider_id, row.provider_account_id) for row in shares}
            or any(not row.provider_id or not row.provider_account_id or not row.provider_business_cycle
                   or row.released_at or row.settled_at or not row.settlement_base
                   or row.provider_income != _share_income(row) for row in shares)
            or sum(row.settlement_base for row in shares) != order.original_amount
            or sum(row.provider_income for row in shares) != order.provider_income
            or order.provider_income + order.shop_income != order.amount):
        raise ValueError('原单陪玩份额或抽成待核对')


def _funding(order, shares, history=None, *, points=False):
    cycles = {row.provider_account_id: row.provider_business_cycle for row in shares}
    owners = dict(ClubAccount.objects.filter(pk__in=[order.customer_account_id, *cycles],
        license_membership_active=True).values_list('pk', 'business_cycle'))
    if (not order.customer_account_id or order.customer_account_id in cycles
            or owners != {order.customer_account_id: order.business_cycle, **cycles}):
        raise ValidationError('原付款或陪玩账号周期待核对')
    buyer = get_wallet(account_id=order.customer_account_id, user_id=order.customer_id,
                       for_update=True, create=False, bind_missing=False)
    if not buyer or not buyer.is_active or (buyer.account_id, buyer.user_id) != (order.customer_account_id, order.customer_id):
        raise ValidationError('原付款或陪玩钱包归属待核对')
    recipients = []
    for share in shares:
        profile = EscortProfile.objects.select_for_update().filter(
            user_id=share.provider_id, account_id=share.provider_account_id).first()
        provider = get_wallet(account_id=share.provider_account_id, user_id=share.provider_id,
                              for_update=True, create=False, bind_missing=False)
        if (not provider or not provider.is_active or not profile
                or (provider.account_id, provider.user_id) != (share.provider_account_id, share.provider_id)):
            raise ValidationError('原付款或陪玩钱包归属待核对')
        recipients.append((provider, profile))
    if points:
        payment = order.points_redemption.payment
        if payment.wallet_id != buyer.pk or payment.coin_units_per_coin != buyer.coin_units_per_coin:
            raise ValidationError('积分免单须沿用原付款钱包及记账单位')
    else:
        snapshot = verify_default_principal_posting(order, buyer)
        sources = verified_sources(order, snapshot)
        if any(row.kind != 'PREPAID' or (not history and row.refunded_amount) for row in sources):
            raise ValidationError('只可免除原主单实扣的未退本金')
        payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
    original_ids = history.transaction_ids if history else {payment.pk}
    if (payment.created_at > order.in_service_at
            or order.platform_service_fees.exists()
            or order.transactions.filter(status=Transaction.Status.SUCCESS).exclude(pk__in=original_ids).exists()):
        raise ValidationError('原订单付款或资金变动待核对')
    return payment, buyer, recipients


def _partial_pending_at_payment(order, assignment, payment):
    units = payment.coin_units_per_coin
    if units == LEGACY_COIN_UNITS:
        return assignment.provider_income
    from .precise_settlement_models import OrderPreciseSettlementShare
    share = OrderPreciseSettlementShare.objects.filter(
        settlement__order=order, settlement__payment=payment, settlement__coin_units_per_coin=units,
        settlement__paid_amount=-payment.amount, assignment=assignment, version=0,
        handoff__isnull=True, transfer_event__isnull=True,
    ).select_related('settlement').first()
    base = convert_coin_units(assignment.settlement_base, LEGACY_COIN_UNITS, units)
    fixed = convert_coin_units(assignment.commission_fixed, LEGACY_COIN_UNITS, units)
    income = compute_provider_income(base, assignment.commission_type, assignment.commission_rate, fixed)
    if (not share or share.settlement.shares.count() != 1
            or (share.provider_id, share.provider_account_id, share.provider_business_cycle,
                share.settlement_base, share.commission_type, share.commission_rate, share.commission_fixed,
                share.provider_income, share.settlement.shop_income) != (
                assignment.provider_id, assignment.provider_account_id, assignment.provider_business_cycle,
                base, assignment.commission_type, assignment.commission_rate, fixed, income, base - income)):
        raise ValueError('原付款的百分位陪玩收益待核对')
    return income


def _dual_basis(order, shares, payment, units):
    """Resolve each original seat's price and entitlement from the paid order."""
    from .models import OrderOriginalShareTransfer
    from .original_share_rules import initial_shares
    from .precise_settlement_models import OrderPreciseSettlement
    from .settlement import split_settlement_bases

    if (order.prestart_handoffs.exists()
            or order.transfer_limit_seats.filter(Q(transfer_count__gt=0) | Q(events__isnull=False)
                                                 | ~Q(initial_account_id=F('current_account_id'))).exists()
            or order.status_logs.filter(action='TRANSFER').exists()
            or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()):
        raise ValueError('双陪主单有转单记录，须按原履约段核对')
    if (not order.in_service_at or not order.completed_at or payment.created_at > order.in_service_at
            or order.escort_mode != Order.EscortMode.DOUBLE or order.required_provider_count != 2
            or order.settlement_mode != Order.SettlementMode.REPORT_APPROVAL
            or not 0 < order.original_amount == order.amount or order.is_gift_snapshot
            or order.source_order_id or order.funding_terms is not None
            or order.addon_intents.filter(payment__isnull=False).exists() or hasattr(order, 'points_redemption')):
        raise ValueError('双陪主单的原付款或服务状态待核对')
    _verify_shares(order, shares, 2)
    if sorted(row.settlement_base for row in shares) != sorted(split_settlement_bases(order.amount, 2)):
        raise ValueError('双陪原结算基数待核对')
    accounts = {row.provider_account_id for row in shares}
    fact_rows = list(order.provider_completion_facts.all()[:3])
    stint_rows = list(order.work_stints.all()[:3])
    report_rows = list(order.provider_reports.all()[:3])
    facts = {row.provider_account_id: row for row in fact_rows}
    stints = {row.account_id: row for row in stint_rows}
    reports = {row.provider_account_id: row for row in report_rows}
    if (len(fact_rows) != 2 or len(stint_rows) != 2 or len(report_rows) != 2
            or set(facts) != accounts or set(stints) != accounts or set(reports) != accounts):
        raise ValueError('双陪两席的原履约和结单凭证待核对')
    for share in shares:
        account_id = share.provider_account_id
        fact, stint, report = facts[account_id], stints[account_id], reports[account_id]
        if (stint.released_at or stint.incoming_id or not stint.started_at or not stint.entry_image
                or not stint.completed_at or not fact.evidence
                or not payment.created_at <= stint.started_at <= order.in_service_at <= fact.completed_at <= order.completed_at
                or stint.completed_at != fact.completed_at or not report.entry_image or not report.completion_image
                or share.team_completion_pending
                or (report.provider_id, report.amount, report.commission_rate) != (
                    share.provider_id, share.settlement_base, share.commission_rate)):
            raise ValueError('双陪原席的本人履约和结单凭证待核对')

    weights = {row.provider_account_id: row.settlement_base for row in shares}
    attribution = getattr(order, 'original_attribution', None)
    if attribution:
        original = initial_shares(order.original_amount, weights)
        expected = dict(original.shares)
        segments = list(attribution.segments.all())
        if (attribution.status != 'ACTIVE' or attribution.original_amount != order.original_amount
                or attribution.rounding_surplus != original.rounding_surplus
                or len(segments) != 2 or {row.slot for row in segments} != {1, 2}
                or {row.provider_account_id: row.original_share for row in segments} != expected
                or any(row.released_at or not row.started_at or facts[row.provider_account_id].segment_id != row.pk
                       or row.started_at != stints[row.provider_account_id].started_at
                       for row in segments)):
            raise ValueError('双陪原价份额或履约段待核对')
        weights = expected
    elif any(row.segment_id for row in facts.values()):
        raise ValueError('双陪原履约段待核对')

    payment_units = payment.coin_units_per_coin
    originals = {row.pk: _share_income(row, payment_units) for row in shares}
    precise = OrderPreciseSettlement.objects.filter(order=order).first()
    if payment_units == COIN_HUNDREDTHS:
        if (not precise or precise.payment_id != payment.pk or precise.coin_units_per_coin != payment_units
                or precise.finalized_at or precise.shop_transaction_id or precise.discount_terms is not None
                or precise.vip_discount_terms is not None or precise.paid_amount != -payment.amount
                or precise.shop_income + sum(originals.values()) != precise.paid_amount):
            raise ValueError('双陪原付款的百分位分账待核对')
        stored = list(precise.shares.all())
        if len(stored) != 2 or {row.assignment_id for row in stored} != set(originals):
            raise ValueError('双陪百分位原席位待核对')
        assignments = {row.pk: row for row in shares}
        for row in stored:
            share = assignments[row.assignment_id]
            if (row.version or row.handoff_id or row.transfer_event_id or row.posted_at or row.income_transaction_id
                    or (row.provider_id, row.provider_account_id, row.provider_business_cycle, row.settlement_base,
                        row.commission_type, row.commission_rate, row.commission_fixed, row.provider_income) != (
                        share.provider_id, share.provider_account_id, share.provider_business_cycle,
                        convert_coin_units(share.settlement_base, LEGACY_COIN_UNITS, payment_units),
                        share.commission_type, share.commission_rate,
                        convert_coin_units(share.commission_fixed, LEGACY_COIN_UNITS, payment_units), originals[share.pk])):
                raise ValueError('双陪百分位原席位或收益待核对')
    elif precise:
        raise ValueError('双陪原付款与分账单位待核对')
    return [{'assignment_id': row.pk, 'provider_account_id': row.provider_account_id,
             'provider_cycle': row.provider_business_cycle, 'original_share_order_units': weights[row.provider_account_id],
             'segment_id': facts[row.provider_account_id].segment_id,
             'pending_income': convert_coin_units(originals[row.pk], payment_units, units)} for row in shares]


def _dual_case_scope(case, seats):
    accounts = {row['provider_account_id'] for row in seats}
    segments = {row['segment_id'] for row in seats if row['segment_id']}
    for supplied, allowed in ((case.affected_provider_account_ids, accounts), (case.affected_segment_ids, segments)):
        if supplied is not None and (not isinstance(supplied, list)
                or any(type(pk) is not int or pk not in allowed for pk in supplied)):
            raise ValueError('双陪售后范围与原履约席位待核对')


def waiver_fingerprint(path, order_id, amount, units, reason, cycle, full_equivalent, partial_equivalent=None):
    fields = {'order_id': order_id, 'refund_amount': amount, 'coin_units_per_coin': units,
              'reason': reason, 'actor_cycle': cycle}
    if full_equivalent is not None:
        fields[FULL_EQUIVALENT] = full_equivalent
    if partial_equivalent is not None:
        fields[PARTIAL_EQUIVALENT] = partial_equivalent
    return fingerprint_for(path, fields)


def _approval(order, case, receipt):
    body = receipt.response if isinstance(receipt.response, dict) else {}
    audit = AdminAuditLog.objects.filter(pk=body.get('approval_id'), resource=AUDIT_RESOURCE,
        object_id=str(order.pk), operator_account_id=receipt.account_id).first()
    terms = audit.request_body if audit else {}
    if (not audit or not isinstance(terms, dict) or not case
            or (terms.get('case_id'), terms.get('request_id'), terms.get('fingerprint'))
               != (case.pk, receipt.request_id, receipt.request_fingerprint)
            or (body.get('status') == 'PENDING_FUNDS' and terms.get('case_opened_at') != case.created_at.isoformat())):
        raise WaiverConflict('免单原审批凭证待核对')
    return audit


def _ledger_row(tx, refund, kind, amount, units):
    if (not tx or tx.order_id != refund.order_id or tx.tx_type != kind or tx.amount != amount
            or tx.coin_units_per_coin != units or tx.status != Transaction.Status.SUCCESS
            or tx.balance_after != tx.balance_before + amount or tx.reversal_of_id or tx.reversals.exists()
            or (tx.operator_id, tx.operator_account_id) != (refund.operator_id, refund.operator_account_id)):
        raise ValueError('免单原资金流水待核对')


def _verified_approval(refund, data):
    order = refund.order
    approval = AdminAuditLog.objects.filter(pk=data.get('approval_id'), resource=AUDIT_RESOURCE,
        object_id=str(order.pk), operator_account_id=refund.operator_account_id, operator_id=refund.operator_id).first()
    terms = approval.request_body if approval else None
    if not isinstance(terms, dict):
        raise ValueError('免单原审批凭证待核对')
    case = order.aftersales.filter(pk=data.get('case_id')).first()
    partial = PARTIAL_PROOF in refund.benefit_effects
    points_partial = POINTS_PROOF in refund.benefit_effects and PARTIAL_EQUIVALENT in data
    opened = terms.get('case_opened_at')
    opened_at = parse_datetime(opened) if isinstance(opened, str) else None
    amount = terms.get('refund_order_units') if partial or points_partial else terms.get('order_amount')
    if (not case or case.account_id != order.customer_account_id or case.addon_payment_id
            or (not partial and opened != case.created_at.isoformat())
            or terms.get('order_amount') != order.amount or amount != refund.amount
            or (terms.get('case_id'), terms.get('request_id'), terms.get('fingerprint'), terms.get('reason'))
               != (case.pk, refund.client_request_id, refund.request_fingerprint, refund.reason)):
        raise ValueError('免单原审批与售后记录待核对')
    input_units = terms.get('approved_coin_units_per_coin')
    approval_amount = terms.get('approved_amount')
    cycle = terms.get('actor_cycle')
    if (input_units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS) or type(approval_amount) is not int
            or type(cycle) is not int or cycle <= 0
            or approval_amount != convert_coin_units(refund.amount, LEGACY_COIN_UNITS, input_units)
            or waiver_fingerprint(approval.path, order.pk, approval_amount, input_units, refund.reason, cycle,
                                  terms.get(FULL_EQUIVALENT), terms.get(PARTIAL_EQUIVALENT)) != refund.request_fingerprint):
        raise ValueError('免单原审批金额或请求凭证待核对')
    moment = terms.get('approved_at')
    approved_at = parse_datetime(moment) if isinstance(moment, str) else None
    if (not approved_at or not approved_at.tzinfo or not opened_at or not opened_at.tzinfo
            or not order.completed_at or not aftersale_deadline(order)
            or not max(opened_at, order.completed_at) <= approved_at <= refund.created_at
            or approved_at >= aftersale_deadline(order)):
        raise ValueError('免单原审批时间待核对')
    return terms, case


def _verified_plan(refund, data):
    terms, case = _verified_approval(refund, data)
    order, credit = refund.order, refund.customer_transaction
    units = data.get('coin_units_per_coin')
    keys = ('pending_deduction', 'wallet_deduction', 'deposit_deduction', 'rounding_to_store')
    if (units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or any(type(data.get(key)) is not int or data[key] < 0 for key in keys)):
        raise ValueError('免单承担凭证待核对')
    pending, wallet_debit, deposit_debit, rounding = (data[key] for key in keys)
    amount = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units)
    share = order.providers.filter(pk=terms.get('assignment_id'), provider_account_id=data.get('provider_account_id'),
                                   provider_business_cycle=data.get('provider_cycle')).first()
    partial = PARTIAL_PROOF in refund.benefit_effects
    pending_before = data.get('pending_before') if partial else (
        convert_coin_units(share.provider_income, LEGACY_COIN_UNITS, units) if share else None)
    points = POINTS_PROOF in refund.benefit_effects
    if points:
        from .points_main_order_waiver import original_basis, verify_case_scope, verify_equivalent

        receipt = order.points_redemption
        basis = original_basis(order, share, receipt, settled_partial_waiver=bool(
            order.settled_at and PARTIAL_EQUIVALENT in data and units == COIN_HUNDREDTHS))
        verify_case_scope(case, share, basis)
        verify_equivalent(basis['equivalent_units'], terms, data)
        if (basis != terms.get(POINTS_BASIS) or basis != data.get(POINTS_BASIS)
                or units != receipt.payment.coin_units_per_coin):
            raise ValueError('积分免单原批准与原待结收益待核对')
        pending_before = basis['pending_income']
        if PARTIAL_EQUIVALENT in data and (
                data.get('pending_before') != pending_before
                or data.get('pending_remaining') != pending_before - pending
                or data.get('remaining_refundable') != -receipt.payment.amount - amount):
            raise ValueError('积分部分免单原待结收益和可退店币待核对')
    if (data.get('refund_amount') != amount
            or not share or not share.settlement_base
            or (not points and share.provider_income != terms.get('pending_income'))
            or refund.recovered_amount != wallet_debit + deposit_debit
            or refund.recovered_coin_units_per_coin != units or pending + refund.recovered_amount != amount + rounding
            or type(pending_before) is not int or pending_before < 0
            or pending != min(pending_before, amount + rounding)
            or rounding != convert_coin_units((-refund.amount) % LEGACY_COIN_UNITS, LEGACY_COIN_UNITS, units)):
        raise ValueError('免单原份额、扣款及归店差额待核对')
    if points and not amount:
        if credit is not None:
            raise ValueError('积分免单零店币不应有返款流水')
    else:
        _ledger_row(credit, refund, Transaction.TxType.REFUND, amount, units)
        if ((credit.wallet.account_id, credit.wallet.user_id) != (order.customer_account_id, order.customer_id)
                or credit.created_at != refund.created_at):
            raise ValueError('免单实际返款钱包待核对')
    _verify_wallet_debit(refund, data, share, units)
    return terms, case, share


def _verify_wallet_debit(refund, data, share, units):
    wallet_debit, deposit_debit = data['wallet_deduction'], data['deposit_deduction']
    order = refund.order
    wallet_tx = order.transactions.filter(pk=data.get('wallet_debit_id')).first()
    if wallet_debit:
        _ledger_row(wallet_tx, refund, Transaction.TxType.REFUND, -wallet_debit, units)
        if ((wallet_tx.wallet.account_id, wallet_tx.wallet.user_id) != (share.provider_account_id, share.provider_id)
                or deposit_debit and wallet_tx.balance_after != 0):
            raise ValueError('免单陪玩钱包承担待核对')
    elif data.get('wallet_debit_id'):
        raise ValueError('免单钱包扣款凭证待核对')


def _verified_dual_plan(refund, data):
    terms, case = _verified_approval(refund, data)
    order, credit = refund.order, refund.customer_transaction
    payment = order.transactions.select_related('wallet').get(tx_type=Transaction.TxType.PAY)
    units = data.get('coin_units_per_coin')
    if units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
        raise ValueError('双陪免单资金单位待核对')
    shares = list(order.providers.order_by('provider_account_id')[:3])
    basis = _dual_basis(order, shares, payment, units)
    _dual_case_scope(case, basis)
    seats = data.get('providers')
    if (terms.get('dual_seats') != basis or not isinstance(seats, list) or len(seats) != 2
            or terms.get('payment_id') != payment.pk or data.get('payment_id') != payment.pk
            or refund.amount != order.amount or not credit or payment.pk >= credit.pk
            or credit.wallet_id != payment.wallet_id or credit.wallet.user_id != order.customer_id
            or credit.created_at != refund.created_at):
        raise ValueError('双陪免单原审批、席位或实际返款待核对')
    amount = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, units)
    _ledger_row(credit, refund, Transaction.TxType.REFUND, amount, units)
    allocation = paid_coin_refund_burden(coin_units=refund.amount, original_price_weights={
        row['assignment_id']: row['original_share_order_units'] for row in basis})
    keys = ('pending_deduction', 'wallet_deduction', 'deposit_deduction')
    for row, expected, share in zip(seats, basis, shares):
        burden = convert_coin_units(allocation.amounts[share.pk], LEGACY_COIN_UNITS, units)
        if (not isinstance(row, dict) or any(row.get(k) != v for k, v in expected.items())
                or any(type(row.get(k)) is not int or row[k] < 0 for k in keys)
                or row.get('coin_units_per_coin') != units or row.get('burden') != burden
                or row.get('shortfall', 0) != 0 or row['pending_deduction'] != expected['pending_income']
                or sum(row[k] for k in keys) != burden):
            raise ValueError('双陪逐席原份额、承担额或取整待核对')
        _verify_wallet_debit(refund, row, share, units)
    if (any(data.get(k) != sum(row[k] for row in seats) for k in keys) or data.get('refund_amount') != amount
            or data.get('rounding_to_store') != convert_coin_units(allocation.rounding_to_store_units, LEGACY_COIN_UNITS, units)
            or refund.recovered_amount != data['wallet_deduction'] + data['deposit_deduction']
            or refund.recovered_coin_units_per_coin != units):
        raise ValueError('双陪免单合计与原付款待核对')
    return terms, case, list(zip(seats, shares))


def verify_waiver_deposit_charge(refund, profile, wallet, amount, actor, units):
    data = waiver_evidence(refund)
    allowed = (Order.PaymentStatus.PAID, Order.PaymentStatus.PARTIALLY_REFUNDED) if (
        data and PARTIAL_PROOF in refund.benefit_effects) else (Order.PaymentStatus.PAID,)
    if (not data or refund.operator_account_id != actor.pk or refund.order.payment_status not in allowed
            or refund.order.status != Order.Status.COMPLETED
            or not wallet.is_active or wallet.balance or amount <= 0):
        raise ValueError('免单原押金扣款或审批凭证待核对')
    if DUAL_PROOF in refund.benefit_effects:
        terms, case, seats = _verified_dual_plan(refund, data)
        item = next(((row, share) for row, share in seats if share.provider_account_id == profile.account_id), None)
        if not item:
            raise ValueError('免单实缴押金归属待核对')
        data, share = item
    else:
        terms, case, share = _verified_plan(refund, data)
    if (case.status != 'OPEN' or terms.get('case_opened_at') != case.created_at.isoformat()
            or (data.get('deposit_deduction'), data.get('coin_units_per_coin')) != (amount, units)
            or (profile.account_id, profile.user_id, profile.deposit_business_cycle) !=
            (share.provider_account_id, share.provider_id, share.provider_business_cycle)
            or (wallet.account_id, wallet.user_id, wallet.coin_units_per_coin) !=
               (share.provider_account_id, share.provider_id, units)):
        raise ValueError('免单实缴押金归属待核对')


def _cash_debits(refund, data, share):
    ids = {data['wallet_debit_id']} if data['wallet_deduction'] else set()
    deposit_id = None
    if data['deposit_deduction']:
        gap = refund.deposit_deficits.filter(pk=data.get('deposit_deficit_id'), source_kind='DIRECT',
            account_id=share.provider_account_id, account_business_cycle=share.provider_business_cycle,
            coin_units_per_coin=data['coin_units_per_coin'], amount=data['deposit_deduction']).first()
        if not gap:
            raise ValueError('免单押金缺口回执待核对')
        debit = gap.source_store_transaction
        _ledger_row(debit, refund, Transaction.TxType.DEPOSIT_INCOME, -gap.amount, data['coin_units_per_coin'])
        if (debit.wallet.account_id or not debit.wallet.user_id
                or debit.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                or (debit.deposit_owner_id, debit.deposit_business_cycle) != (gap.account_id, gap.account_business_cycle)):
            raise ValueError('免单实缴押金流水归属待核对')
        ids.add(debit.pk)
        deposit_id = debit.pk
    elif data.get('deposit_deficit_id'):
        raise ValueError('免单押金扣款凭证待核对')
    return ids, deposit_id


def _verified_shop_credits(refund, data, shop_amount):
    order = refund.order
    units = data['coin_units_per_coin']
    shop_ids = data.get('shop_credit_ids')
    if not isinstance(shop_ids, list) or not all(type(pk) is int for pk in shop_ids):
        raise ValueError('免单门店到账凭证待核对')
    expected = [amount for amount in (shop_amount, data['rounding_to_store']) if amount]
    credits = list(order.transactions.filter(pk__in=shop_ids).order_by('pk'))
    if len(credits) != len(expected) or shop_ids != [row.pk for row in credits]:
        raise ValueError('免单门店到账凭证待核对')
    for row, amount in zip(credits, expected):
        _ledger_row(row, refund, Transaction.TxType.SHOP_INCOME, amount, units)
        if row.wallet.account_id or not row.wallet.user_id or row.wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME:
            raise ValueError('免单门店到账钱包待核对')
    return set(shop_ids)


def _verify_closed_case(refund, case, *, partial=False):
    status = 'PARTIALLY_REFUNDED' if partial else 'REFUNDED'
    if (case.status != status or case.operator_id != refund.operator_account_id
            or case.resolved_at != refund.created_at or case.resolution != refund.reason):
        raise ValueError('免单原审批或结案凭证待核对')


def mixed_waiver_candidate(order):
    return (order.required_provider_count == 1 and order.funding_terms is None
            and not hasattr(order, 'points_redemption') and has_partial_waivers(order)
            and order.refund_records.filter(Q(negotiation_execution__isnull=False) | Q(**{
                f'benefit_effects__{PARTIAL_PROOF}__has_key': PRIOR_NEGOTIATION,
            })).exists())


def mixed_waiver_history(order, *, read_only=False):
    """Recognize only the wallet principal mix, then verify every return."""
    if mixed_waiver_candidate(order):
        from .settlement import SettlementError

        try:
            return verify_partial_waivers(order, read_only=read_only)
        except (ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
            raise SettlementError('主单普通退款及续免待结凭证待核对') from exc
    return None


def _ordinary_refund_prefix(order, refund):
    """Bind the one ordinary refund to its original service and unpaid share."""
    from .models import NegotiationExecution

    execution = NegotiationExecution.objects.filter(refund=refund, proposal__case__order=order).select_related(
        'proposal__case', 'customer_transaction__wallet').first()
    basis = execution.proposal.precise_basis if execution else None
    if (not execution or not isinstance(basis, dict)
            or order.escort_mode != Order.EscortMode.SINGLE or order.dispatch_route != Order.DispatchRoute.PUBLIC
            or order.requires_boss_selection or order.source_order_id or order.inviter_account_id
            or order.inviter_id or order.inviter_commission or order.promotion_id
            or hasattr(order, 'points_redemption') or hasattr(order, 'direct_payment')
            or hasattr(order, 'store_card_payment') or hasattr(order, 'reservation') or hasattr(order, 'platform_subsidy')
            or set(basis) != {'coin_units_per_coin', 'plan_id', 'share_id', 'scope', 'payment_id', 'wallet_id',
                              'started_at', 'snapshot_id', 'sources', 'partial_refund'}
            or execution.completed_by_negotiation or not execution.termination_processed_at
            or execution.finalized_at or execution.shop_transaction_id
            or execution.proposal.case.negotiation_proposals.exclude(pk=execution.proposal_id).filter(
                Q(execution__isnull=False) | ~Q(status__in=('REJECTED', 'SUPERSEDED'))).exists()
            or list(order.aftersales.values_list('pk', flat=True)) != [execution.proposal.case_id]
            or refund.recovered_amount or refund.deposit_deficits.exists() or refund.recovery_lines.exists()
            or not isinstance(refund.benefit_effects, dict)
            or refund.benefit_effects.get('negotiation_execution_version') != 1
            or any(key in refund.benefit_effects for key in ('ordinary_transfer_negotiation_version',
                                                             'ordinary_transfer_followup_version'))
            or not 0 < refund.amount < order.amount or refund.amount % PARTIAL_STEP
            or not order.completed_at <= refund.created_at <= execution.termination_processed_at):
        raise ValueError('续免须核对原普通部分退款和结案凭证')
    return execution


def _verify_ordinary_refund_prefix(execution, *, read_only):
    from .negotiation_execution import verify_execution
    from .negotiation_termination import verify_termination_evidence

    verify_execution(execution, waiver_receipt_read=read_only)
    verify_termination_evidence(execution)


def verify_partial_waivers(order, *, checking_execution=None, read_only=False):
    """Read each approval and the ordered returns against one original debit."""
    store = current_store()
    if not store or order._state.db != store.database_alias:
        raise ValueError('主单部分免单的所属门店待核对')
    if checking_execution is None and order.refund_records.filter(negotiation_execution__isnull=False).exists():
        if read_only:
            order = Order.objects.get(pk=order.pk)
        else:
            from .financial_lock import lock_existing_order_money

            with transaction.atomic():
                order = Order.objects.select_for_update().get(pk=order.pk)
                lock_existing_order_money()
                return _verify_partial_waivers(order, checking_execution=None, read_only=False)
    return _verify_partial_waivers(order, checking_execution=checking_execution, read_only=read_only)


def _verify_partial_waivers(order, *, checking_execution, read_only):
    fully_refunded = order.payment_status == Order.PaymentStatus.REFUNDED
    if (order.status != Order.Status.COMPLETED or not order.completed_at
            or order.payment_status not in (Order.PaymentStatus.PARTIALLY_REFUNDED, Order.PaymentStatus.REFUNDED)
            or order.required_provider_count != 1
            or order.funding_terms is not None or not order.in_service_at
            or order.original_amount != order.amount or order.is_gift_snapshot
            or order.addon_intents.filter(payment__isnull=False).exists()):
        raise ValueError('主单部分免单的原订单待核对')
    assignments = list(order.providers.all()[:2])
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet')[:2])
    if len(assignments) != 1 or len(payments) != 1:
        raise ValueError('主单部分免单的原付款或陪玩待核对')
    refunds = tuple(order.refund_records.select_related('customer_transaction__wallet').order_by('pk'))
    payment = payments[0]
    units = payment.coin_units_per_coin
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
    original_income = _partial_pending_at_payment(order, assignments[0], payment)
    sources = verified_sources(order, verify_default_principal_posting(order, payment.wallet), lock=False)
    if (not refunds or (fully_refunded and len(refunds) < 2)
            or payment.wallet.user_id != order.customer_id or payment.created_at > order.in_service_at):
        raise ValueError('主单部分免单的原付款待核对')
    movements = {payment.pk}
    refund_ids, deposits = set(), set()
    refunded = pending = recovered = 0
    zero_income_refund = None
    previous_at = payment.created_at
    prior_execution = None
    if not is_waiver_refund(refunds[0]):
        prior = refunds[0]
        prior_execution = _ordinary_refund_prefix(order, prior)
        charge = prior_execution.shares.get()
        credit = prior.customer_transaction
        if (units != COIN_HUNDREDTHS or charge.assignment_id != assignments[0].pk
                or charge.original_income != original_income or charge.pending_deduction != charge.burden
                or charge.coin_units_per_coin != units or charge.wallet_deduction or charge.deposit_deduction
                or charge.wallet_transaction_id or charge.deposit_deficit_id
                or credit is None or credit.pk != prior_execution.customer_transaction_id
                or credit.wallet_id != payment.wallet_id or credit.pk <= payment.pk
                or credit.amount != convert_coin_units(prior.amount, LEGACY_COIN_UNITS, units)
                or charge.burden != credit.amount or charge.retained_income != original_income - credit.amount
                or credit.created_at < previous_at):
            raise ValueError('续免须核对原付款、原返款和本人待结收益')
        _ledger_row(credit, prior, Transaction.TxType.REFUND, credit.amount, units)
        movements.add(credit.pk)
        refund_ids.add(credit.pk)
        refunded = pending = credit.amount
        previous_at = credit.created_at
    prior_id = prior_execution.pk if prior_execution else None
    later_refunds = refunds[1:] if prior_execution else refunds
    if (checking_execution is not None and checking_execution != prior_id
            or order.refund_records.filter(pk__in=[row.pk for row in later_refunds],
                                           negotiation_execution__isnull=False).exists()):
        raise ValueError('续免原退款轮次待核对')
    for refund in later_refunds:
        data = waiver_evidence(refund)
        if not data or PARTIAL_PROOF not in refund.benefit_effects or refund.amount <= 0 or refund.amount % PARTIAL_STEP:
            raise ValueError('主单部分免单的原金额或来源待核对')
        terms, case, share = _verified_plan(refund, data)
        credit = refund.customer_transaction
        remaining = paid - refunded - credit.amount
        if (terms.get('payment_id') != payment.pk or data.get('payment_id') != payment.pk
                or terms.get(PRIOR_NEGOTIATION) != prior_id or data.get(PRIOR_NEGOTIATION) != prior_id
                or (prior_id and (type(terms[PRIOR_NEGOTIATION]) is not int
                                  or type(data[PRIOR_NEGOTIATION]) is not int))
                or (prior_execution and refund.created_at <= prior_execution.termination_processed_at)
                or data['coin_units_per_coin'] != units or credit.wallet_id != payment.wallet_id
                or credit.pk <= max(movements) or credit.created_at < previous_at
                or (share.provider_id, share.provider_account_id) != (order.provider_id, order.provider_account_id)
                or share.provider_income != order.provider_income
                or data.get('pending_before') != original_income - pending
                or data.get('pending_remaining') != original_income - pending - data['pending_deduction']
                or remaining < 0 or type(data.get('remaining_refundable')) is not int
                or data['remaining_refundable'] != remaining):
            raise ValueError('主单部分免单的原付款及剩余金额待核对')
        refund_status = 'PARTIALLY_REFUNDED' if remaining else 'REFUNDED'
        if not isinstance(case.history, list) or sum(1 for entry in case.history if isinstance(entry, dict)
                and (entry.get('created_at'), entry.get('client_request_id'), entry.get('resolved_at'), entry.get('status'),
                     entry.get('operator_id'), entry.get('resolution')) == (
                    terms['case_opened_at'], terms.get('case_request_id'), refund.created_at.isoformat(), refund_status,
                    refund.operator_account_id, refund.reason)) != 1:
            raise ValueError('主单部分免单的原工单轮次待核对')
        debits, deposit_id = _cash_debits(refund, data, share)
        entries = debits
        if not remaining:
            _verify_closed_case(refund, case)
            entries = debits | _verified_shop_credits(refund, data, paid - original_income)
        elif data.get('shop_credit_ids') != []:
            raise ValueError('主单部分免单的门店到账待核对')
        if movements.intersection(entries) or any(pk <= credit.pk for pk in entries):
            raise ValueError('主单部分免单资金流水重复或顺序不一致')
        movements.update({credit.pk, *entries})
        refund_ids.add(credit.pk)
        if deposit_id:
            deposits.add(deposit_id)
        refund_ids.update(debits - {deposit_id})
        refunded += credit.amount
        pending += data['pending_deduction']
        recovered += refund.recovered_amount
        previous_at = credit.created_at
        if data['pending_deduction'] and pending == original_income:
            zero_income_refund = refund
    restored = 0
    for row in sources:
        if row.kind != 'PREPAID' or row.refunded_amount != min(row.amount, max(0, refunded - restored)):
            raise ValueError('主单部分免单的原本金批次顺序待核对')
        restored += row.amount
    refund_time_ok = (previous_at <= order.refunded_at <= prior_execution.termination_processed_at
                      if prior_execution and len(refunds) == 1 and order.refunded_at else
                      order.refunded_at == previous_at)
    if (not 0 < refunded <= paid or (refunded == paid) != fully_refunded or refunded != pending + recovered
            or not refund_time_ok
            or (fully_refunded and (order.settled_at != previous_at or pending != original_income))
            or set(order.transactions.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS)
                   .values_list('pk', flat=True)) != refund_ids
            or ((fully_refunded or not order.settled_at)
                and set(order.transactions.filter(status=Transaction.Status.SUCCESS)
                        .values_list('pk', flat=True)) != movements)):
        raise ValueError('主单部分免单的原批次或实际退款不一致')
    if prior_execution and checking_execution is None:
        _verify_ordinary_refund_prefix(prior_execution, read_only=read_only)
    return PartialWaiverHistory(refunds, payment, refunded, pending, recovered, frozenset(movements),
                                frozenset(deposits), zero_income_refund, original_income, prior_id)


def verify_posted_waiver(refund, *, read_only=False):
    """Reconcile the approved operation with its actual original-source refund."""
    store = current_store()
    data = waiver_evidence(refund)
    order, credit = refund.order, refund.customer_transaction
    if data and PARTIAL_PROOF in refund.benefit_effects:
        history = verify_partial_waivers(order, read_only=read_only)
        if any(row.pk == refund.pk for row in history.refunds):
            return credit
    points_partial = data and POINTS_PROOF in refund.benefit_effects and PARTIAL_EQUIVALENT in data
    if (not store or refund._state.db != store.database_alias or not data
            or (not points_partial and not posted_waivers().filter(pk=refund.pk).exists())):
        raise ValueError('订单原全额免单凭证待核对')
    dual = DUAL_PROOF in refund.benefit_effects
    points = POINTS_PROOF in refund.benefit_effects
    if dual:
        terms, case, seats = _verified_dual_plan(refund, data)
        if order.settled_at != refund.created_at:
            raise ValueError('双陪全额免单终态待核对')
    else:
        terms, case, share = _verified_plan(refund, data)
        seats = [(data, share)]
    _verify_closed_case(refund, case, partial=points_partial)
    if points_partial:
        from .models import OrderOriginalShareTransfer, PointsNegotiationPosting

        if (case.negotiation_proposals.exists()
                or OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order).exists()
                or PointsNegotiationPosting.objects.filter(points_refund__redemption__order=order).exists()):
            raise ValueError('积分部分免单与协商售后凭证冲突')
    if points:
        from .points_service_refund import _plan

        receipt, assets, _ = _plan(order, None, None, history_only=True, lock=False)
        if [row.refund_id for row in assets] != [refund.pk]:
            raise ValueError('积分免单缺少唯一原返还凭证')
        payment = receipt.payment
        if (points_partial and credit and payment.coin_units_per_coin == COIN_HUNDREDTHS
                and data['pending_deduction'] == credit.amount and not refund.recovered_amount):
            from .points_main_order_waiver import verify_maturing_return_sources

            verify_maturing_return_sources(order, assets[0])
    else:
        snapshot = verify_default_principal_posting(order, credit.wallet)
        sources = verified_sources(order, snapshot, lock=False)
        if any(row.kind != 'PREPAID' or row.refunded_amount != row.amount for row in sources):
            raise ValueError('免单原本金批次或付款待核对')
        payment = order.transactions.get(tx_type=Transaction.TxType.PAY)
    if (payment.pk != terms.get('payment_id') or payment.pk != data.get('payment_id')
            or (credit and payment.pk >= credit.pk) or payment.created_at > refund.created_at):
        raise ValueError('免单原本金批次或付款待核对')
    units = data['coin_units_per_coin']
    transaction_ids = {payment.pk}
    if credit:
        transaction_ids.add(credit.pk)
    for seat, share in seats:
        debits, _ = _cash_debits(refund, seat, share)
        if (dual or points) and (transaction_ids.intersection(debits) or any(pk <= (credit or payment).pk for pk in debits)):
            raise ValueError('免单承担流水重复或顺序不一致')
        transaction_ids.update(debits)
    if (dual or points) and refund.deposit_deficits.count() != sum(bool(seat['deposit_deduction']) for seat, _ in seats):
        raise ValueError('免单押金承担回执待核对')
    if points_partial:
        shop_amount = 0
    elif dual or points:
        shop_amount = credit.amount - data['pending_deduction']
    else:
        shop_amount = convert_coin_units(order.shop_income, LEGACY_COIN_UNITS, units)
    shop_ids = _verified_shop_credits(refund, data, shop_amount)
    observed = order.transactions.filter(status=Transaction.Status.SUCCESS)
    if points_partial and order.settled_at:
        from .points_main_order_waiver import verify_partial_waiver_settlement

        transaction_ids.update(verify_partial_waiver_settlement(refund, receipt, share, data))
        observed = observed.exclude(tx_type__in=(Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME))
    if set(observed.values_list('pk', flat=True)) != transaction_ids | shop_ids:
        raise ValueError('免单订单对账发现其他资金流水')
    return credit


def read_waiver_credit(refund):
    try:
        return verify_posted_waiver(refund, read_only=True)
    except (ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned):
        return None


def verified_waiver_order_ids(order_ids):
    closed_partial_waivers = OrderRefund.objects.filter(
        order__status=Order.Status.COMPLETED, order__payment_status=Order.PaymentStatus.REFUNDED,
        order__required_provider_count=1, order__refunded_at=F('created_at'),
        benefit_effects__source=SOURCE, **{f'benefit_effects__{PARTIAL_PROOF}__remaining_refundable': 0},
    ).exclude(**{f'benefit_effects__{PARTIAL_PROOF}__has_key': PRIOR_NEGOTIATION})
    refunds = (posted_waivers() | closed_partial_waivers).filter(order_id__in=order_ids).select_related(
        'order', 'customer_transaction__wallet',
    )
    return {refund.order_id for refund in refunds if read_waiver_credit(refund) is not None}


def verify_waiver_deposit_origin(deficit):
    refund = deficit.refund
    verify_posted_waiver(refund)
    data = waiver_evidence(refund)
    if DUAL_PROOF in refund.benefit_effects:
        data = next((row for row in data['providers'] if row['provider_account_id'] == deficit.account_id), {})
    if (data.get('deposit_deficit_id'), data.get('deposit_deduction'), data.get('coin_units_per_coin'),
            data.get('provider_account_id'), data.get('provider_cycle')) != (
            deficit.pk, deficit.amount, deficit.coin_units_per_coin, deficit.account_id, deficit.account_business_cycle):
        raise ValueError('免单原押金扣款凭证待核对')


def _post(order, case, refund, payment, plan, buyer, recipients, shop, clock, actor, legacy_operator, *, history):
    from common.logging_utils import new_trace_id
    from wallet.refund_deposit import charge_waiver_deposit
    from .aftersale import append_history, schedule_aftersale_notices
    from .notifier import notify_order_update
    from .refunds import post_refund_locked, schedule_refund_notices
    from .services import _credit_wallet
    from .state_machine import log_only

    units = plan['coin_units_per_coin']
    marker = next(key for key in WAIVER_PROOFS if key in refund.benefit_effects)
    partial, dual = marker == PARTIAL_PROOF, marker == DUAL_PROOF
    points = marker == POINTS_PROOF
    points_partial = points and PARTIAL_EQUIVALENT in plan
    closes_order = not points_partial and (not partial or plan['remaining_refundable'] == 0)
    amount = plan['refund_amount']
    trace = new_trace_id()
    posting = dict(order=order, event=SCOPE, trace_id=trace, posting_clock=clock,
                   operator=legacy_operator, operator_account=actor, coin_units_per_coin=units)
    if points:
        from .points_service_refund import refund_assets_locked

        field = PARTIAL_EQUIVALENT if points_partial else FULL_EQUIVALENT
        equivalent = convert_coin_units(plan[field], units, LEGACY_COIN_UNITS)
        assets = refund_assets_locked(order_id=order.pk, refund_id=refund.pk, waiver_clock=clock,
                                      equivalent_units=equivalent)
        refund.customer_transaction = assets.coin_transaction
        plan['points_refund_id'] = assets.pk
        plan['returned_points_hundredths'] = assets.points_hundredths
    else:
        refund_default_sources(order, refund.amount, wallet_units=units)
        refund.customer_transaction = _credit_wallet(**posting, amount=amount, tx_type=Transaction.TxType.REFUND,
            remark=f'主单免单返款：{order.order_no}', user_id=buyer.user_id, account_id=buyer.account_id)
    refund.recovered_amount = plan['wallet_deduction'] + plan['deposit_deduction']
    refund.recovered_coin_units_per_coin = units
    refund.save(update_fields=['customer_transaction', 'recovered_amount', 'recovered_coin_units_per_coin'])
    seats = plan['providers'] if dual else [plan]
    for seat, (provider, _) in zip(seats, recipients):
        debit_amount = seat['wallet_deduction']
        if not debit_amount:
            continue
        debit = post_refund_locked(provider, -debit_amount, units, order=order, operator=legacy_operator,
            operator_account=actor, remark=f'主单免单承担：{order.order_no}')
        seat['wallet_debit_id'] = debit.pk
    if plan['deposit_deduction']:
        refund.save(update_fields=['benefit_effects'])
        for seat, (provider, profile) in zip(seats, recipients):
            if seat['deposit_deduction']:
                gap = charge_waiver_deposit(refund=refund, profile=profile, wallet=provider, platform=shop,
                    amount=seat['deposit_deduction'], operator=legacy_operator, operator_account=actor, units=units)
                seat['deposit_deficit_id'] = gap.pk
    if partial:
        # Keep the original shop share even if an earlier waiver used cash.
        shop_amount = -payment.amount - (history.deducted_pending + plan['pending_before']) if closes_order else 0
    elif points_partial:
        shop_amount = 0
    elif dual or points:
        shop_amount = amount - plan['pending_deduction']
    else:
        shop_amount = convert_coin_units(order.shop_income, LEGACY_COIN_UNITS, units)
    shop_ids = []
    for value, label in ((shop_amount, '主单免单门店收入'), (plan['rounding_to_store'], '主单免单取整差额')):
        credit = _credit_wallet(**posting, amount=value, tx_type=Transaction.TxType.SHOP_INCOME,
                                remark=f'{label}：{order.order_no}', platform=True)
        if credit:
            shop_ids.append(credit.pk)
    plan['shop_credit_ids'] = shop_ids
    refund.benefit_effects = {'source': SOURCE, marker: plan}
    refund.save(update_fields=['benefit_effects'])

    order.payment_status = Order.PaymentStatus.REFUNDED if closes_order else Order.PaymentStatus.PARTIALLY_REFUNDED
    order.refunded_at = clock.at
    if closes_order:
        order.settled_at = clock.at
    order.save(update_fields=['payment_status', 'refunded_at', 'settled_at', 'updated_at'])
    case.status = 'REFUNDED' if closes_order else 'PARTIALLY_REFUNDED'
    case.resolution, case.operator, case.resolved_at = refund.reason, actor, clock.at
    append_history(case)
    from wallet.income_priority_evidence import attach_closure
    attach_closure(case)
    case.save(update_fields=['status', 'resolution', 'operator', 'resolved_at', 'history'])
    log_only(order, action='REFUND', operator=legacy_operator, operator_account=actor, reason=refund.reason)
    verify_posted_waiver(refund)
    if closes_order and settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED:
        if points:
            from .platform_service_fee_points import record_points_at_settlement

            record_points_at_settlement(order, order.points_redemption)
        else:
            from .platform_service_fee import record_at_settlement

            refunds = (*history.refunds, refund) if history else (refund,)
            record_at_settlement(order, payment, clock.at, prior_refunds=refunds)
        if not order.platform_service_fees.filter(payment=payment, status=PlatformServiceFeeAccrual.Status.NOT_DUE,
                                                 fee_coin_hundredths=0).exists():
            raise ValueError('原付款结算前全额免单的平台服务费凭证待核对')
    if points_partial:
        schedule_aftersale_notices(order, case, resolved=True)
    else:
        schedule_refund_notices(order, refund.amount, partial=not closes_order)
    transaction.on_commit(lambda: notify_order_update(order), robust=True)
    from wallet.notifier import notify_wallet_update
    for provider, _ in recipients:
        transaction.on_commit(lambda wallet=provider: notify_wallet_update(wallet), robust=True)


def _plan_funding(shares, recipients, basis, allocation, units, clock):
    from wallet.cash_deposits import verify_cash_deposit_balance
    from wallet.deposit_amounts import deposit_pool_balance
    from wallet.refund_deposit import enabled as deposit_enabled

    shop = None
    pool = None
    plans = []
    for share, (provider, profile), facts in zip(shares, recipients, basis):
        burden = convert_coin_units(allocation.amounts[share.pk], LEGACY_COIN_UNITS, units)
        pending = min(facts['pending_income'], burden)
        remainder = burden - pending
        wallet_debit = min(remainder, provider.balance)
        deposit_debit = 0
        if remainder and shop is None:
            shop = get_platform_wallet(for_update=True)
            if not shop.is_active or shop.coin_units_per_coin != units:
                raise ValidationError('门店钱包精度或状态待核对')
        if remainder > wallet_debit and profile.deposit_paid_hundredths and deposit_enabled():
            if profile.deposit_business_cycle != share.provider_business_cycle:
                raise ValidationError('原实缴押金周期待核对')
            verify_cash_deposit_balance(profile, provider, shop, now=clock.at)
            if pool is None:
                pool = deposit_pool_balance(shop)
                if shop.balance < pool:
                    raise ValidationError('门店实缴押金账目待核对')
            deposit_available = convert_coin_units(profile.deposit_paid_hundredths, COIN_HUNDREDTHS, units)
            deposit_debit = min(remainder - wallet_debit, deposit_available, pool)
            pool -= deposit_debit
        plans.append({**facts, 'burden': burden, 'coin_units_per_coin': units, 'pending_deduction': pending,
            'wallet_deduction': wallet_debit, 'deposit_deduction': deposit_debit,
            'shortfall': remainder - wallet_debit - deposit_debit})
    return shop, plans


@transaction.atomic
def approve_waiver(request, *, order_id, refund_amount, input_units, reason, request_id, full_equivalent=None,
                   partial_equivalent=None):
    from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write
    from .aftersale import append_history

    actor = current_waiver_staff(request.account, request.legacy_user)
    fingerprint = waiver_fingerprint(request.path, order_id, refund_amount, input_units, reason,
                                    actor.business_cycle, full_equivalent, partial_equivalent)
    pause = None
    try:
        admit_wallet_write()
    except WalletBookWritePaused as exc:
        pause = exc
    lifecycle = None
    if pause is None and settings.PROVIDER_LIFECYCLE_INTEGRATION_ENABLED:
        from engagement import settlement_lifecycle
        lifecycle = settlement_lifecycle.capture(order_id, include_inviter=False)
        settlement_lifecycle.lock(lifecycle)
    if pause is None and settings.PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED:
        from console.payroll_event_barrier import lock_payment_refund_events
        lock_payment_refund_events()
    order = Order.objects.select_for_update().filter(pk=order_id).first()
    if not order:
        raise NotFound('本店订单不存在')
    case = order.aftersales.select_for_update().first()
    actor = current_waiver_staff(actor, request.legacy_user)
    receipt = IdempotencyKey.objects.select_for_update().filter(account=actor, request_id=request_id).first()
    if receipt:
        if receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint:
            raise WaiverConflict('此操作编号已用于其他请求')
        result = receipt.response
        if not isinstance(result, dict) or result.get('status') not in ('PENDING_FUNDS', 'POSTED'):
            raise WaiverConflict('免单原回执待核对')
        if (result['status'] == 'POSTED' and (type(result.get('refund_id')) is not int or result['refund_id'] <= 0)
                or result['status'] == 'PENDING_FUNDS' and 'refund_id' in result):
            raise WaiverConflict('免单原回执待核对')
    approval = _approval(order, case, receipt) if receipt else None
    if receipt and receipt.response.get('refund_id'):
        refund = order.refund_records.filter(pk=receipt.response['refund_id']).first()
        try:
            data = waiver_evidence(refund) if refund else None
            if (not data or data.get('approval_id') != approval.pk
                    or receipt.response != {**data, 'status': 'POSTED', 'refund_id': refund.pk}):
                raise ValueError('免单原回执待核对')
            verify_posted_waiver(refund)
        except (ValueError, ValidationError, ObjectDoesNotExist, MultipleObjectsReturned) as exc:
            raise WaiverConflict('免单原返款凭证待核对') from exc
        request._request._business_audit_recorded = True
        return {key: value for key, value in receipt.response.items() if key != PRIOR_NEGOTIATION}
    if pause:
        raise pause
    if lifecycle is not None:
        settlement_lifecycle.verify(order_id, lifecycle, include_inviter=False)
    lock_order_money()
    # Staff receipts are per account. The same order can post a refund number only once.
    if order.refund_records.select_for_update().filter(client_request_id=request_id).exists():
        raise WaiverConflict('此操作编号已用于其他请求')
    dual = order.required_provider_count == 2
    points = hasattr(order, 'points_redemption')
    points_partial = partial_equivalent is not None
    if dual and refund_amount != convert_coin_units(order.amount, LEGACY_COIN_UNITS, input_units):
        raise ValidationError('双陪主单仅支持首次全额免单，请填写原实付金额')
    if (points != (full_equivalent is not None or points_partial)
            or (points_partial and full_equivalent is not None)):
        raise ValidationError('积分主单首次免单须同时提交本次成交等值和实退店币')
    history = (verify_partial_waivers(order) if not (points or dual)
               and order.payment_status == Order.PaymentStatus.PARTIALLY_REFUNDED else None)
    shares = _original_shares(order, history, dual=dual, points=points)
    share = shares[0]
    allowed_case_statuses = ('OPEN', 'PARTIALLY_REFUNDED') if history and not receipt else ('OPEN',)
    if (case and (case.account_id != order.customer_account_id or case.status not in allowed_case_statuses
                  or case.addon_payment_id
                  or (case.negotiation_proposals.exists() and not (history and history.prior_execution_id))
                  or case.withdrawal_holds.exists()
                  or case.income_adjustments.exists()
                  or (not dual and ((case.affected_segment_ids and not points)
                      or case.affected_provider_account_ids not in (None, [], [share.provider_account_id]))))):
        raise WaiverConflict('原售后范围或状态待核对')
    if not receipt and has_pending_waiver(order):
        raise WaiverConflict('本单已有免单审批，请使用原操作编号')
    payment, buyer, recipients = _funding(order, shares, history, points=points)
    clock = require_clock()
    deadline = aftersale_deadline(order)
    if not receipt and (not deadline or not order.completed_at <= clock.at < deadline):
        raise ValidationError('订单已过售后期，不能发起免单')
    units = buyer.coin_units_per_coin
    if any(provider.coin_units_per_coin != units for provider, _ in recipients):
        raise ValidationError('老板和陪玩钱包精度待核对')
    requested = convert_coin_units(refund_amount, input_units, LEGACY_COIN_UNITS)
    returned = convert_coin_units(requested, LEGACY_COIN_UNITS, units)
    remaining = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units) - (history.refunded if history else 0)
    partial = not points and requested < order.amount
    if requested < 0 or (not points_partial and not requested) or returned > remaining:
        raise ValidationError('免单金额超过原付款剩余可退金额')
    if points:
        field = PARTIAL_EQUIVALENT if points_partial else FULL_EQUIVALENT
        input_equivalent = partial_equivalent if points_partial else full_equivalent
        equivalent = convert_coin_units(input_equivalent, input_units, LEGACY_COIN_UNITS)
        if points_partial and units != COIN_HUNDREDTHS:
            raise ValidationError('积分首次部分免单须沿用原百分位付款')
        if refund_amount != convert_coin_units(requested, LEGACY_COIN_UNITS, input_units):
            raise ValidationError('积分免单实退店币精度待核对')
    if partial and (requested % PARTIAL_STEP or payment.coin_units_per_coin != units):
        raise ValidationError('部分免单金额须为整店币，且沿用原付款钱包精度')
    if (partial or points_partial) and any(value is None for value in (order.service_clock_version, order.service_aftersale_hours,
                                                   order.service_freeze_hours, order.service_deposit_percent)):
        raise ValidationError('原服务结算时点待核对')
    if dual:
        basis = _dual_basis(order, shares, payment, units)
        if case:
            _dual_case_scope(case, basis)
        approval_basis = {'dual_seats': basis}
    else:
        approval_basis = {'assignment_id': share.pk}
        if points:
            from .points_main_order_waiver import initial_basis, verify_case_scope

            points_basis, assets = initial_basis(order, share, equivalent=equivalent, lock=True)
            if assets.coin_units != requested or assets.is_final == points_partial:
                raise ValidationError('本次免单等值及实退店币须与原积分付款一致')
            pending_before = points_basis['pending_income']
            approval_basis.update({POINTS_BASIS: points_basis, field: input_equivalent})
            if case:
                verify_case_scope(case, share, points_basis)
            if receipt:
                from .main_order_waiver_receipt import _verify_pending

                _verify_pending(order, case, approval.request_body, receipt.response, partial=False)
        else:
            approval_basis['pending_income'] = share.provider_income
            pending_before = (_partial_pending_at_payment(order, share, payment) if partial else
                              convert_coin_units(share.provider_income, LEGACY_COIN_UNITS, units))
        if history:
            pending_before -= history.deducted_pending
        basis = [{'assignment_id': share.pk, 'pending_income': pending_before,
                  'original_share_order_units': points_basis['equivalent_units'] if points else share.settlement_base}]
    allocation = paid_coin_refund_burden(coin_units=requested, original_price_weights={
        row['assignment_id']: row['original_share_order_units'] for row in basis})
    shop, seats = _plan_funding(shares, recipients, basis, allocation, units, clock)
    keys = ('pending_deduction', 'wallet_deduction', 'deposit_deduction')
    totals = {key: sum(row[key] for row in seats) for key in keys}
    shortfall = sum(row['shortfall'] for row in seats)
    shop_increase = totals['wallet_deduction'] + shortfall + (history.recovered if history else 0)
    if buyer.balance + returned > coin_amount_limit(units) or (
            returned == remaining and shop and shop.balance + shop_increase > coin_amount_limit(units)):
        raise ValidationError('入账金额超过钱包余额上限')

    approval_basis.update(payment_id=payment.pk, order_amount=order.amount)
    if history and history.prior_execution_id:
        approval_basis[PRIOR_NEGOTIATION] = history.prior_execution_id
    if points_partial:
        approval_basis['refund_order_units'] = requested
    actor = current_waiver_staff(actor, request.legacy_user)
    if not receipt:
        if not claim_idempotency_key(account=actor, request_id=request_id, scope=SCOPE):
            raise WaiverConflict('此操作编号已用于其他请求')
        receipt = IdempotencyKey.objects.get(account=actor, request_id=request_id)
        receipt.request_fingerprint = fingerprint
        if not case:
            case = AfterSale.objects.create(order=order, account_id=order.customer_account_id, reason=reason,
                                            client_request_id=request_id)
            case.created_at = clock.at
            append_history(case)
            case.save(update_fields=['created_at', 'history'])
        elif case.status == 'PARTIALLY_REFUNDED':
            case.created_at, case.client_request_id = clock.at, request_id
            case.status, case.reason = 'OPEN', reason
            case.resolution, case.operator, case.resolved_at = '', None, None
            append_history(case)
            case.save(update_fields=['created_at', 'client_request_id', 'status', 'reason',
                                     'resolution', 'operator', 'resolved_at', 'history'])
        terms = {'case_id': case.pk, 'case_opened_at': case.created_at.isoformat(),
            **approval_basis, 'reason': reason, 'request_id': request_id,
            'fingerprint': fingerprint, 'approved_at': clock.at.isoformat(),
            'actor_cycle': actor.business_cycle,
            'approved_amount': refund_amount, 'approved_coin_units_per_coin': input_units}
        if partial:
            terms.update(refund_order_units=requested, case_request_id=case.client_request_id)
        approval = AdminAuditLog.objects.create(operator=request.legacy_user, operator_account=actor,
            operator_name=(actor.nickname or actor.username)[:150], path=request.path, method='POST',
            resource=AUDIT_RESOURCE, object_id=str(order.pk), status_code=200,
            request_body=terms)
    elif any(approval.request_body.get(key) != value for key, value in approval_basis.items()):
        raise WaiverConflict('原付款或陪玩待结收益已变化，请核对免单审批')
    elif partial and approval.request_body.get('refund_order_units') != requested:
        raise WaiverConflict('原审批免单金额待核对')

    plan = {'approval_id': approval.pk, 'case_id': case.pk, 'payment_id': payment.pk,
            'refund_amount': returned, 'coin_units_per_coin': units, **totals,
            'rounding_to_store': convert_coin_units(allocation.rounding_to_store_units, LEGACY_COIN_UNITS, units)}
    if dual:
        plan['providers'] = seats
    else:
        plan.update(provider_account_id=share.provider_account_id, provider_cycle=share.provider_business_cycle)
    if partial or points_partial:
        plan.update(pending_before=pending_before, pending_remaining=pending_before - totals['pending_deduction'],
                    remaining_refundable=remaining - returned)
    if history and history.prior_execution_id:
        plan[PRIOR_NEGOTIATION] = history.prior_execution_id
    if points:
        plan[POINTS_BASIS] = points_basis
        plan[field] = convert_coin_units(equivalent, LEGACY_COIN_UNITS, units)
    if shortfall:
        result = {**plan, 'status': 'PENDING_FUNDS', 'shortfall': shortfall}
    else:
        marker = POINTS_PROOF if points else DUAL_PROOF if dual else PARTIAL_PROOF if partial else PROOF
        refund = OrderRefund.objects.create(order=order, amount=requested, reason=reason,
            operator=request.legacy_user, operator_account=actor, created_at=clock.at,
            client_request_id=request_id, request_fingerprint=fingerprint,
            benefit_effects={'source': SOURCE, marker: plan})
        _post(order, case, refund, payment, plan, buyer, recipients, shop, clock, actor, request.legacy_user,
              history=history)
        result = {**plan, 'status': 'POSTED', 'refund_id': refund.pk}
    receipt.response = result
    receipt.save(update_fields=['response', 'request_fingerprint'])
    request._request._business_audit_recorded = True
    return {key: value for key, value in result.items() if key != PRIOR_NEGOTIATION}
