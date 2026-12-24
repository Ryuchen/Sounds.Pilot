"""Original price, consumed benefit and precise principal for a discounted service."""
from django.conf import settings
from django.core import signing
from rest_framework.exceptions import ValidationError

from engagement.default_funding_refunds import has_precise_payment, verified_sources, verify_default_principal_posting
from engagement.selected_funding_precision import fingerprint_rows, verified_source_rows, verify_principal_for_negotiation
from stores.context import current_store
from wallet.deposit_amounts import precise_cash_deposit_ready
from wallet.models import Transaction, Wallet, get_platform_wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.services import WalletAddressingError, get_wallet

from .discount_selection import SALT as OPTION_SALT
from .points_coupon_payment import capture as capture_coupon, refund_effects, verify_facts as verify_coupon
from .purchase_benefits import is_experience
from .settlement import SettlementError, compute_provider_income


SALT = 'orders.precise-discount.v1'
PRICE_FIELDS = ('original_amount', 'boss_discount', 'promo_discount', 'coupon_discount', 'amount')


def _available_cash(order, sources):
    # Default and explicit source snapshots both end with the kind and amount.
    from .compensation import collected
    compensation = sum(row[-1] for row in sources if row[-2] == 'COMPENSATION')
    return (sum(row[-1] for row in sources if row[-2] == 'PREPAID')
            + collected(order, compensation, units=COIN_HUNDREDTHS))


def requires_proof(order, plan, *, funds=None):
    if plan and plan.discount_terms is not None:
        return True
    if (not 0 < order.amount < order.original_amount or order.is_gift_snapshot or order.experience_kind
            or order.source_order_id or hasattr(order, 'points_redemption') or hasattr(order, 'platform_subsidy')):
        return False
    if (plan and plan.vip_discount_terms is not None and order.funding_terms is None
            and order.boss_discount and not (order.promo_discount or order.coupon_discount or order.promotion_id)):
        return False
    return (bool(plan and plan.coin_units_per_coin == COIN_HUNDREDTHS)
            or has_precise_payment(order, funds))


