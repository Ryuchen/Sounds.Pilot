"""Apply independently approved rules to ordinary full-price single grabs."""
from hashlib import sha256

from django.conf import settings
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from console.permissions import HasConsolePerm, IsConsoleUser, get_account_permissions
from engagement.db_conflict import api_lock_conflict
from stores.db import transaction
from wallet.models import IdempotencyKey, Transaction
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key, normalize_request_id

from .models import Order, OrderCommissionApplication, OrderCommissionRule, OrderProvider
from common.api_envelope import error_from_status


SCOPE = 'order.commission-rule'
OVERRIDE_SOURCE = 'order_override'
REQUIRED_PERMISSIONS = ('order:view', 'order:commission_config')


def _eligible(order):
    return (
        order.dispatch_route == Order.DispatchRoute.PUBLIC
        and order.required_provider_count == 1 and order.escort_mode == Order.EscortMode.SINGLE
        and order.payment_status == Order.PaymentStatus.PAID
        and order.customer_account_id is not None
        and 0 < order.amount == order.original_amount
        and not (order.is_gift_snapshot or order.experience_kind or order.source_order_id
                 or order.inviter_id or order.inviter_account_id or order.game_commission_snapshot
                 or order.commission_allocation_pending
                 or order.commission_policy == 'EXPERIENCE' or order.commission_source == 'promotion')
        and getattr(order, 'grab_pool_snapshot', None) is not None
        and not order.refund_records.exists()
        and not order.funding_allocations.exclude(kind='PREPAID').exists()
    )


def _verified_payment(order):
    entries = list(order.transactions.filter(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS)
                   .select_related('wallet').order_by()[:2])
    if len(entries) != 1:
        return False
    payment = entries[0]
    return (payment.amount == -order.amount and payment.wallet.account_id == order.customer_account_id
            and (order.customer_id is None or order.customer_id == payment.wallet.user_id)
            and payment.balance_after == payment.balance_before + payment.amount
            and not payment.reversal_of_id and not payment.reversals.exists())


def assign_single_grab(order, round_, *, locked_profile):
    from .services import sync_single_provider_share
    rule = order.commission_rules.order_by('-version').first()
    if rule is None:
        sync_single_provider_share(order, locked_profile=locked_profile)
        return
    if not _eligible(order) or not _verified_payment(order) or not order.grabbed_at:
        raise ValueError('订单抽成配置或原付款待核对')
    fixed = rule.commission_type == OrderProvider.CommissionType.FIXED
    if (fixed and rule.value > order.original_amount) or (not fixed and rule.value > 100):
        raise ValueError('订单抽成金额或比例待核对')
    order.commission_type = rule.commission_type
    order.commission_fixed = rule.value if fixed else 0
    order.commission_rate = 0 if fixed else rule.value
    order.commission_override = True
    order.commission_source = OVERRIDE_SOURCE
    order.save(update_fields=['commission_type', 'commission_fixed', 'commission_rate',
                              'commission_override', 'commission_source'])
    sync_single_provider_share(order, locked_profile=locked_profile)
    assignment = order.providers.get(provider_account_id=order.provider_account_id, released_at__isnull=True)
    from .settlement import compute_provider_income
    expected = compute_provider_income(order.original_amount, order.commission_type,
                                       order.commission_rate, order.commission_fixed)
    if (assignment.settlement_base != order.original_amount or assignment.provider_income != expected
            or order.provider_income != expected or order.shop_income != order.amount - expected
            or not assignment.provider_business_cycle):
        raise ValueError('订单原价、抽成及陪玩收益待核对')
    OrderCommissionApplication.objects.create(
        rule=rule, round=round_, provider_account_id=assignment.provider_account_id,
        business_cycle=assignment.provider_business_cycle, original_share_units=order.original_amount,
        fee_units=order.original_amount - expected, provider_income_units=expected, applied_at=order.grabbed_at,
    )


def _rule_data(rule):
    return {'version': rule.version, 'commission_type': rule.commission_type, 'value': rule.value,
            'operator_account_id': rule.operator_id, 'created_at': rule.created_at.isoformat()}


def _order_conflict(message):
    return error_from_status(409, message)


