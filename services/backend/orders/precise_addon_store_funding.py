"""Original cash gap for mixed add-on payments on an ordinary service."""
from django.core import signing
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from stores.context import current_store
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import OrderAddonPayment
from .settlement import SettlementError, compute_provider_income


TERMS = 'precise_mixed_addon_store_funding'
PRINCIPAL_SOURCES = 'precise_principal_sources'
SALT = 'orders.precise-mixed-addon-store-funding.v1'
PAYMENT_SCOPE = Q(benefit_terms__has_key=TERMS) | (
    Q(funding_required__gt=0)
    & (Q(intent__confirmation_coin_units_per_coin=COIN_HUNDREDTHS)
       | Q(buyer_transaction__coin_units_per_coin=COIN_HUNDREDTHS))
    & (Q(intent__gift__gt=0) | Q(intent__compensation__gt=0)))


def recorded_payment(order):
    return recorded_payments(order).first()


def recorded_payments(order):
    return OrderAddonPayment.objects.filter(PAYMENT_SCOPE, intent__order=order)


def has_funding_terms(payment):
    return isinstance(payment.benefit_terms, dict) and TERMS in payment.benefit_terms


def principal_group_payment(payment):
    from .precise_addon import _principal_intent

    return (isinstance(payment.benefit_terms, dict) and PRINCIPAL_SOURCES in payment.benefit_terms
            and _principal_intent(payment.intent))


def funded_principal_payment(payment):
    from .precise_addon import is_precise_team_payment

    return (principal_group_payment(payment) and not is_precise_team_payment(payment)
            and recorded_payments(payment.intent.order).exists())


def funded_refund_payment(payment):
    return has_funding_terms(payment) or funded_principal_payment(payment)


def funding_group(order, *, payments=None, before=None):
    if payments is None:
        query = OrderAddonPayment.objects.filter(intent__order=order)
        if before is not None:
            from .addon_payment import addon_payment_period

            query = query.filter(addon_payment_period(end=before))
        payments = list(query.select_related('intent__segment__attribution', 'buyer_transaction__wallet').order_by('pk'))
    if ((before is None and not any(has_funding_terms(row) for row in payments))
            or any(not has_funding_terms(row) and not principal_group_payment(row) for row in payments)
            or len({(row.intent.provider_id, row.intent.segment_id) for row in payments}) > 1):
        raise ValidationError('整单的混合加购原付款范围待核对')
    return payments


def group_share(payment):
    """Read the original funding contribution after verifying the debit and its sources."""
    from .precise_addon import _hundredths, original_principal_split

    if funding := verify(payment):
        return funding
    if not principal_group_payment(payment):
        raise ValidationError('混合加购缺少纯本金原付款凭证')
    split = original_principal_split(payment)
    return {'principal': _hundredths(payment.principal),
            'income': split['provider_income'] if split else _hundredths(payment.provider_income)}