def checkout_entitlement(data, profiles):
    service, original = data['service'], data['original_amount']
    spec = data['commission_spec']
    if (getattr(settings, 'ORDER_SETTLEMENT_MODE', None) != 'REPORT_APPROVAL'
            or data['required_provider_count'] != 1 or len(profiles) != 1 or not data.get('provider')
            or is_experience(service) or data.get('is_gift_snapshot')
            or not data.get('discount_selection_token') or not 0 < data['amount'] < original
            or any(data.get(field) for field in ('inviter', 'inviter_account', 'inviter_commission_rate',
                                                'personal_game_snapshots', 'commission_allocation_pending'))
            or spec.get('commission_type', 'PERCENT') != 'PERCENT'):
        raise SettlementError('当前百分位优惠付款须核对指定陪玩和原优惠报价')
    profile = profiles[0]
    if not precise_cash_deposit_ready(profile):
        raise SettlementError('百分位优惠付款的陪玩现金押金待核对')
    wallets = Wallet.objects.filter(is_active=True, coin_units_per_coin=COIN_HUNDREDTHS)
    if (not wallets.filter(account_id=profile.account_id, user_id=profile.user_id).exists()
            or not wallets.filter(account__isnull=True, user__username=settings.PLATFORM_SYSTEM_USERNAME).exists()):
        raise SettlementError('百分位优惠付款的收款钱包待核对')
    base = convert_coin_units(original, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    return compute_provider_income(base, commission_rate=spec['commission_rate'])


def verify_commission(data, service, profile, promotion):
    from .commission import resolve
    from .pricing import PricingError, club_provider_specs

    try:
        plan = resolve(service, data['amount'], profile=profile, promotion=promotion)
        specs = club_provider_specs(service, [profile], data['amount'])
    except PricingError as exc:
        raise SettlementError(str(exc)) from exc
    rate = specs[0]['commission_rate'] if specs else plan['commission_rate']
    if (plan['commission_type'] != 'PERCENT' or rate != data['commission_spec']['commission_rate']
            or plan['commission_source'] != data['commission_snapshot']['commission_source']):
        raise SettlementError('抽成规则已变化，请刷新后重新确认')


def _facts(order, payment, assignment, token, coupon_facts, *, returned=0, full=False, released_at=None,
           allow_nonprincipal_return=False):
    from .models import OrderStatusLog

    if not isinstance(token, str):
        raise SettlementError('原优惠报价签名待核对')
    try:
        quote = signing.loads(token, salt=OPTION_SALT)
    except signing.BadSignature as exc:
        raise SettlementError('原优惠报价签名待核对') from exc
    store = current_store()
    option = quote.get('option', {}) if isinstance(quote, dict) else {}
    if (not store or not isinstance(quote, dict) or not isinstance(option, dict)
            or order._state.db != store.database_alias
            or (quote.get('version'), quote.get('store'), quote.get('account'), quote.get('business_cycle'),
                quote.get('service'), quote.get('units'), quote.get('reservation_minutes'))
               != (1, store.slug, order.customer_account_id, order.business_cycle, order.service_id, order.game_rounds, None)
            or tuple(option.get(field) for field in PRICE_FIELDS) != tuple(getattr(order, field) for field in PRICE_FIELDS)
            or option.get('promotion_id') != order.promotion_id
            or option.get('coupon_id') != (coupon_facts['user_coupon_id'] if coupon_facts else None)
            or payment.order_id != order.pk or payment.coin_units_per_coin != COIN_HUNDREDTHS
            or payment.tx_type != Transaction.TxType.PAY or payment.status != Transaction.Status.SUCCESS
            or (payment.wallet.account_id, payment.wallet.user_id) != (order.customer_account_id, order.customer_id)
            or payment.amount != -convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            or payment.balance_after != payment.balance_before + payment.amount
            or payment.reversal_of_id or payment.reversals.exists()
            or order.original_amount != order.game_rounds * order.unit_price_snapshot
            or not 0 < order.amount < order.original_amount
            or order.original_amount - order.boss_discount - order.promo_discount - order.coupon_discount != order.amount
            or order.required_provider_count != 1 or assignment.order_id != order.pk
            or assignment.commission_type != 'PERCENT' or assignment.released_at != released_at
            or (order.provider_id, order.provider_account_id) != (assignment.provider_id, assignment.provider_account_id)
            or not order.status_logs.filter(action=OrderStatusLog.Action.ASSIGN, from_status=order.Status.PENDING,
                    to_status=order.Status.GRABBED, operator_account_id=order.customer_account_id,
                    reason='老板指定陪玩').exists()):
        raise SettlementError('百分位优惠订单的原价格或原陪玩待核对')
    try:
        if order.funding_terms is not None:
            if full:
                rows = verified_source_rows(order, payment, fully_refunded=True)
                if any(row.lot.coin_units_per_coin != COIN_HUNDREDTHS for row in rows):
                    raise ValidationError('百分位原付款批次单位待核对')
            else:
                rows = verify_principal_for_negotiation(order, payment, returned=returned, allow_mixed=True,
                                                        allow_nonprincipal_return=allow_nonprincipal_return)
            original_sources = fingerprint_rows(rows)
        else:
            snapshot = verify_default_principal_posting(order, payment.wallet)
            sources = verified_sources(order, snapshot, lock=False)
            if snapshot.coin_units_per_coin != COIN_HUNDREDTHS or any(row.kind != 'PREPAID' for row in sources):
                raise ValidationError('原付款须全部来自本金')
            remaining = returned
            for row in sources:
                expected = min(row.amount, remaining)
                if row.refunded_amount != expected:
                    raise ValidationError('原本金的逐批退回顺序或金额待核对')
                remaining -= expected
            if remaining:
                raise ValidationError('实际退回超过原本金')
            original_sources = [[row.pk, row.allocation_id, row.allocation.lot_id, row.kind, row.amount]
                                for row in sources]
    except ValidationError as exc:
        raise SettlementError('百分位优惠订单的原本金待核对') from exc
    base = convert_coin_units(order.original_amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    income = compute_provider_income(base, commission_rate=assignment.commission_rate)
    from .precise_discount_funding import PRESTART_RELEASE_KEY, SHORTFALL_KEY, prestart_release_version, required_amount
    shortfall = required_amount(order, max(income - _available_cash(order, original_sources), 0))
    release_version = prestart_release_version(order)
    return {'version': 1, 'store': store.slug, 'payment_id': payment.pk, 'buyer_account_id': order.customer_account_id,
            'buyer_cycle': order.business_cycle, 'quote': token, 'coupon': coupon_facts, 'assignment_id': assignment.pk,
            'sources': original_sources,
            'provider_account_id': assignment.provider_account_id, 'provider_cycle': assignment.provider_business_cycle,
            'commission_source': order.commission_source, 'commission_rate': assignment.commission_rate,
            'original_coin_hundredths': base, 'provider_coin_hundredths': income, 'paid_coin_hundredths': -payment.amount,
            **({SHORTFALL_KEY: shortfall} if shortfall else {}),
            **({PRESTART_RELEASE_KEY: release_version} if release_version else {})}


def capture_terms(order, payment, assignment, token, coupon):
    try:
        coupon_facts = capture_coupon(order, coupon)
    except ValidationError as exc:
        raise SettlementError('百分位优惠订单的原核销待核对') from exc
    facts = _facts(order, payment, assignment, token, coupon_facts)
    try:
        recipient = get_wallet(account_id=assignment.provider_account_id, user_id=assignment.provider_id,
                               for_update=True, create=False, bind_missing=False)
        shop = get_platform_wallet(for_update=True)
    except WalletAddressingError as exc:
        raise SettlementError('百分位优惠订单的收款钱包待核对') from exc
    income = facts['provider_coin_hundredths']
    if any(not wallet or not wallet.is_active or wallet.coin_units_per_coin != COIN_HUNDREDTHS
           or wallet.balance + credit > coin_amount_limit(COIN_HUNDREDTHS)
           for wallet, credit in ((recipient, income), (shop, max(_available_cash(order, facts['sources']) - income, 0)))):
        raise SettlementError('百分位优惠订单的收款钱包金额或单位待核对')
    return {**facts, 'signature': signing.dumps(facts, salt=SALT, compress=True)}


def verify_terms(order, plan, assignments, *, refund=None, lock_coupon=False, allow_nonprincipal_return=False):
    saved = plan.discount_terms if plan else None
    if len(assignments) != 1 or not isinstance(saved, dict) or not isinstance(saved.get('signature'), str):
        raise SettlementError('百分位优惠订单的原分账待核对')
    full = refund is not None and refund.amount == order.amount
    coupon = saved.get('coupon')
    try:
        signed = signing.loads(saved['signature'], salt=SALT)
        verify_coupon(order, coupon, refund=refund if full else None, lock=lock_coupon)
    except (signing.BadSignature, ValidationError) as exc:
        raise SettlementError('百分位优惠订单的原分账或核销待核对') from exc
    if (refund is not None and not full and (not isinstance(refund.benefit_effects, dict)
            or refund.benefit_effects.get('order_coupon_results') != coupon_outcome(coupon, full=False))):
        raise SettlementError('百分位优惠订单的原券部分退款凭证待核对')
    returned = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS) if refund else 0
    execution = getattr(refund, 'negotiation_execution', None) if refund else None
    released_at = (execution.accepted_at if execution and execution.termination_processed_at
                   and execution.completed_by_negotiation else None)
    facts = _facts(order, plan.payment, assignments[0], saved.get('quote'), coupon,
                   returned=returned, full=full, released_at=released_at,
                   allow_nonprincipal_return=allow_nonprincipal_return)
    if (signed != facts or saved != {**facts, 'signature': saved['signature']}
            or plan.shop_income != max(_available_cash(order, facts['sources']) - facts['provider_coin_hundredths'], 0)):
        raise SettlementError('百分位优惠订单的原分账或核销待核对')
    return facts


def coupon_outcome(coupon, *, full):
    rows = refund_effects(coupon)
    if rows and not full:
        rows[0]['outcome'] = 'NOT_RETURNED'
    return rows


def verify_prestart_return(order, refund):
    credit = prestart_return_credit(order, refund)
    if credit:
        from .precise_discount_funding import recorded
        if recorded(order):
            from .precise_discount_funding_release import verify_complete_release
            verify_complete_release(order, refund)
    return credit


def prestart_return_credit(order, refund):
    """Check the wallet, source and coupon refund facts without reading receipt usage."""
    plan = getattr(order, 'precise_settlement', None)
    if not requires_proof(order, plan):
        return
    credit = refund.customer_transaction
    if (not plan or not credit or plan.order_id != order.pk or refund.order_id != order.pk or refund.amount != order.amount
            or refund.recovered_amount or credit.order_id != order.pk
            or order.status != order.Status.CANCELLED or order.payment_status != order.PaymentStatus.REFUNDED
            or plan.finalized_at or plan.shares.filter(posted_at__isnull=False).exists()
            or order.in_service_at or order.settled_at or credit.wallet_id != plan.payment.wallet_id
            or order.status_logs.filter(action='START').exists() or order.work_stints.filter(started_at__isnull=False).exists()
            or credit.amount != -plan.payment.amount or credit.coin_units_per_coin != COIN_HUNDREDTHS
            or credit.tx_type != Transaction.TxType.REFUND or credit.status != Transaction.Status.SUCCESS
            or credit.balance_after != credit.balance_before + credit.amount
            or credit.reversal_of_id or credit.reversals.exists()
            or (credit.operator_id, credit.operator_account_id) != (refund.operator_id, refund.operator_account_id)
            or not order.refunded_at or not plan.payment.created_at <= refund.created_at <= credit.created_at <= order.refunded_at
            or list(order.refund_records.values_list('pk', flat=True)) != [refund.pk]
            or set(order.transactions.filter(status=Transaction.Status.SUCCESS).values_list('pk', flat=True))
                != {plan.payment_id, credit.pk}):
        raise SettlementError('百分位优惠订单的原全额返款待核对')
    verify_terms(order, plan, list(order.providers.order_by('pk')), refund=refund)
    if order.funding_terms is not None:
        from .legacy_funding_refunds import verify_posted

        if verify_posted(refund).pk != credit.pk:
            raise SettlementError('百分位优惠订单的原资金或返款待核对')
    return credit