class OrderCommissionRuleView(APIView):
    permission_classes = [IsConsoleUser, HasConsolePerm]
    default_perm = REQUIRED_PERMISSIONS

    def get(self, request, order_id):
        order = Order.objects.filter(pk=order_id).first()
        if not order:
            return error_from_status(404, '订单不存在')
        rule = order.commission_rules.order_by('-version').first()
        rows = OrderCommissionApplication.objects.filter(rule__order=order).select_related('rule').order_by('pk')
        return Response({'code': 0, 'data': {
            'rule': _rule_data(rule) if rule else None,
            'applications': [
                {'source': OVERRIDE_SOURCE, 'version': row.rule.version, 'commission_type': row.rule.commission_type,
                 'value': row.rule.value, 'provider_account_id': row.provider_account_id,
                 'business_cycle': row.business_cycle, 'original_share_units': row.original_share_units,
                 'fee_units': row.fee_units, 'provider_income_units': row.provider_income_units,
                 'applied_at': row.applied_at.isoformat()}
                for row in rows
            ],
        }}, headers={'Cache-Control': 'no-store'})

    @api_lock_conflict
    @transaction.atomic
    def put(self, request, order_id):
        if (not isinstance(request.data, dict)
                or set(request.data) != {'commission_type', 'value', 'expected_version', 'client_request_id'}):
            raise ValidationError('请填写抽成方式、整数数值、当前版本和请求编号')
        mode, value = request.data['commission_type'], request.data['value']
        version, raw_key = request.data['expected_version'], request.data['client_request_id']
        if mode not in OrderProvider.CommissionType.values:
            raise ValidationError('请选择固定额或百分比抽成')
        limit = 100 if mode == OrderProvider.CommissionType.PERCENT else 2147483647
        if type(value) is not int or not 0 <= value <= limit or type(version) is not int or version < 0:
            raise ValidationError('抽成数值或版本无效')
        if not isinstance(raw_key, str) or not 1 <= len(raw_key.strip()) <= 64:
            raise ValidationError('请求编号须为 1 至 64 个字符')
        key = normalize_request_id(raw_key)
        if key.startswith(DERIVED_KEY_PREFIX):
            raise ValidationError('请求编号不可使用服务端保留前缀')
        order = Order.objects.select_for_update().filter(pk=order_id).first()
        if not order:
            return error_from_status(404, '订单不存在')
        actor = ClubAccount.objects.filter(pk=request.account.pk).first()
        if (not actor or actor._state.db != request.account._state.db
                or not set(REQUIRED_PERMISSIONS).issubset(get_account_permissions(actor))):
            raise PermissionDenied('缺少本店订单抽成配置权限')
        fingerprint = sha256(f'{order.pk}:{version}:{mode}:{value}'.encode()).hexdigest()
        receipt = IdempotencyKey.objects.filter(account=actor, request_id=key).first()
        if receipt:
            if (receipt.scope != SCOPE or receipt.request_fingerprint != fingerprint
                    or not isinstance(receipt.response, dict) or type(receipt.response.get('rule_id')) is not int):
                return _order_conflict('请求编号已用于其他配置')
            previous = order.commission_rules.filter(pk=receipt.response['rule_id'], operator=actor,
                version=version + 1, commission_type=mode, value=value).first()
            if not previous:
                return _order_conflict('原配置凭证待核对')
            return Response({'code': 0, 'data': {**_rule_data(previous), 'replayed': True}})
        if not getattr(settings, 'ORDER_COMMISSION_OVERRIDE_ENABLED', False):
            return _order_conflict('订单级抽成配置尚未开放')
        if order.status != Order.Status.PENDING or order.grabbed_at or not _eligible(order) or not _verified_payment(order):
            return _order_conflict('当前订单无法配置抽成，请检查付款、服务类型与派单状态')
        latest = order.commission_rules.order_by('-version').first()
        if (latest.version if latest else 0) != version:
            return _order_conflict('抽成配置已变化，请刷新后重试')
        if mode == OrderProvider.CommissionType.FIXED and value > order.original_amount:
            raise ValidationError('固定抽成不能超过订单原价')
        if not claim_idempotency_key(account=actor, request_id=key, scope=SCOPE):
            return _order_conflict('请求编号已用于其他配置')
        rule = OrderCommissionRule.objects.create(
            order=order, version=version + 1, commission_type=mode, value=value, operator=actor,
        )
        IdempotencyKey.objects.filter(account=actor, request_id=key, scope=SCOPE).update(
            request_fingerprint=fingerprint, response={'rule_id': rule.pk},
        )
        return Response({'code': 0, 'data': _rule_data(rule)})
