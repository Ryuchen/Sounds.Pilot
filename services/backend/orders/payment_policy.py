"""Payment-time rules for the isolated precise-service rollout."""
import os

from django.conf import settings
from django.core import signing
from django.db import connections

from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .payment_calculation import Policy, Share, calculate
from .settlement import SettlementError

SALT = 'orders.precise-payment.v1'


def sandbox_enabled():
    store = current_store()
    if (os.environ.get('DJANGO_SETTINGS_MODULE') != 'config.test_settings'
            or settings.SETTINGS_MODULE not in (None, 'config.test_settings')
            or not store or not store.is_active
            or (settings.ISOLATED_CONTROL_PLANE and store.database_alias == 'default')):
        return False
    connection = connections[store.database_alias]
    if connection.vendor == 'mysql':
        from common.mysql_test_domain import is_isolated_mysql_test_db
        return is_isolated_mysql_test_db(connection.settings_dict)
    return connection.vendor == 'sqlite' and connection.is_in_memory_db()


def _require_sandbox(order):
    store = current_store()
    if (not sandbox_enabled() or order._state.db != store.database_alias
            or not connections[store.database_alias].in_atomic_block):
        raise SettlementError('本次仅允许在授权的门店测试库内切换')


def configured():
    store = current_store()
    if sandbox_enabled():
        from .payment_rules import current
        published = current()
        if published:
            return published.policy, published.policy['version']
    if not store:
        return None, None
    return (getattr(settings, 'ORDER_PAYMENT_POLICIES', {}).get(store.slug),
            getattr(settings, 'ORDER_PAYMENT_WRITERS', {}).get(store.slug))


def _identity(order, payment):
    store = current_store()
    if not store or order._state.db != store.database_alias or payment._state.db != order._state.db or payment.order_id != order.pk:
        raise SettlementError('原付款门店不一致')
    return [store.slug, order.pk, order.order_no, order.customer_account_id,
            order.original_amount, payment.pk, payment.tx_no, payment.amount, payment.coin_units_per_coin]


def freeze(order, payment, *, shares=None, discount=False, vip_terms=None):
    config, active = configured()
    if config is None:
        return None
    _require_sandbox(order)
    try:
        policy = Policy.parse(config)
        use_refund = active == policy.version and policy.refund_compensation_bps is not None
        if shares is not None and not discount and not use_refund:
            return None
        frozen = dict(identity=_identity(order, payment), policy=config)
        if use_refund and shares:
            if vip_terms:
                frozen['vip_original'] = vip_terms['original_coin_hundredths']
            frozen['seats'] = sorted([s.assignment_id, s.provider_account_id, s.provider_business_cycle,
                s.settlement_base, s.commission_type, s.commission_rate, s.commission_fixed, s.provider_income]
                for s in shares)
        return signing.dumps(frozen, salt=SALT)
    except (ValueError, TypeError) as exc:
        raise SettlementError('本店资金配置无效') from exc


def frozen_policy(order, plan):
    try:
        data = signing.loads(plan.calculation_snapshot, salt=SALT)
        if data['identity'] != _identity(order, plan.payment):
            raise ValueError
        return Policy.parse(data['policy'])
    except (signing.BadSignature, ValueError, TypeError, KeyError) as exc:
        raise SettlementError('原付款资金版本待核对') from exc


def native_refund(order, plan, amount, scope, *, previous=None):
    """Rebuild the signed seat inputs. Live menu rates never reprice a payment."""
    from rest_framework.exceptions import ValidationError
    from .payment_calculation import seat_refunds

    if not plan.calculation_snapshot:
        return None
    try:
        _require_sandbox(order)
        policy = frozen_policy(order, plan)
        saved = signing.loads(plan.calculation_snapshot, salt=SALT)
        if 'seats' not in saved:
            return None
        rows = list(plan.shares.order_by('assignment_id'))
        if (plan.coin_units_per_coin != COIN_HUNDREDTHS
                or saved['seats'] != [[s.assignment_id, s.provider_account_id, s.provider_business_cycle,
                    s.settlement_base, s.commission_type, s.commission_rate, s.commission_fixed, s.provider_income]
                    for s in rows]):
            raise SettlementError('原付款责任席位或分成已变化')
        vip_original = (plan.vip_discount_terms or {}).get('original_coin_hundredths')
        if saved.get('vip_original') != vip_original or (vip_original is not None and len(rows) != 1):
            raise SettlementError('会员折扣原价凭证不符')
        shares = [Share(s.provider_account_id, vip_original if vip_original is not None else s.settlement_base, s.commission_type,
                        s.commission_fixed if s.commission_type == 'FIXED' else s.commission_rate) for s in rows]
        if any(s.income() != row.provider_income for s, row in zip(shares, rows)):
            raise SettlementError('原收益与抽成规则不符')
        rounds = [(amount, scope)]
        if previous:
            rounds.insert(0, (convert_coin_units(previous.refund.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS),
                              previous.proposal.affected_accounts))
        parts = seat_refunds(shares, plan.paid_amount, policy.refund_compensation_bps, rounds)
        shop = sum(r['shop_return'] for part in parts for r in part)
        if shop > plan.shop_income:
            raise SettlementError('原门店分账不足，须核对补资')
        return dict(version=policy.version, seats=parts[-1], shop_return=sum(r['shop_return'] for r in parts[-1]),
                    shop_remaining=plan.shop_income - shop)
    except (ValueError, TypeError, SettlementError) as exc:
        raise ValidationError(str(exc)) from exc


def isolated_split(order, plan, shares):
    """Only substitute verified amounts in the existing locked writer, never post a second time."""
    store = current_store()
    version = getattr(settings, 'ORDER_PAYMENT_WRITERS', {}).get(store.slug) if store else None
    if not version or not plan.calculation_snapshot:
        return None
    if (len(shares) != 1 or plan.coin_units_per_coin != COIN_HUNDREDTHS or not plan.discount_terms
            or order.inviter_account_id or order.inviter_id or order.inviter_commission
            or order.source_order_id or order.refund_records.exists() or order.prestart_handoffs.exists()):
        return None
    row, = shares.values()
    if (row.version or row.commission_type != 'PERCENT' or row.provider_account_id != order.provider_account_id
            or row.posted_at or row.transfer_event_id or row.handoff_id):
        return None
    _require_sandbox(order)
    policy = frozen_policy(order, plan)
    if version != policy.version:
        return None
    from .platform_service_fee import RATE_BPS

    if (policy.referral_bps or len(policy.fees) != 1 or policy.fees[0].basis != 'PLATFORM'
            or policy.fees[0].rate_bps != RATE_BPS or not settings.ORDER_PLATFORM_SERVICE_FEE_ENABLED):
        return None
    sources = order.funding_allocations.all()
    if not sources.exists() or sources.exclude(kind='PREPAID', refunded_amount=0).exists():
        return None
    original = convert_coin_units(order.original_amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    principal = sum(row.amount for row in sources)
    try:
        result = calculate(policy, original=original, sources=dict(PREPAID=principal, GIFT=0, COMPENSATION=0),
                           shares=[Share(row.provider_account_id, original, row.commission_type, row.commission_rate)])
    except ValueError as exc:
        raise SettlementError('付款配置无法精确复算') from exc
    if result['funding_required']:
        return None
    income = result['gross_by_account'][row.provider_account_id]
    shop = result['shop_posting']
    if (principal != plan.paid_amount or principal != -plan.payment.amount or row.settlement_base != original
            or (income, shop) != (row.current_income, plan.shop_income) or income + shop != principal):
        raise SettlementError('新旧分账不一致，暂停切换')
    return result
