"""Service-points quote and receipt helpers for the bound checkout flow.

The caller must revalidate service, discounts, coupon and order eligibility,
hold the account and wallet locks, and create the order, source allocations
and successful wallet payment in the same tenant transaction. Any exception
must abort that entire transaction. Refund and settlement are handled by the
corresponding order-scoped services.
"""
from dataclasses import asdict

from django.conf import settings
from django.core import signing
from django.db import DatabaseError
from rest_framework.exceptions import ValidationError

from club_accounts.models import ClubAccount
from club_accounts.models import LegacyAccountMap
from engagement.models import MemberProfile, OrderFundingAllocation, PointLedger
from engagement.points_usage import FIELDS, current_usage, enabled as usage_enabled, assert_usage_allowed
from engagement.services import change_points
from stores.context import current_store
from stores.db import transaction
from wallet.models import SystemConfig, Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import Order, OrderPointsRedemption
from .points_redemption_config import CONFIG_KEY, current_rules, parse_rules
from .points_redemption_math import PointsRedemptionError, quote_points_redemption
from .purchase_benefits import is_experience
from common import db_schema

SALT = 'orders.service-points-receipt.v1'
PRICE_FIELDS = ('original_amount', 'boss_discount', 'promo_discount', 'coupon_discount')
MARKER = 'points_redemption_v1'
NATIVE_WALLET_MARKER = 'points_wallet_payment_v1'
NATIVE_SPLIT_MARKER = 'points_wallet_split_v1'


