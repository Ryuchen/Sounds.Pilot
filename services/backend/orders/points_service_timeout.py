"""Isolated-test-only cancellation refund for an unassigned points-paid order.

The caller must hold the order lock inside transition(). This does not open
checkout, general aftersale refunds or settlement.
"""
import os
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from stores.db import transaction
from .financial_lock import lock_order_money
from .models import Order, OrderPointsRedemption, OrderRefund
from .settlement import SettlementError


def _require_isolated_test(*, customer_cancel=False):
    # The active tenant may use another alias; never validate the default
    # connection and then mutate a different store's database.
    connection = transaction.get_connection()
    database = connection.settings_dict
    from common.sqlite_test_domain import is_isolated_sqlite_memory_name
    flag = 'SERVICE_ORDER_POINTS_CANCEL_TESTING' if customer_cancel else 'SERVICE_ORDER_POINTS_TIMEOUT_TESTING'
    module = os.environ.get('DJANGO_SETTINGS_MODULE')
    alias = getattr(connection, 'alias', None)
    from common.mysql_test_domain import is_isolated_mysql_test_db
    isolated_db = (is_isolated_mysql_test_db(database) if database.get('ENGINE') == 'django.db.backends.mysql'
                   else (database.get('ENGINE') == 'django.db.backends.sqlite3' and alias in ('default', 'store_b')
                         and is_isolated_sqlite_memory_name(database.get('NAME'), alias=alias)))
    memory_test = (module in ('config.test_settings', 'config.migration_test_settings', 'config.multitenant_test_settings')
                   and isolated_db)
    file_test = False
    file_name = os.environ.get('PILOT_ASGI_NETWORK_TEST_DB', '')
    if (customer_cancel and module == 'config.asgi_network_test_settings'
            and os.environ.get('PILOT_SERVICE_POINTS_CANCEL_BROWSER') == '1' and file_name):
        expected = Path(file_name).resolve()
        file_test = (getattr(connection, 'alias', None) == 'default' and expected == Path(database.get('NAME', '')).resolve()
                     and expected.parent == (Path(settings.BASE_DIR).parent.parent / '.tools').resolve()
                     and expected.name.startswith('asgi-reservation-') and expected.suffix == '.sqlite3')
    if (getattr(settings, flag, False) is not True or not (memory_test or file_test)):
        raise SettlementError('积分订单取消退款尚未开放')


def refund_expired_locked(order, *, grab_team_state=None, grab_single_state=None):
    return _refund_unassigned_locked(order, customer_cancel=False, grab_team_state=grab_team_state, grab_single_state=grab_single_state)


def refund_customer_cancel_locked(order, *, operator=None, operator_account=None, grab_team_state=None,
                                  grab_single_state=None, grab_cancel_probe=None):
    return _refund_unassigned_locked(order, customer_cancel=True, operator=operator,
        operator_account=operator_account, grab_team_state=grab_team_state, grab_single_state=grab_single_state,
        grab_cancel_probe=grab_cancel_probe)


def refund_staff_review_locked(order, *, operator, operator_account, reason, grab_team_state=None,
                               grab_single_state=None, opening_intent=None, request_id=None):
    from console.permissions import get_account_permissions, is_console_account
    if (not operator_account or not is_console_account(operator_account)
            or not {'order:dispatch', 'order:refund'}.issubset(get_account_permissions(operator_account))
            or not isinstance(reason, str) or not reason.strip() or len(reason) > 500):
        raise SettlementError('抢单核对退款权限或原因无效')
    return _refund_unassigned_locked(order, customer_cancel=True, operator=operator, operator_account=operator_account,
        grab_team_state=grab_team_state, grab_single_state=grab_single_state, staff_review=True,
        review_reason=reason, opening_intent=opening_intent, staff_request_id=request_id)


