"""服务主单付款。调用方在本店事务内锁定钱包并核价，保留各入口的确认和指派顺序。"""
from dataclasses import dataclass

from django.conf import settings
from rest_framework.exceptions import ValidationError

from engagement.funding_wallet import allocate_locked_order_funding, snapshot_service_funding_terms
from engagement.services import allocate_order_points
from stores.db import transaction
from wallet.models import Transaction, Wallet

from . import grab_pool_snapshot, points_service_payment
from .grab_clock_contract import grab_window_available, production_enabled
from .models import Order, OrderPlatformSubsidy
from .original_attribution import payment_created
from .paid_service_scope import enabled as paid_scope_enabled, record as record_paid_scope
from .referral_cycle import record as record_referral
from .segment_financial_capture import register_subsidy, subsidy_capture_enabled


def zero_payment_pool_ready() -> bool:
    return (production_enabled() and grab_window_available(1) and subsidy_capture_enabled()
            and paid_scope_enabled() and getattr(settings, 'ORIGINAL_ATTRIBUTION_ENABLED', False))


def prepare_paid_service(order, paid_scope, *, referral, using_points, enter_pool):
    if referral is not None:
        record_referral(order, referral)
    pool = None
    if enter_pool:
        try:
            pool = grab_pool_snapshot.initialize_entry(order)
        except ValueError as exc:
            raise ValidationError(str(exc)) from exc
    record_paid_scope(order, paid_scope)
    # 积分订单须等付款流水和积分凭证都落库后才能冻结成交基数。
    if not using_points:
        payment_created(order)
    return pool


def record_coupon_subsidy(order, coupon, basis):
    if basis:
        subsidy = OrderPlatformSubsidy.objects.create(order=order, coupon_id_snapshot=coupon.pk, basis=basis)
        register_subsidy(order, subsidy)


@dataclass(frozen=True, kw_only=True)
class ServiceWalletPayment:
    """客服在扣款与写 PAY 之间保存席位，预约在此时登记提交后通知。"""
    order: Order
    wallet: Wallet
    amount: int
    balance_before: int
    funding_allocated: bool
    precise_provider: int | None
    points_token: str | None
    store_funding_required: int = 0

    def debit(self, *, gift: int, compensation: int, precise_points_provider: int | None = None,
              check_adjustment_principal: bool = False) -> None:
        if not transaction.get_connection().in_atomic_block or self.wallet.balance != self.balance_before:
            raise ValidationError('请在本店付款事务内重新核对钱包余额')
        if self.funding_allocated:
            allocate_locked_order_funding(
                self.order, self.wallet, gift=gift, compensation=compensation,
                points_checkout=self.points_token is not None, precise_provider=self.precise_provider,
                precise_points_provider=precise_points_provider, store_funding_required=self.store_funding_required,
                check_adjustment_principal=check_adjustment_principal)
        else:
            allocate_order_points(self.order, self.wallet, self.balance_before,
                                  units=self.wallet.coin_units_per_coin, principal_only=True)
        self.wallet.balance -= self.amount
        self.wallet.save(update_fields=['balance'])

    def record(self, remark: str, *, operator=None, operator_account=None, staff_grab: bool = False,
               staff_personal_limit: int | None = None, staff_level_rules=None) -> Transaction:
        if not transaction.get_connection().in_atomic_block or self.wallet.balance != self.balance_before - self.amount:
            raise ValidationError('请在本店付款事务内重新核对扣款金额')
        payment = Transaction.objects.create(
            wallet=self.wallet, order=self.order, amount=-self.amount, coin_units_per_coin=self.wallet.coin_units_per_coin,
            tx_type=Transaction.TxType.PAY, balance_before=self.balance_before, balance_after=self.wallet.balance,
            remark=remark, operator=operator, operator_account=operator_account)
        if self.funding_allocated:
            snapshot_service_funding_terms(
                self.order, paid_at=payment.created_at, precise_payment=payment if self.precise_provider is not None else None,
                # 客服抢单按个人或档位上限冻结，不能把上限当作实际补资额。
                store_funding_required=0 if staff_grab else self.store_funding_required, staff_grab=staff_grab,
                staff_personal_limit=staff_personal_limit, staff_level_rules=staff_level_rules)
        from .referral import freeze
        freeze(self.order, payment=payment, points=self.points_token is not None)
        if self.points_token is not None:
            points_service_payment.record_locked(order_id=self.order.pk, payment_id=payment.pk, token=self.points_token)
            self.order.refresh_from_db()
            payment_created(self.order)
        return payment
