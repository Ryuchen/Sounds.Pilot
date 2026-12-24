"""Precision and source proof for ordinary explicit wallet funding."""
from django.conf import settings
from rest_framework.exceptions import ValidationError

from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


def uses_precise_funding(order):
    terms = order.funding_terms
    return isinstance(terms, dict) and terms.get('coin_units_per_coin') == COIN_HUNDREDTHS


def needs_precise_source_proof(order, payment):
    return uses_precise_funding(order) or (payment.coin_units_per_coin == COIN_HUNDREDTHS and (
        order.funding_terms is not None or order.funding_allocations.exists()))


def provider_entitlement(data, *, payer, profiles=None):
    """Return the selected whole service's exact earnings when supported."""
    from orders.points_checkout import ordinary_settlement_enabled
    from orders.purchase_benefits import is_experience
    from orders.settlement import compute_provider_income
    from wallet.models import Wallet

    spec = data['commission_spec']
    if profiles is None:
        profiles = data['provider_profiles']
    if spec.get('commission_type') == 'FIXED':
        from orders.fixed_wallet_commission import entitlement
        return entitlement(data, payer, profiles) if ordinary_settlement_enabled() else None
    amount = data['amount']
    if (payer.account_type == 'BOSS' and ordinary_settlement_enabled()
            and data.get('discount_selection_token') and 0 < amount < data['original_amount']):
        from orders.precise_discount import checkout_entitlement
        from orders.settlement import SettlementError

        try:
            return checkout_entitlement(data, profiles)
        except SettlementError:
            return None
    if (payer.account_type != 'BOSS' or not ordinary_settlement_enabled()
            or getattr(settings, 'ORDER_SETTLEMENT_MODE', None) != 'REPORT_APPROVAL'
            or not data.get('provider') or data['required_provider_count'] != 1 or len(profiles) != 1
            or profiles[0].deposit_mode != 'CASH' or profiles[0].deposit_paid < profiles[0].effective_deposit_required
            or is_experience(data['service']) or amount <= 0 or amount != data['original_amount']
            or any(data.get(field) for field in ('user_coupon', 'promotion', 'inviter', 'inviter_account',
                'inviter_commission_rate', 'personal_game_snapshots', 'commission_allocation_pending'))
            or spec.get('commission_type', 'PERCENT') != 'PERCENT'):
        return None
    recipients = Wallet.objects.filter(is_active=True, coin_units_per_coin=COIN_HUNDREDTHS)
    if (not recipients.filter(account_id=profiles[0].account_id, user_id=profiles[0].user_id).exists()
            or not recipients.filter(account__isnull=True, user__username=settings.PLATFORM_SYSTEM_USERNAME).exists()):
        return None
    return compute_provider_income(convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS),
                                   commission_rate=spec['commission_rate'])


def source_facts(order, *, lock=False):
    from .funding_wallet import validate_order_funding_sources

    query = order.funding_allocations.select_related('lot').order_by('pk')
    rows = list(query.select_for_update() if lock else query)
    validate_order_funding_sources(order, rows)
    if not rows or order.point_allocations.exists() or hasattr(order, 'default_points_snapshot'):
        raise ValidationError('百分位订单付款来源记录待核对')
    return rows


def fingerprint_rows(rows):
    return [[row.pk, row.lot_id, row.kind, row.amount] for row in rows]


def original_paid_rows(order, payment, *, lock=False):
    """Verify the original payment and allocations regardless of later refunds."""
    from orders.models import OrderPlatformSubsidy, OrderPointsFundingAllocation
    from wallet.models import Transaction

    from orders.precise_discount_funding import uses_precise_allocations
    from orders.staff_grab_funding import marked, verify_payment_route, verify_sources_match_confirmation

    terms = order.funding_terms
    staff_grab = marked(order)
    if (not uses_precise_funding(order) or terms.get('payment_id') != payment.pk
            or (not staff_grab and terms.get('deposit_mode') != 'CASH') or order.customer_account.account_type != 'BOSS'
            or payment.order_id != order.pk or payment.coin_units_per_coin != COIN_HUNDREDTHS
            or payment.tx_type != Transaction.TxType.PAY or payment.status != Transaction.Status.SUCCESS
            or payment.wallet.account_id != order.customer_account_id or payment.wallet.user_id != order.customer_id
            or payment.amount != -convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or payment.balance_after != payment.balance_before + payment.amount or payment.reversal_of_id
            or payment.reversals.exists()
            or (OrderPointsFundingAllocation.objects.filter(service_order=order).exists() and not uses_precise_allocations(order))
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or order.transactions.filter(tx_type=Transaction.TxType.PAY).exclude(pk=payment.pk).exists()):
        raise ValidationError('百分位订单原付款或资金单位待核对')
    rows = source_facts(order, lock=lock)
    if fingerprint_rows(rows) != terms.get('sources') or sum(row.amount for row in rows) != -payment.amount:
        raise ValidationError('百分位原付款来源待核对')
    if staff_grab:
        verify_payment_route(order, payment)
        verify_sources_match_confirmation(order, rows)
    return rows


def verified_source_rows(order, payment, *, lock=False, fully_refunded=False):
    rows = original_paid_rows(order, payment, lock=lock)
    if any(row.refunded_amount != (row.amount if fully_refunded else 0) for row in rows):
        raise ValidationError('百分位原付款来源或已退金额待核对')
    return rows


def verify_sources(order, payment, *, lock=False, fully_refunded=False):
    rows = verified_source_rows(order, payment, lock=lock, fully_refunded=fully_refunded)
    return {kind: sum(row.amount for row in rows if row.kind == kind) for kind in ('PREPAID', 'GIFT', 'COMPENSATION')}


def verify_principal_for_negotiation(order, payment, *, returned=0, lock=False, allow_mixed=False,
                                     allow_nonprincipal_return=False):
    """Check the paid receipt and the exact FIFO prefix already restored."""
    from .funding_plan import FundingPlanError, RefundablePart, plan_refund
    rows = original_paid_rows(order, payment, lock=lock)
    if not allow_mixed and any(row.kind != 'PREPAID' for row in rows):
        raise ValidationError('当前百分位选择式协商只支持原付款全部来自本金')
    if any(row.lot.coin_units_per_coin != COIN_HUNDREDTHS for row in rows):
        raise ValidationError('已实扣的原本金批次记账单位待核对')
    if not allow_nonprincipal_return and returned > sum(row.amount for row in rows if row.kind == 'PREPAID'):
        raise ValidationError('百分位协商实退金额超过原本金')
    try:
        expected = plan_refund([RefundablePart(row.pk, row.kind, row.amount) for row in rows],
                               returned, units=COIN_HUNDREDTHS)
    except FundingPlanError as exc:
        raise ValidationError('百分位本金已退金额待核对') from exc
    if any(row.refunded_amount != expected[row.pk] for row in rows):
        raise ValidationError('百分位原本金的逐批退回顺序或金额待核对')
    return rows