def native_provider_entitlement(data, account, payable):
    from .points_business_access import permits
    from .settlement import compute_provider_income

    spec = data['commission_spec']
    providers = data['provider_profiles']
    if (not permits(account=account, service=data['service'], phase='checkout', kind='service')
            or data['dispatch_mode'] != 'BOSS_SELECT' or data['dispatch_route'] != Order.DispatchRoute.PUBLIC
            or data['required_provider_count'] != 1 or len(providers) != 1
            or spec.get('commission_type') != 'PERCENT'
            or any(data.get(key) for key in ('gift_balance_amount',
                'compensation_balance_amount', 'inviter', 'inviter_account', 'inviter_commission_rate'))):
        raise ValidationError('当前百分位积分付款需指定一名陪玩，且只使用本金和积分')
    from users.models import EscortProfile
    from wallet.deposit_amounts import precise_cash_deposit_ready
    from wallet.models import RefundDepositDeficit
    profile = EscortProfile.objects.get(pk=providers[0].pk)
    if (profile.deposit_mode == 'CASH' and not precise_cash_deposit_ready(profile)
            or RefundDepositDeficit.objects.filter(profile=profile, remaining__gt=0).exists()):
        raise ValidationError('指定陪玩的现金押金或退款补差待核对')
    wallets = Wallet.objects.filter(is_active=True, coin_units_per_coin=COIN_HUNDREDTHS)
    if (not wallets.filter(account_id=profile.account_id, user_id=profile.user_id).exists()
            or not wallets.filter(account__isnull=True, user__username=settings.PLATFORM_SYSTEM_USERNAME).exists()):
        raise ValidationError('指定陪玩或门店的收款钱包待核对')
    basis = data['original_amount']
    raw_income = compute_provider_income(convert_coin_units(basis, LEGACY_COIN_UNITS, COIN_HUNDREDTHS),
                                         commission_rate=spec['commission_rate'])
    if raw_income > convert_coin_units(payable, LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
        raise ValidationError('当前实付本金不足以支付原价份额的陪玩收益')
    return raw_income


def uses_native_payment(order):
    terms = order.funding_terms
    return isinstance(terms, dict) and NATIVE_WALLET_MARKER in terms


def _native_split(order, receipt, assignment, *, original_segment=None):
    from .settlement import compute_provider_income

    if original_segment:
        recorded = (original_segment.attribution.order_id == order.pk and original_segment.started_at
                    and original_segment.released_at and assignment.released_at == original_segment.released_at
                    and (assignment.provider_account_id, assignment.provider_business_cycle) ==
                        (original_segment.provider_account_id, original_segment.provider_business_cycle))
    else:
        recorded = (not assignment.released_at and (assignment.provider_id, assignment.provider_account_id) ==
                    (order.provider_id, order.provider_account_id))
    if (assignment.order_id != order.pk or not recorded or not assignment.provider_business_cycle
            or assignment.commission_type != 'PERCENT' or assignment.commission_fixed
            or type(assignment.commission_rate) is not int or not 0 <= assignment.commission_rate <= 100
            or receipt.order_id != order.pk
            or receipt.deal_units != order.original_amount - order.boss_discount - order.promo_discount - order.coupon_discount
            or receipt.paid_units != order.amount or order.inviter_id or order.inviter_account_id):
        raise ValidationError('百分位积分分账的原价份额或抽成快照待核对')
    base = convert_coin_units(order.original_amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    deal = convert_coin_units(receipt.deal_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    paid = convert_coin_units(receipt.paid_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    provider = compute_provider_income(base, commission_rate=assignment.commission_rate)
    if paid < provider:
        raise ValidationError('百分位积分分账的实付本金不足')
    return {'coin_units_per_coin': COIN_HUNDREDTHS, 'redemption_id': receipt.pk, 'payment_id': receipt.payment_id,
            'assignment_id': assignment.pk, 'provider_id': assignment.provider_id,
            'provider_account_id': assignment.provider_account_id,
            'provider_cycle': assignment.provider_business_cycle, 'commission_rate': assignment.commission_rate,
            'original_share': base, 'deal': deal, 'points_discount': deal - paid, 'paid_principal': paid,
            'provider_income': provider, 'store_income': paid - provider}


def record_native_split(order, assignment, expected_provider, *, coupon=None):
    if (not transaction.get_connection().in_atomic_block or not uses_native_payment(order)
            or NATIVE_SPLIT_MARKER in order.funding_terms):
        raise ValidationError('百分位积分分账记录状态待核对')
    split = _native_split(order, order.points_redemption, assignment)
    if split['provider_income'] != expected_provider:
        raise ValidationError('积分付款的陪玩抽成已变化，请重新报价')
    order.funding_terms = {**order.funding_terms, NATIVE_SPLIT_MARKER: split}
    from .points_coupon_payment import MARKER as COUPON_MARKER, capture
    coupon_facts = capture(order, coupon)
    if coupon_facts:
        order.funding_terms[COUPON_MARKER] = coupon_facts
    order.save(update_fields=['funding_terms'])


def verify_native_split(order, receipt, assignment, legacy_income, *, original_segment=None):
    from .points_coupon_payment import verify as verify_coupon
    verify_coupon(order)
    split = _native_split(order, receipt, assignment, original_segment=original_segment)
    if NATIVE_SPLIT_MARKER not in order.funding_terms:
        if (receipt.deal_units != order.original_amount
                or split['provider_income'] != convert_coin_units(legacy_income, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)):
            raise ValidationError('百分位积分分账精确凭证缺失')
    elif order.funding_terms[NATIVE_SPLIT_MARKER] != split:
        raise ValidationError('百分位积分分账精确凭证不一致')
    return split


def native_payment_evidence(order, payment, sources):
    return {
        'coin_units_per_coin': COIN_HUNDREDTHS,
        'order_id': order.pk,
        'account_id': order.customer_account_id,
        'business_cycle': order.business_cycle,
        'payment_id': payment.pk,
        'wallet_id': payment.wallet_id,
        'sources': [[row.pk, row.lot_id, row.kind, row.amount] for row in sorted(sources, key=lambda row: row.pk)],
    }


def verify_payment_source_units(order, payment, sources):
    """Read the native source records and keep the original points economics separate."""
    if not uses_native_payment(order):
        if payment.coin_units_per_coin != LEGACY_COIN_UNITS:
            raise ValidationError('积分原付款单位缺少对应凭证')
        return LEGACY_COIN_UNITS
    from engagement.funding_wallet import validate_order_funding_sources
    validate_order_funding_sources(order, sources)
    if (not sources or payment.coin_units_per_coin != COIN_HUNDREDTHS
            or any(row.kind != 'PREPAID' or row.lot.coin_units_per_coin != COIN_HUNDREDTHS for row in sources)
            or sum(row.amount for row in sources) != -payment.amount
            or order.funding_terms[NATIVE_WALLET_MARKER] != native_payment_evidence(order, payment, sources)):
        raise ValidationError('积分百分位原付款或原本金批次待核对')
    return COIN_HUNDREDTHS


def verify_original_payment(order, receipt):
    from django.db.models import Exists
    from .referral import provider_basis
    provider_basis(order, receipt.deal_units, payment=receipt.payment)
    units = COIN_HUNDREDTHS if uses_native_payment(order) else LEGACY_COIN_UNITS
    ledger, debit = receipt.ledger, receipt.payment
    if (ledger.account_id != order.customer_account_id or ledger.order_id != order.pk
            or ledger.amount != -receipt.points_hundredths or ledger.kind != 'ORDER_POINTS_REDEEM'
            or ledger.event_key != f'order:{order.pk}:points-redemption'
            or debit.order_id != order.pk or debit.coin_units_per_coin != units
            or debit.amount != -convert_coin_units(receipt.paid_units, LEGACY_COIN_UNITS, units)
            or receipt.paid_units != order.amount or debit.tx_type != Transaction.TxType.PAY
            or debit.status != Transaction.Status.SUCCESS
            or debit.balance_after != debit.balance_before + debit.amount or debit.reversal_of_id
            or not Wallet.objects.filter(pk=debit.wallet_id, account_id=order.customer_account_id,
                user_id=order.customer_id).filter(
                    ~Exists(debit.reversals.all()),
                    ~Exists(PointLedger.objects.filter(order=order, kind='ORDER_POINTS_REDEEM').exclude(pk=ledger.pk)),
                    ~Exists(Transaction.objects.filter(order=order, tx_type=Transaction.TxType.PAY,
                        status=Transaction.Status.SUCCESS).exclude(pk=debit.pk))).exists()):
        raise ValidationError('原积分付款凭据不一致，请先核对')
    return units


def points_receipt_table_exists():
    """Distinguish an older schema from loss of a previously migrated table."""
    connection = transaction.get_connection()
    with connection.cursor() as cursor:
        tables = db_schema.table_names(connection, cursor)
    if OrderPointsRedemption._meta.db_table in tables:
        return True
    from django.db.migrations.recorder import MigrationRecorder
    from stores.context import current_database
    if ('django_migrations' not in tables or MigrationRecorder.Migration.objects.using(current_database())
            .filter(app='orders', name='0117_orderpointsredemption').exists()):
        raise DatabaseError('积分付款凭证表缺失，须先核对数据库')
    return False


def prepare_points_display(orders):
    """Batch read-only evidence for serializers; never use for money mutations."""
    orders = list(orders)
    ids = {order.pk for order in orders if order.pk}
    if not ids:
        return
    ledgers = PointLedger.objects.filter(order_id__in=ids, kind='ORDER_POINTS_REDEEM').order_by().values_list('order_id', flat=True)
    try:
        receipt_exists = points_receipt_table_exists()
    except DatabaseError:
        evidence = ids
    else:
        receipts = OrderPointsRedemption.objects.filter(order_id__in=ids).order_by().values_list('order_id', flat=True)
        evidence = set(ledgers.union(receipts, all=True) if receipt_exists else ledgers)
    for order in orders:
        order._display_points_evidence = (order.pk in evidence or
            isinstance(order.funding_terms, dict) and MARKER in order.funding_terms)


def display_has_points(order):
    """Cached evidence is only suitable for a single read-only representation."""
    if hasattr(order, '_display_points_evidence'):
        return order._display_points_evidence
    try:
        return needs_integrated_processing(order)
    except DatabaseError:
        return True


def needs_integrated_processing(order):
    """Fail closed if any independent points-payment evidence exists."""
    from .verification_cache import verification_scope
    with verification_scope() as run:
        if (order.pk and run is not None and run.active() and order._state.db == run.alias
                and (needs_integrated_processing, order.pk) in run.cache):
            return run.cache[(needs_integrated_processing, order.pk)]
        result = _needs_integrated_processing(order)
        if order.pk and run is not None and run.active() and order._state.db == run.alias:
            run.cache[(needs_integrated_processing, order.pk)] = result
        return result


def _needs_integrated_processing(order):
    if isinstance(order.funding_terms, dict) and MARKER in order.funding_terms:
        return True
    if not order.pk:
        return False
    from django.db.models import Exists, Value

    ledger = PointLedger.objects.filter(order_id=order.pk, kind='ORDER_POINTS_REDEEM')
    receipts = OrderPointsRedemption.objects.filter(order_id=order.pk)
    # 正常店库直接核对三处凭证。仅 MySQL 明确报缺表时再查迁移，不能把其他数据库错误当成旧店。
    def check(has_table):
        row = Order.objects.filter(pk=order.pk).values_list(
            'funding_terms', Exists(ledger), Exists(receipts) if has_table else Value(False)).first()
        if not row:
            return ledger.exists() or (has_table and receipts.exists())
        terms, redeemed, recorded = row
        return redeemed or recorded or (isinstance(terms, dict) and MARKER in terms)

    if transaction.get_connection().vendor == 'mysql':
        try:
            return check(True)
        except DatabaseError as exc:
            if not exc.args or exc.args[0] != 1146:
                raise
    try:
        has_table = points_receipt_table_exists()
    except DatabaseError:
        terms = Order.objects.filter(pk=order.pk).values_list("funding_terms", flat=True).first()
        if (isinstance(terms, dict) and MARKER in terms) or ledger.exists():
            return True
        raise
    return check(has_table)


def _enabled():
    return bool(getattr(settings, 'SERVICE_ORDER_POINTS_RECEIPT_ENABLED', False) and usage_enabled())


def _store():
    store = current_store()
    if store is None:
        raise ValidationError('请从所属门店入口重新报价')
    return store.slug


def _eligible(service):
    if is_experience(service) or service.is_addon or (service.service_category_id and service.service_category.is_gift):
        raise ValidationError('此服务不支持积分抵扣')


def _calculate(account, service, price, selected, gift, compensation, balance, rules, *, wallet_units=LEGACY_COIN_UNITS):
    _eligible(service)
    if not rules['version']:
        raise ValidationError('本店尚未配置积分抵扣')
    if (not isinstance(price, dict) or set(price) != {*PRICE_FIELDS, 'promotion_id', 'game_rounds'}
            or any(type(price[k]) is not int or price[k] < 0 for k in (*PRICE_FIELDS, 'game_rounds'))
            or price['game_rounds'] < 1 or (price['promotion_id'] is not None
                                           and (type(price['promotion_id']) is not int or price['promotion_id'] < 1))
            or any(type(v) is not int or v < 0 or v % 10 for v in (gift, compensation))):
        raise ValidationError('订单价格或支付来源无效')
    deal = price['original_amount'] - sum(price[k] for k in PRICE_FIELDS[1:])
    try:
        quote = quote_points_redemption(payable_before_points_units=deal, available_point_hundredths=balance,
            selected_point_hundredths=selected, group_point_hundredths=rules['group_point_hundredths'],
            group_coin_units=rules['group_coin_units'], max_ratio_basis_points=rules['max_ratio_basis_points'])
    except PointsRedemptionError as exc:
        raise ValidationError(str(exc)) from None
    if not quote.selected_groups or gift + compensation > quote.payable_units:
        raise ValidationError('积分或支付来源不足，请重新核对')
    result = {'store': _store(), 'account': account.pk, 'business_cycle': account.business_cycle,
            'service': service.pk, 'price': price, 'selected': selected, 'gift': gift,
            'compensation': compensation, 'rules': rules, 'calculation': asdict(quote)}
    if wallet_units == COIN_HUNDREDTHS:
        result['wallet_coin_units_per_coin'] = wallet_units
    elif wallet_units != LEGACY_COIN_UNITS:
        raise ValidationError('积分报价的钱包单位待核对')
    return result


def quote(account, service, price, selected, gift=0, compensation=0, *, wallet_units=LEGACY_COIN_UNITS):
    """Sign already server-validated pricing; does not reserve any funds."""
    if not _enabled() or account.account_type != ClubAccount.AccountType.BOSS:
        raise ValidationError('服务订单积分支付暂未开放')
    try:
        issuance, switches = current_usage()
        if not issuance or not all(switches[field] for field in FIELDS):
            raise ValidationError('本店积分使用暂时暂停')
        profile = MemberProfile.objects.filter(account_id=account.pk).first()
        result = _calculate(account, service, price, selected, gift, compensation,
                            profile.points_balance if profile else 0, current_rules(), wallet_units=wallet_units)
    except ValueError as exc:
        raise ValidationError(str(exc)) from None
    return result, signing.dumps(result, salt=SALT, compress=True)


def record_locked(*, order_id, payment_id, token):
    """Verify recorded wallet/source facts and debit points within caller's txn.

    Never catch this function's exception and commit the surrounding payment.
    This is not a substitute for checkout's own pricing and eligibility checks.
    """
    if not _enabled() or not transaction.get_connection().in_atomic_block:
        raise ValidationError('服务订单积分支付暂未开放')
    if not isinstance(token, str) or not token or len(token) > 8192:
        raise ValidationError('积分报价无效，请重新核对')
    try:
        expected = signing.loads(token, salt=SALT, max_age=600)
    except signing.BadSignature:
        raise ValidationError('积分报价已失效，请重新核对') from None
    if not isinstance(expected, dict) or type(expected.get('selected')) is not int or expected['selected'] < 0:
        raise ValidationError('积分报价无效，请重新核对')
    order = Order.objects.select_for_update().select_related('service__service_category').get(pk=order_id)
    account = ClubAccount.objects.select_for_update().get(pk=order.customer_account_id)
    if getattr(settings, 'SERVICE_POINTS_MYSQL_ENABLED', False) is True:
        from .points_business_access import bind_checkout_order
        bind_checkout_order(order, account, order.service)
    wallet = Wallet.objects.select_for_update().get(account_id=account.pk)
    profile = MemberProfile.objects.select_for_update().get(account_id=account.pk)
    if (account.account_type != ClubAccount.AccountType.BOSS
            or not account.is_active or not account.can_login):
        raise ValidationError('订单账号不支持积分支付')
    if (wallet.user_id != order.customer_id or (order.customer_id is not None and not
            LegacyAccountMap.objects.select_for_update().filter(account_id=account.pk,
                legacy_user_id=order.customer_id).exists())):
        raise ValidationError('订单、钱包和历史账号归属不一致，请先核对')
    if needs_integrated_processing(order):
        raise ValidationError('订单积分抵扣已登记，请勿重复扣款')
    if (not isinstance(order.funding_terms, dict)
            or not {'vip_enabled', 'points_enabled', 'points_rate', 'birthday_multiplier'} <= order.funding_terms.keys()):
        raise ValidationError('订单缺少可核对的会员及资金快照')
    assert_usage_allowed()
    row = SystemConfig.objects.select_for_update().filter(key=CONFIG_KEY).first()
    price = {key: getattr(order, key) for key in PRICE_FIELDS}
    price.update(promotion_id=order.promotion_id, game_rounds=order.game_rounds)
    try:
        rules = parse_rules(row.value if row else None)
        actual = _calculate(account, order.service, price, expected['selected'], expected.get('gift'),
                            expected.get('compensation'), profile.points_balance, rules,
                            wallet_units=wallet.coin_units_per_coin)
    except (ValueError, TypeError) as exc:
        raise ValidationError('积分报价或配置无效，请重新核对') from exc
    if expected != actual or order.business_cycle != account.business_cycle:
        raise ValidationError('订单价格、积分余额或规则已变化，请重新核对报价')
    calc = actual['calculation']
    payment = Transaction.objects.select_for_update().get(pk=payment_id)
    units = wallet.coin_units_per_coin
    native = units == COIN_HUNDREDTHS
    if (not wallet.is_active or order.payment_status != Order.PaymentStatus.PAID or order.amount != calc['payable_units']
            or payment.order_id != order.pk or payment.wallet_id != wallet.pk
            or payment.tx_type != Transaction.TxType.PAY or payment.status != Transaction.Status.SUCCESS
            or payment.coin_units_per_coin != units
            or payment.amount != -convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
            or payment.balance_after != payment.balance_before + payment.amount
            or payment.balance_after != wallet.balance
            or payment.reversal_of_id or payment.reversals.exists()
            or Transaction.objects.filter(order=order, tx_type=Transaction.TxType.PAY,
                                          status=Transaction.Status.SUCCESS).exclude(pk=payment.pk).exists()):
        raise ValidationError('订单付款流水不一致，请先核对')
    sources = list(OrderFundingAllocation.objects.select_for_update().select_related('lot').filter(order=order))
    from engagement.funding_wallet import validate_order_funding_sources
    validate_order_funding_sources(order, sources)
    totals = {kind: sum(row.amount for row in sources if row.kind == kind)
              for kind in OrderFundingAllocation.Kind.values}
    if (not sources or any(row.lot.account_id != account.pk or row.refunded_amount for row in sources)
            or sum(totals.values()) != convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
            or totals['GIFT'] != convert_coin_units(actual['gift'], LEGACY_COIN_UNITS, units)
            or totals['COMPENSATION'] != convert_coin_units(actual['compensation'], LEGACY_COIN_UNITS, units)
            or (native and any(row.kind != 'PREPAID' or row.lot.coin_units_per_coin != units for row in sources))):
        raise ValidationError('订单资金来源不一致，请先核对')
    key = f'order:{order.pk}:points-redemption'
    if (OrderPointsRedemption.objects.filter(order=order).exists() or PointLedger.objects.filter(event_key=key).exists()
            or PointLedger.objects.filter(order=order, kind='ORDER_POINTS_REDEEM').exists()):
        raise ValidationError('订单积分抵扣已登记，请勿重复扣款')
    ledger = change_points(profile, -calc['points_hundredths'], key, 'ORDER_POINTS_REDEEM',
                           '服务订单积分抵扣', order=order)
    receipt = OrderPointsRedemption.objects.create(order=order, payment=payment, ledger=ledger,
        deal_units=price['original_amount'] - sum(price[k] for k in PRICE_FIELDS[1:]),
        paid_units=calc['payable_units'], discount_units=calc['discount_units'],
        points_hundredths=calc['points_hundredths'], group_points_hundredths=rules['group_point_hundredths'],
        group_coin_units=rules['group_coin_units'], groups=calc['selected_groups'],
        max_ratio_basis_points=rules['max_ratio_basis_points'], config_version=rules['version'])
    from .points_benefit_snapshot import capture_locked
    capture_locked(receipt)
    # Same transaction as the actual payment and receipt. The marker makes
    # old refund/settlement/benefit paths fail closed after a flag rollback;
    # it does not enable checkout or the unfinished integration.
    order.funding_terms = {**order.funding_terms, MARKER: {'receipt_id': receipt.pk}}
    if native:
        order.funding_terms[NATIVE_WALLET_MARKER] = native_payment_evidence(order, payment, sources)
    order.save(update_fields=['funding_terms'])
    return receipt