def quote(order, intent, plan, *, covered):
    from .precise_addon import _original_provider
    from .precise_discount_funding import SHORTFALL_KEY, recorded

    snapshot = intent.commission_snapshot
    rate = snapshot.get('rate') if isinstance(snapshot, dict) and snapshot.get('type') == 'PERCENT' else None
    if type(rate) is not int or not 0 <= rate <= 100 or not (intent.gift or intent.compensation):
        return None
    price, principal = (convert_coin_units(value, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
                        for value in (intent.amount, intent.principal))
    income = compute_provider_income(price, commission_rate=rate)
    if principal + covered >= income:
        return None
    discount_funded = recorded(order)
    if (order.source_order_id or order.inviter_id or order.inviter_account_id
            or (plan.discount_terms is not None and not discount_funded)
            or plan.vip_discount_terms is not None or plan.coin_units_per_coin != COIN_HUNDREDTHS
            or order.payment_status != order.PaymentStatus.PAID):
        raise SettlementError('混合加购补资须核对原主单付款')
    share = _original_provider(order, intent, plan, own_funding=True)
    if (share.version or share.handoff_id or share.transfer_event_id
            or (not discount_funded and plan.paid_amount != share.provider_income + plan.shop_income)):
        raise SettlementError('混合加购补资须核对原主单实际分账')
    terms = {'store': current_store().slug, 'order': order.pk, 'main_payment': plan.payment_id,
            'main_share': share.pk, 'main_income': share.provider_income, 'main_shop': plan.shop_income,
            'intent': intent.pk, 'segment': intent.segment_id, 'provider': intent.provider_id,
            'cycle': share.provider_business_cycle, 'price': price, 'principal': principal, 'income': income}
    if covered:
        terms['collected'] = covered
    if discount_funded:
        shortfall = order.funding_terms[SHORTFALL_KEY]
        if type(shortfall) is not int or shortfall <= 0 or plan.shop_income or shortfall >= share.provider_income:
            raise SettlementError('优惠主单的原补资缺口待核对')
        terms['main_shortfall'] = shortfall
    return terms


def _prior_funding_anchor(payment, terms):
    if 'main_shortfall' in terms:
        return (recorded_payments(payment.intent.order).filter(buyer_transaction_id__lt=payment.buyer_transaction_id)
                .select_related('intent__order', 'buyer_transaction__wallet').order_by('buyer_transaction_id').first())
    return None


def _facts(payment, terms, anchor):
    facts = {**terms, 'payment': payment.pk, 'debit': payment.buyer_transaction_id,
            'actor': payment.operator_id, 'paid_at': payment.paid_at.isoformat(),
            'sources': payment.benefit_terms['mixed_precise_sources']}
    if anchor:
        facts['main_funding_anchor'] = [anchor.pk, anchor.buyer_transaction_id, anchor.paid_at.isoformat()]
    return facts


def sign(payment, terms):
    return signing.dumps(_facts(payment, terms, _prior_funding_anchor(payment, terms)), salt=SALT)


def verify_main_payment(order, plan):
    from engagement.default_funding_refunds import verified_sources, verify_default_principal_posting
    from engagement.selected_funding_precision import uses_precise_funding, verify_sources as verify_selected_sources
    from .precise_discount_funding import recorded
    from .precise_settlement import _valid_credit

    payment = plan.payment
    if (plan.order_id != order.pk or plan.coin_units_per_coin != COIN_HUNDREDTHS
            or plan.paid_amount != convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or (payment.wallet.account_id, payment.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or not _valid_credit(payment, order_id=order.pk, amount=-plan.paid_amount,
                                 kind=Transaction.TxType.PAY, units=COIN_HUNDREDTHS)
            or order.transactions.filter(tx_type=Transaction.TxType.PAY).exclude(pk=payment.pk).exists()):
        raise SettlementError('混合加购的原主单付款待核对')
    if recorded(order):
        from .precise_discount import verify_terms

        verify_terms(order, plan, list(order.providers.order_by('pk')))
    elif uses_precise_funding(order):
        if verify_selected_sources(order, payment)['PREPAID'] != plan.paid_amount:
            raise SettlementError('混合加购的原主单本金来源待核对')
    else:
        snapshot = verify_default_principal_posting(order, payment.wallet)
        if any(row.kind != 'PREPAID' or row.refunded_amount
               or row.allocation.lot.coin_units_per_coin != COIN_HUNDREDTHS
               for row in verified_sources(order, snapshot, lock=False)):
            raise SettlementError('混合加购的原主单本金来源待核对')


def verify(payment):
    if not isinstance(payment.benefit_terms, dict):
        raise ValidationError('加购原付款凭证待核对')
    if TERMS not in payment.benefit_terms:
        return None
    from .addon_payment import verify_original_payment
    from .precise_settlement_models import OrderPreciseSettlement
    from .precise_discount_addon_funding import verify_purchase_funding

    order = payment.intent.order
    plan = OrderPreciseSettlement.objects.filter(order=order).first()
    try:
        from .compensation import collected
        covered = collected(order, payment.funding_amount(payment.intent.compensation),
                            payment=payment, units=COIN_HUNDREDTHS)
        terms = quote(order, payment.intent, plan, covered=covered) if plan else None
        signed = signing.loads(payment.benefit_terms[TERMS], salt=SALT)
        tx = payment.buyer_transaction
        anchor = _prior_funding_anchor(payment, terms) if terms else None
        if (not terms or signed != _facts(payment, terms, anchor) or tx.created_at != payment.paid_at
                or tx.wallet_id != plan.payment.wallet_id or tx.created_at < plan.payment.created_at):
            raise SettlementError('混合加购的原付款或分账与补资凭证不一致')
        verify_main_payment(order, plan)
        if anchor:
            if anchor.paid_at > payment.paid_at:
                raise SettlementError('优惠主单的首笔加购付款时点待核对')
            verify_original_payment(anchor)
        elif 'main_shortfall' in terms:
            verify_purchase_funding(order, paid_at=payment.paid_at)
    except (SettlementError, ValidationError, signing.BadSignature, KeyError, TypeError, ValueError) as exc:
        raise ValidationError('混合加购的原补资凭证待核对') from exc
    return terms


from .verify_memo import memoized_result as _memoized_result, obj_key as _obj_key  # noqa: E402

funded_principal_payment = _memoized_result(
    funded_principal_payment,
    lambda payment: (_obj_key(payment),),
)