def _refund_unassigned_locked(order, *, customer_cancel, operator=None, operator_account=None, grab_team_state=None,
                              grab_single_state=None, staff_review=False, review_reason='', opening_intent=None,
                              grab_cancel_probe=None, staff_request_id=None):
    """Return original assets and coupon as one all-or-nothing operation."""
    from .points_business_access import permits
    formal = permits(order, phase='assignment', kind='service')
    if not formal:
        _require_isolated_test(customer_cancel=customer_cancel)
    if not transaction.get_connection().in_atomic_block:
        raise SettlementError('积分订单退款必须在门店事务内执行')
    persisted = Order.objects.select_for_update().get(pk=order.pk)
    if (persisted.status != Order.Status.PENDING or persisted.payment_status != Order.PaymentStatus.PAID
            or (not customer_cancel and (not persisted.auto_cancel_at or persisted.auto_cancel_at > timezone.now()))
            or persisted.provider_id or persisted.provider_account_id or persisted.providers.exists()
            or persisted.in_service_at or persisted.completed_at or persisted.settled_at
            or persisted.consumption_confirmed_at or persisted.refund_records.exists()
            or persisted.aftersales.exists()):
        raise SettlementError('积分订单状态或历史需要核对')
    from engagement.models import ConsumptionConfirmation, PointLedger
    from .direct_payment_models import DirectPaymentIntent
    from .grab_pool_models import OrderGrabPoolSnapshot, OrderGrabTeamRoundState, OrderGrabSingleRoundState
    from wallet.models import ProviderReport
    pool = OrderGrabPoolSnapshot.objects.filter(order_id=order.pk).first()
    pool_statuses = ['OPEN', 'PARKED', 'REVIEW'] if staff_review else ['OPEN', 'PARKED']
    allowed_pool = bool(pool and isinstance(grab_team_state, OrderGrabTeamRoundState)
        and OrderGrabTeamRoundState.objects.select_for_update().filter(pk=grab_team_state.pk,
            round__pool=pool, status__in=pool_statuses).exists())
    allowed_pool = allowed_pool or bool(pool and isinstance(grab_single_state, OrderGrabSingleRoundState)
        and OrderGrabSingleRoundState.objects.select_for_update().filter(pk=grab_single_state.pk,
            round__pool=pool, status__in=pool_statuses).exists())
    allowed_opening = False
    if staff_review and not pool and opening_intent:
        from .models import OrderGrabPoolOpeningIntent
        allowed_opening = OrderGrabPoolOpeningIntent.objects.select_for_update().filter(
            pk=opening_intent.pk, order_id=order.pk, state__in=['PENDING', 'OBSERVED', 'REVIEW']).exists()
    if staff_review and not (allowed_pool or allowed_opening):
        raise SettlementError('抢单核对轮次已变化，请重新核对')
    if (ConsumptionConfirmation.objects.filter(order_id=order.pk).exists()
            or PointLedger.objects.filter(order_id=order.pk, event_key=f'order:{order.pk}:points').exists()
            or ProviderReport.objects.filter(order_id=order.pk).exists()
            or DirectPaymentIntent.objects.filter(order_id=order.pk).exists()
            or (pool and not allowed_pool)):
        raise SettlementError('积分订单履约或实销记录需要核对')
    lock_order_money()
    receipt = OrderPointsRedemption.objects.select_for_update().filter(order_id=order.pk).first()
    if not receipt:
        raise SettlementError('积分订单付款凭据缺失')
    funding_facts = None
    if formal:
        from .points_prestart_cancel_funding import capture_locked
        from django.core.exceptions import ValidationError as DjangoValidationError
        try:
            funding_facts = capture_locked(persisted)
        except (ValidationError, DjangoValidationError) as exc:
            raise SettlementError('积分订单补资分配待核对') from exc
    reason = review_reason if staff_review else '客户取消订单' if customer_cancel else '超时未接单自动退款'
    basis = None
    refund_key = None
    fingerprint = ''
    timeout_at = None
    timeout_state = (grab_single_state or grab_team_state) if not customer_cancel else None
    cancel_state = (grab_single_state or grab_team_state) if customer_cancel and grab_cancel_probe else None
    from .points_service_refund import (GRAB_CANCEL_KEYS, GRAB_TIMEOUT_KEYS, grab_cancel_cutover_basis,
                                        grab_timeout_cutover_basis, refund_assets_locked)
    from . import points_grab_review_refund
    precise_review = False
    if formal and (timeout_state or cancel_state or staff_review):
        from club_accounts.models import ClubAccount
        from wallet.models import Wallet
        from wallet.money import COIN_HUNDREDTHS
        from .refunds import request_fingerprint

        buyer = ClubAccount.objects.select_for_update().filter(pk=persisted.customer_account_id,
            account_type=ClubAccount.AccountType.BOSS, business_cycle=persisted.business_cycle,
            is_active=True, license_membership_active=True).first()
        wallet = Wallet.objects.select_for_update().filter(account_id=persisted.customer_account_id).first()
        if wallet and wallet.coin_units_per_coin == COIN_HUNDREDTHS:
            if not buyer:
                raise SettlementError('老板或原取消登记周期待核对')
            if staff_review:
                if not isinstance(staff_request_id, str) or not 1 <= len(staff_request_id) <= 64:
                    raise SettlementError('积分抢单核对退款缺少客服请求编号')
                try:
                    review_state = grab_single_state or grab_team_state
                    if review_state and review_state.status in ('OPEN', 'PARKED'):
                        from .grab_review import mark_round_review
                        from .models import OrderGrabReviewCancellation
                        if OrderGrabReviewCancellation.objects.select_for_update().filter(order=persisted,
                                customer_id=buyer.pk, status='PENDING').exists():
                            mark_round_review(review_state, '原老板取消申请待客服退款')
                    basis = points_grab_review_refund.capture(persisted, receipt, wallet)
                except (ValidationError, ValueError) as exc:
                    raise SettlementError('积分抢单原申请或付款凭证待核对') from exc
                precise_review = True
                refund_key = staff_request_id
                fingerprint = request_fingerprint(receipt.paid_units, reason)
            elif timeout_state:
                from .grab_receipt_probe import _db_clock
                timeout_at, _, _ = _db_clock()
                try:
                    basis = grab_timeout_cutover_basis(persisted, receipt, wallet, observed_at=timeout_at)
                except ValidationError as exc:
                    raise SettlementError('积分订单原超时轮次或付款凭据需要核对') from exc
                if not isinstance(timeout_state.ranking_snapshot, dict):
                    raise SettlementError('积分订单原超时轮次待核对')
            else:
                if not operator_account or operator_account.pk != buyer.pk or grab_cancel_probe.actor_id != buyer.pk:
                    raise SettlementError('老板或原取消登记周期待核对')
                try:
                    basis = grab_cancel_cutover_basis(persisted, receipt, wallet, grab_cancel_probe)
                except ValidationError as exc:
                    raise SettlementError('积分订单原取消登记或付款凭据需要核对') from exc
                reason = grab_cancel_probe.payload.get('reason') or '客户取消'
                refund_key = grab_cancel_probe.request_key
                fingerprint = request_fingerprint(receipt.paid_units, reason)
    refund_at = timezone.now()
    if timeout_at and refund_at < timeout_at:
        raise SettlementError('积分超时退款的数据库与应用时钟顺序待核对')
    refund = OrderRefund.objects.create(order_id=order.pk, amount=receipt.paid_units, reason=reason,
        operator=operator, operator_account=operator_account, client_request_id=refund_key, request_fingerprint=fingerprint,
        created_at=refund_at)
    before_post = None
    if precise_review:
        from .grab_review_refund import current_review_staff
        before_post = lambda: current_review_staff(operator_account)
    try:
        result = refund_assets_locked(order_id=order.pk, refund_id=refund.pk, equivalent_units=receipt.deal_units,
            wallet_cutover_basis=basis, grab_cancel_probe=grab_cancel_probe if basis else None, grab_timeout_at=timeout_at,
            grab_staff_review=precise_review, before_post=before_post)
    except (ValidationError, ObjectDoesNotExist) as exc:
        raise SettlementError('积分订单原付款或退款凭据需要核对') from exc
    if not result.is_final or result.coin_units != order.amount or result.points_hundredths != receipt.points_hundredths:
        raise SettlementError('积分订单退款构成不完整')
    from coupons.benefits import restore_order_coupons
    from coupons.models import UserCoupon
    coupons = list(UserCoupon.objects.select_for_update().filter(order_id=order.pk,
        status=UserCoupon.Status.USED).select_related('coupon').order_by('pk'))
    restore_order_coupons(persisted)
    refund.benefit_effects = {'order_coupon_results': [
        {'name': row.coupon.name, 'outcome': 'RETURNED' if row.restore_on_refund else 'NOT_RETURNED'}
        for row in coupons], 'points_prestart_cancel_funding': bool(funding_facts)}
    if timeout_at:
        timeout_key = GRAB_TIMEOUT_KEYS[order.required_provider_count]
        refund.benefit_effects[timeout_key] = basis
        timeout_state.ranking_snapshot = {**timeout_state.ranking_snapshot, timeout_key: refund.pk}
        timeout_state.save(update_fields=['ranking_snapshot'])
    elif precise_review:
        refund.benefit_effects[points_grab_review_refund.MARKER] = {'basis': basis}
    elif basis:
        cancel_key = GRAB_CANCEL_KEYS[order.required_provider_count]
        refund.benefit_effects[cancel_key] = basis
        if order.required_provider_count == 2:
            cancel_state.ranking_snapshot = {**cancel_state.ranking_snapshot, cancel_key: refund.pk}
            cancel_state.save(update_fields=['ranking_snapshot'])
    refund.save(update_fields=['benefit_effects'])
    if funding_facts:
        from .points_prestart_cancel_funding import record_locked
        try:
            record_locked(result, funding_facts)
        except (ValidationError, DjangoValidationError) as exc:
            raise SettlementError('积分订单补资释放待核对') from exc
    from .original_attribution import mark_review
    mark_review(persisted, '退款后的个人原价份额尚未核对')
    order.payment_status = Order.PaymentStatus.REFUNDED
    order.refunded_at = timezone.now()
    from wallet.notifier import notify_wallet_update
    if result.coin_transaction_id:
        wallet = result.coin_transaction.wallet
        transaction.on_commit(lambda: notify_wallet_update(wallet))
    return refund
