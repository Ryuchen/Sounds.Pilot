import uuid
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import models
from stores.context import current_currency_name

from .money import COIN_UNIT_CHOICES, LEGACY_COIN_UNITS, coin_cash_parts, convert_coin_units, submitted_coin_units

# 抽成率配置在 SystemConfig 中的键名
COMMISSION_RATE_KEY = 'platform_commission_rate'
# 最低提现金额配置在 SystemConfig 中的键名
MIN_WITHDRAW_AMOUNT_KEY = 'min_withdraw_amount'
# 提现税率配置在 SystemConfig 中的键名
WITHDRAW_TAX_RATE_KEY = 'withdraw_tax_rate'
WALLET_COIN_UNITS_KEY = 'wallet_coin_units_per_coin'

# 陪玩通行证配置在 SystemConfig 中的键名前缀。
# 每档位两条记录，便于后台单独调价而不必编辑 JSON：
#   provider_pass_daily_price_<TIER>    该档位日价（内部账务单位）
#   provider_pass_delay_seconds_<TIER>  该档位公共单池可见延迟（秒）
# 无通行证档位用 NONE 作为 TIER 占位（对应 active_pass_tier == ''）。
PASS_DAILY_PRICE_KEY_PREFIX = 'provider_pass_daily_price_'
PASS_DELAY_SECONDS_KEY_PREFIX = 'provider_pass_delay_seconds_'
PASS_TIER_NONE = 'NONE'

# 通行证出厂默认值：SystemConfig 未配置或配置非法时回落此处。
# 与历史硬编码口径完全一致，保证本次下沉配置不改变既有行为。
DEFAULT_PASS_DAILY_PRICES = {
    'BLACK': 5000,
    'GOLD': 3000,
    'SILVER': 1000,
    'BRONZE': 200,
}
DEFAULT_PASS_DELAY_SECONDS = {
    'BLACK': 0,
    'GOLD': 30,
    'SILVER': 60,
    'BRONZE': 120,
    '': 300,
}


class Wallet(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='wallet', null=True, blank=True)
    account = models.OneToOneField(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='wallet',
    )
    coin_units_per_coin = models.PositiveSmallIntegerField(default=LEGACY_COIN_UNITS, choices=COIN_UNIT_CHOICES)
    balance = models.BigIntegerField(default=0)
    frozen_amount = models.PositiveBigIntegerField(default=0)
    total_recharge = models.BigIntegerField(default=0)  # 累计充值浪花（内部账务单位）
    total_gift = models.BigIntegerField(default=0)  # 累计赠送浪花（内部账务单位）
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Wallet'
        verbose_name_plural = 'Wallets'
        constraints = [
            models.CheckConstraint(condition=models.Q(coin_units_per_coin__in=[10, 100]), name='wallet_coin_unit_valid'),
            models.CheckConstraint(condition=models.Q(user__isnull=False) | models.Q(account__isnull=False), name='wallet_has_owner'),
            models.CheckConstraint(
                condition=models.Q(balance__gte=0),
                name='wallet_balance_nonnegative',
            ),
            models.CheckConstraint(
                condition=models.Q(total_recharge__gte=0),
                name='wallet_recharge_nonnegative',
            ),
            models.CheckConstraint(
                condition=models.Q(total_gift__gte=0),
                name='wallet_gift_nonnegative',
            ),
        ]

    def __str__(self):
        owner = self.account if self.account_id else self.user
        return f"{owner.username} - 余额: {self.balance // self.coin_units_per_coin}{current_currency_name()}"


class TransactionQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        rows = list(objs)
        if any(row.order_id for row in rows):
            raise ValueError('订单流水批量入账须通过发号和分类记账流程')
        return super().bulk_create(rows, *args, **kwargs)


class Transaction(models.Model):
    objects = TransactionQuerySet.as_manager()

    @classmethod
    def stamp_posting(cls, at, *rows):
        """仅用于同一事务内尚未提交的新流水。"""
        from django.db import router, transaction
        alias = router.db_for_write(cls, instance=rows[0])
        ids = {row.pk for row in rows}
        order_id = rows[0].order_id
        if (not transaction.get_connection(alias).in_atomic_block
                or any(row.order_id != order_id or row._state.db != alias for row in rows)):
            raise ValueError('校时须在本单入账事务内')
        with transaction.atomic(using=alias, savepoint=False):
            if cls.objects.using(alias).filter(pk__in=ids, order_id=order_id).update(created_at=at) != len(rows):
                raise ValueError('待校时的流水缺失')
            if order_id and rows[0].order.fund_entries.using(alias).filter(
                    wallet_tx_id__in=ids).update(occurred_at=at) != len(rows):
                raise ValueError('待校时的订单分类账缺失')
            for row in rows:
                row.created_at = at

    class TxType(models.TextChoices):
        TOPUP = 'TOPUP', '充值'
        PAY = 'PAY', '支付'
        INCOME = 'INCOME', '收益'
        WITHDRAW = 'WITHDRAW', '提现'
        REWARD = 'REWARD', '奖励'
        GIFT = 'GIFT', '赠送'
        PENALTY = 'PENALTY', '罚款'
        DEPOSIT = 'DEPOSIT', '押金'
        # 押金收款：记在平台钱包侧，与陪玩侧的 DEPOSIT 流水配对，保证押金不脱账。
        #
        # 为什么不复用 DEPOSIT 靠正负号区分两侧：押金对账的唯一标尺是
        # 「DEPOSIT 金额合计」对上「EscortProfile.deposit_paid 合计」。两侧共用
        # 一个 tx_type 的话，陪玩侧 -amount 与平台侧 +amount 在 Sum() 里正负
        # 抵消成 0，这把尺子当场作废。同理，任何按 tx_type 过滤的押金报表都会
        # 变成"看起来一分没收"。
        #
        # 这也是本项目既定范式：WITHDRAW/WITHDRAW_TAX、INCOME/SHOP_INCOME
        # 两对都是「对手方各用独立枚举」，平台侧从不借用对方的类型。
        #
        # **退还语义（DP-1 押金退还的接口约定，现在没实现，先把决定钉死）**：
        # 退还时**沿用这两个枚举记负数**，不再新开 DEPOSIT_REFUND ——
        # 陪玩侧 DEPOSIT/+amount（退回钱包），平台侧 DEPOSIT_INCOME/-amount
        # （平台吐出）。理由是这样能保持恒等式
        # ``sum(DEPOSIT) == -sum(DEPOSIT_INCOME) == -当前在缴押金总额``
        # 在缴纳与退还之后都成立，对账脚本一条聚合走到底。若另开
        # DEPOSIT_REFUND，所有押金口径都要写成两个枚举相加，迟早有人只写一半。
        DEPOSIT_INCOME = 'DEPOSIT_INCOME', '押金收入'
        SHOP_INCOME = 'SHOP_INCOME', '平台收入'
        REFUND = 'REFUND', '订单退款'
        PASS_PURCHASE = 'PASS_PURCHASE', '通行证购买'
        PASS_INCOME = 'PASS_INCOME', '通行证收入'
        # 提现代扣税费：记在平台钱包侧，与陪玩侧的 WITHDRAW 流水配对，保证税额不脱账。
        WITHDRAW_TAX = 'WITHDRAW_TAX', '提现税费'
        WITHDRAW_TAIL = 'WITHDRAW_TAIL', '提现尾额退回'
        # 后台人工调账：金额正负即调增/调减，原因见 remark；不再借用 REWARD/WITHDRAW 语义。
        ADJUST = 'ADJUST', '后台调账'
        SUBSIDY_EXPENSE = 'SUBSIDY_EXPENSE', '平台补贴支出'
        EARNINGS_FREEZE = 'EARNINGS_FREEZE', '订单收益冻结'
        EARNINGS_RELEASE = 'EARNINGS_RELEASE', '订单收益解冻'
        CLOSURE_FREEZE = 'CLOSURE_FREEZE', '闭店本金返还冻结'
        CLOSURE_PAYMENT = 'CLOSURE_PAYMENT', '闭店本金线下实付登记'
        CLOSURE_RELEASE = 'CLOSURE_RELEASE', '闭店本金返还解冻'
        CLOSURE_TAIL = 'CLOSURE_TAIL', '闭店本金尾额归店'

    class Status(models.TextChoices):
        PENDING = 'PENDING', '处理中'
        SUCCESS = 'SUCCESS', '成功'
        FAILED = 'FAILED', '失败'

    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name='transactions')
    deposit_owner = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
        null=True, blank=True, related_name='+', editable=False)
    deposit_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    deposit_pair = models.OneToOneField('self', on_delete=models.PROTECT, null=True, blank=True,
        related_name='+', editable=False)
    order = models.ForeignKey('orders.Order', on_delete=models.SET_NULL, null=True, blank=True, related_name='transactions')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='operated_transactions',
        help_text='后台调账等人工操作的操作人；系统自动流水为空',
    )
    operator_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='operated_transactions',
    )
    tx_no = models.CharField(max_length=32, unique=True, blank=True, default='', db_index=True)
    coin_units_per_coin = models.PositiveSmallIntegerField(default=LEGACY_COIN_UNITS, choices=COIN_UNIT_CHOICES)
    amount = models.BigIntegerField()  # 正数代表增加，负数代表扣减
    tx_type = models.CharField(max_length=20, choices=TxType.choices, db_index=True)
    balance_before = models.BigIntegerField(default=0)
    balance_after = models.BigIntegerField(default=0)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SUCCESS, db_index=True)
    remark = models.CharField(max_length=255, blank=True, default='')
    external_tx_id = models.CharField(max_length=64, blank=True, default='')
    reversal_of = models.ForeignKey('self', on_delete=models.PROTECT, null=True, blank=True, related_name='reversals')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['wallet', 'status', '-created_at'],
                name='tx_wallet_status_time_idx',
            ),
            models.Index(
                fields=['wallet', 'tx_type', 'status', '-created_at'],
                name='tx_wallet_type_time_idx',
            ),
            models.Index(
                fields=['order', 'tx_type', 'status'],
                name='tx_order_type_status_idx',
            ),
            models.Index(
                fields=['external_tx_id'],
                name='tx_external_id_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(coin_units_per_coin__in=[10, 100]), name='transaction_coin_unit_valid'),
            models.CheckConstraint(
                condition=models.Q(
                    tx_type__in=[
                        'TOPUP', 'PAY', 'INCOME', 'WITHDRAW', 'REWARD', 'GIFT',
                        'PENALTY', 'DEPOSIT', 'DEPOSIT_INCOME', 'SHOP_INCOME',
                        'REFUND', 'PASS_PURCHASE', 'PASS_INCOME', 'WITHDRAW_TAX', 'WITHDRAW_TAIL', 'ADJUST',
                        'EARNINGS_FREEZE', 'EARNINGS_RELEASE', 'SUBSIDY_EXPENSE',
                        'CLOSURE_FREEZE', 'CLOSURE_PAYMENT', 'CLOSURE_RELEASE', 'CLOSURE_TAIL',
                    ]
                ),
                name='transaction_type_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=['PENDING', 'SUCCESS', 'FAILED']),
                name='transaction_status_valid',
            ),
        ]

    def prepare_posting(self):
        if not self.tx_no:
            self.tx_no = f"TX{uuid.uuid4().hex[:22].upper()}"
        if self.balance_after == 0 and self.balance_before:
            self.balance_after = self.balance_before + self.amount

    def save(self, *args, **kwargs):
        self.prepare_posting()
        if not self._state.adding or not self.order_id:
            return super().save(*args, **kwargs)
        from django.db import router, transaction
        using = kwargs.get('using') or router.db_for_write(type(self), instance=self)
        with transaction.atomic(using=using, savepoint=False):
            super().save(*args, **kwargs)


class IncomeHold(models.Model):
    wallet = models.ForeignKey(Wallet, on_delete=models.PROTECT, related_name='income_holds')
    income_transaction = models.OneToOneField(Transaction, on_delete=models.PROTECT, related_name='income_hold')
    freeze_transaction = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                              related_name='created_income_hold')
    account_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    amount = models.PositiveBigIntegerField()  # 原收益流水单位
    deposit_amount = models.PositiveIntegerField(default=0)
    release_at = models.DateTimeField(db_index=True)
    released_at = models.DateTimeField(null=True, blank=True, db_index=True)
    release_transaction = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                               related_name='released_income_hold')
    cancelled_at = models.DateTimeField(null=True, blank=True, db_index=True)
    cancelled_by_refund = models.ForeignKey('orders.OrderRefund', on_delete=models.PROTECT, null=True, blank=True, related_name='cancelled_holds')
    recovered_amount = models.PositiveBigIntegerField(default=0)
    deferred_deposit_percent = models.PositiveSmallIntegerField(null=True, blank=True)
    deferred_deposit_debit = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                                  related_name='deferred_deposit_hold')
    deferred_deposit_credit = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                                   related_name='deferred_deposit_platform_hold')
    initial_deposit_debit = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                                 related_name='initial_deposit_hold')
    initial_deposit_credit = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                                  related_name='initial_deposit_platform_hold')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(amount__gt=0), name='income_hold_amount_positive')]


class IncomeAfterSaleClosureEvidence(models.Model):
    """A real after-sale closure bounded by observations around its commit."""
    case = models.ForeignKey('orders.AfterSale', on_delete=models.PROTECT, related_name='income_closure_evidence', null=True, blank=True)
    hold = models.OneToOneField(IncomeHold, on_delete=models.PROTECT, related_name='priority_opening_evidence', null=True, blank=True)
    barrier = models.BooleanField(default=False)
    case_opened_at = models.DateTimeField(null=True, blank=True)
    lower_at = models.DateTimeField()
    upper_at = models.DateTimeField(null=True, blank=True)
    clock_evidence = models.JSONField(default=dict)
    observed_cases = models.JSONField(default=list, blank=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['case', 'case_opened_at'], name='income_case_episode_once'),
            models.CheckConstraint(condition=(models.Q(case__isnull=False, case_opened_at__isnull=False, hold__isnull=True, barrier=False)
                | models.Q(case__isnull=True, case_opened_at__isnull=True, hold__isnull=False, barrier=False)
                | models.Q(case__isnull=True, case_opened_at__isnull=True, hold__isnull=True, barrier=True)), name='income_priority_event_kind')]


class SettlementClockEvidence(models.Model):
    """Append-only tenant-DB clock receipt for reports, settlement and holds.

    The subject is deliberately explicit rather than a generic foreign key: the
    unique constraint makes replay of one report version, manifest, person,
    add-on settlement or income-hold operation impossible without altering an
    existing receipt. Orderless historical holds use a NULL order; every other
    subject remains bound to its order.
    """

    class Operation(models.TextChoices):
        SUBMIT = 'SUBMIT', '报单提交'
        REVIEW = 'REVIEW', '报单审核'
        PLAN = 'PLAN', '结算计划'
        PERSON = 'PERSON', '逐人结算'
        CUTOVER = 'CUTOVER', '钱包入账单位切换'
        ADDON = 'ADDON', '加购逐段结算'
        FINALIZE = 'FINALIZE', '整单结算'
        FREEZE = 'FREEZE', '收益冻结'
        RELEASE = 'RELEASE', '收益解冻'

    order = models.ForeignKey('orders.Order', on_delete=models.PROTECT, related_name='+',
                              null=True, blank=True)
    subject_type = models.CharField(max_length=16, choices=[
        ('SUBMISSION', '报单版本'), ('MANIFEST', '结算清单'),
        ('PERSON', '逐人结算'), ('ADDON', '加购逐段结算'),
        ('HOLD', '冻结收益'),
        ('PRECISE_SHARE', '百分位逐席分账'), ('PRECISE_ORDER', '百分位整单分账'),
        ('PRECISE_REFUND', '百分位退款结算'),
    ])
    subject_id = models.PositiveBigIntegerField()
    operation = models.CharField(max_length=16, choices=Operation.choices)
    observed_at = models.DateTimeField()
    deadline_at = models.DateTimeField(null=True, blank=True)
    clock_evidence = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['subject_type', 'subject_id', 'operation'],
                                    name='settlement_clock_receipt_unique'),
            models.CheckConstraint(condition=models.Q(subject_id__gt=0),
                                   name='settlement_clock_subject_positive'),
            models.CheckConstraint(
                condition=models.Q(subject_type='HOLD') | models.Q(order__isnull=False),
                name='settlement_clock_order_scope'),
            models.CheckConstraint(
                condition=(models.Q(subject_type='HOLD', deadline_at__isnull=False)
                           | models.Q(deadline_at__isnull=True)),
                name='settlement_clock_deadline_scope'),
        ]
        indexes = [
            models.Index(fields=['order', 'subject_type', 'subject_id'],
                         name='settlement_clock_order_idx'),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError('结算时钟回执不可修改')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('结算时钟回执不可删除')


class ClosureReturnCase(models.Model):
    """One account-cycle principal freeze; a released case is never reused."""

    class Status(models.TextChoices):
        FROZEN = 'FROZEN', '本金已冻结'
        PAID = 'PAID', '线下实付已登记'
        TAIL_SETTLED = 'TAIL_SETTLED', '尾额已归店'
        RELEASED = 'RELEASED', '未实付冻结已解除'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
                                related_name='closure_return_cases')
    business_cycle = models.PositiveIntegerField(editable=False)
    wallet = models.ForeignKey(Wallet, on_delete=models.PROTECT, related_name='closure_return_cases')
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.FROZEN)
    # ACTIVE is unique per account-cycle and is retained only by FROZEN cases.
    # PAID/RELEASED terminal cases use NULL, preserving history without blocking
    # a later independently inventoried balance, on both SQLite and MySQL.
    active_key = models.CharField(max_length=8, null=True, blank=True, default='ACTIVE', editable=False)
    coin_units_per_coin = models.PositiveSmallIntegerField(default=LEGACY_COIN_UNITS, choices=COIN_UNIT_CHOICES)
    principal_units = models.PositiveBigIntegerField()
    version = models.PositiveIntegerField(default=1)
    freeze_transaction = models.OneToOneField(Transaction, on_delete=models.PROTECT, related_name='closure_return_freeze')
    payment_transaction = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                               related_name='closure_return_payment')
    release_transaction = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                               related_name='closure_return_release')
    tail_transaction = models.OneToOneField(Transaction, on_delete=models.PROTECT, null=True, blank=True,
                                            related_name='closure_return_tail')
    paid_fen = models.PositiveBigIntegerField(null=True, blank=True)
    proof_sha256 = models.CharField(max_length=64, blank=True, default='')
    proof_ref = models.CharField(max_length=100, blank=True, default='')
    external_reference_masked = models.CharField(max_length=140, blank=True, default='')
    external_reference_sha256 = models.CharField(max_length=64, blank=True, default='')
    offline_occurred_at = models.DateTimeField(null=True, blank=True)
    prepared_by = models.UUIDField()
    paid_by = models.UUIDField(null=True, blank=True)
    released_by = models.UUIDField(null=True, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    release_reason = models.CharField(max_length=500, blank=True, default='')
    migration_review_required = models.BooleanField(default=False, editable=False)
    migration_review_reason = models.CharField(max_length=64, blank=True, default='', editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['account', 'business_cycle', 'status'],
                                name='closure_return_account_idx')]
        constraints = [
            models.CheckConstraint(condition=models.Q(coin_units_per_coin__in=[10, 100]),
                                   name='closure_return_coin_unit_valid'),
            models.UniqueConstraint(fields=['account', 'business_cycle', 'active_key'],
                                    name='closure_return_active_cycle'),
            models.CheckConstraint(condition=models.Q(principal_units__gt=0),
                                   name='closure_return_principal_positive'),
            models.CheckConstraint(condition=models.Q(version__gte=1),
                                   name='closure_return_version_positive'),
            models.CheckConstraint(condition=(
                models.Q(status='FROZEN', active_key='ACTIVE', payment_transaction__isnull=True, tail_transaction__isnull=True,
                         release_transaction__isnull=True, paid_fen__isnull=True, paid_at__isnull=True,
                         released_at__isnull=True, paid_by__isnull=True, released_by__isnull=True,
                         proof_sha256='', external_reference_sha256='', offline_occurred_at__isnull=True)
                | models.Q(status='PAID', active_key__isnull=True, payment_transaction__isnull=False,
                           release_transaction__isnull=True, paid_fen__isnull=False, paid_fen__gt=0,
                           paid_at__isnull=False, released_at__isnull=True, paid_by__isnull=False,
                           released_by__isnull=True, offline_occurred_at__isnull=False)
                | models.Q(status='TAIL_SETTLED', active_key__isnull=True, payment_transaction__isnull=True,
                           tail_transaction__isnull=False, release_transaction__isnull=True,
                           coin_units_per_coin=100, principal_units__lt=10, paid_fen__isnull=False, paid_fen=0,
                           paid_at__isnull=True, released_at__isnull=True, paid_by__isnull=True, released_by__isnull=True,
                           offline_occurred_at__isnull=True, proof_sha256='', proof_ref='',
                           external_reference_sha256='', external_reference_masked='')
                | models.Q(status='RELEASED', active_key__isnull=True, payment_transaction__isnull=True, tail_transaction__isnull=True,
                           release_transaction__isnull=False, paid_fen__isnull=True, paid_at__isnull=True,
                           released_at__isnull=False, paid_by__isnull=True, released_by__isnull=False,
                           offline_occurred_at__isnull=True)
            ), name='closure_return_state_facts'),
            models.CheckConstraint(condition=(
                ~models.Q(status='PAID')
                | models.Q(coin_units_per_coin=10, paid_fen=models.F('principal_units'), tail_transaction__isnull=True)
                | models.Q(coin_units_per_coin=100, principal_units=models.F('paid_fen') * 10, tail_transaction__isnull=True)
                | models.Q(coin_units_per_coin=100, principal_units__gt=models.F('paid_fen') * 10,
                           principal_units__lt=models.F('paid_fen') * 10 + 10, tail_transaction__isnull=False)
            ), name='closure_return_cash_and_tail'),
        ]


    @property
    def principal_refund_fen(self):
        return coin_cash_parts(self.principal_units, self.coin_units_per_coin)[0]

    @property
    def tail_hundredths(self):
        return coin_cash_parts(self.principal_units, self.coin_units_per_coin)[1]

    def principal_in(self, units):
        return convert_coin_units(self.principal_units, self.coin_units_per_coin, units)


class ClosureReturnImmutableQuerySet(models.QuerySet):
    def update(self, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError('闭店返还历史事件和批次快照不可修改')

    def delete(self):
        from django.core.exceptions import ValidationError
        raise ValidationError('闭店返还历史事件和批次快照不可删除')


class ClosureReturnImmutableManager(models.Manager.from_queryset(ClosureReturnImmutableQuerySet)):
    pass


class ClosureReturnLot(models.Model):
    """Original source identity and amount captured by one freeze."""

    objects = ClosureReturnImmutableManager()
    case = models.ForeignKey(ClosureReturnCase, on_delete=models.PROTECT, related_name='lots')
    source_lot = models.ForeignKey('engagement.PointFundingLot', on_delete=models.PROTECT, related_name='+')
    source_key = models.CharField(max_length=160)
    source_kind = models.CharField(max_length=16)
    remaining_units = models.PositiveBigIntegerField()
    principal_units = models.PositiveBigIntegerField()
    gift_units = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['case', 'source_lot'], name='closure_return_lot_once'),
            models.CheckConstraint(condition=models.Q(remaining_units__gt=0, principal_units__gt=0,
                                                       gift_units=0, principal_units=models.F('remaining_units')),
                                   name='closure_return_lot_pure_principal'),
        ]

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        if not self._state.adding:
            raise ValidationError('闭店返还批次快照不可修改')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError('闭店返还批次快照不可删除')


class ClosureReturnEvent(models.Model):
    """Append-only tenant fact and durable idempotent response."""

    class Kind(models.TextChoices):
        PREPARED = 'PREPARED', '本金冻结'
        PAYMENT_RECORDED = 'PAYMENT_RECORDED', '线下实付登记'
        TAIL_SETTLED = 'TAIL_SETTLED', '零实付尾额归店'
        RELEASED = 'RELEASED', '冻结解除'

    objects = ClosureReturnImmutableManager()
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(ClosureReturnCase, on_delete=models.PROTECT, related_name='events')
    kind = models.CharField(max_length=20, choices=Kind.choices)
    client_request_id = models.CharField(max_length=64, unique=True)
    request_fingerprint = models.CharField(max_length=64)
    platform_actor_id = models.UUIDField()
    from_status = models.CharField(max_length=20)
    to_status = models.CharField(max_length=20)
    detail = models.JSONField(default=dict)
    response = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']
        constraints = [
            models.UniqueConstraint(fields=['case', 'kind'], name='closure_return_case_event_once'),
            models.CheckConstraint(condition=models.Q(kind__in=['PREPARED', 'PAYMENT_RECORDED', 'TAIL_SETTLED', 'RELEASED']),
                                   name='closure_return_event_kind_valid'),
        ]

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        if not self._state.adding:
            raise ValidationError('闭店返还事件不可修改，请追加后续事实')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        raise ValidationError('闭店返还事件不可删除')


class ClosureReturnOutbox(models.Model):
    """Mutable delivery state for an immutable control-audit intent."""

    class Status(models.TextChoices):
        PENDING = 'PENDING', '待投递'
        RECORDED = 'RECORDED', '审计已登记'
        REVIEW = 'REVIEW', '待人工核对'

    event = models.OneToOneField(ClosureReturnEvent, on_delete=models.PROTECT, related_name='outbox')
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    audit_id = models.PositiveBigIntegerField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=200, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=['status', 'id'], name='closure_return_outbox_idx')]
        constraints = [
            models.CheckConstraint(condition=models.Q(status__in=['PENDING', 'RECORDED', 'REVIEW']),
                                   name='closure_return_outbox_status_valid'),
            models.CheckConstraint(condition=(
                models.Q(status='RECORDED', audit_id__isnull=False)
                | models.Q(status__in=['PENDING', 'REVIEW'], audit_id__isnull=True)
            ), name='closure_return_outbox_audit_pair'),
        ]


class IdempotencyKey(models.Model):
    """出账类写接口的幂等键（全站唯一的幂等落库位置）。

    为什么需要它
    ------------
    客户端在弱网下会自动重试 POST；提现、充值、打赏、下单这些**出账**接口
    一旦被重复执行，就是实打实的资金损失。数据库唯一约束是唯一可靠的去重手段
    —— 应用层的「先查再写」在并发下必然漏。

    使用约定（不得绕过）
    --------------------
    1. 键为 ``(account, request_id)``，其中 ``request_id`` 由客户端生成并透传；
    2. 出账写入前**必须**先调用 ``wallet.services.claim_idempotency_key``
       抢占该键，抢不到即判定为重复请求，直接拒绝，不得继续执行业务；
    3. 抢占动作必须与业务写入处于**同一个** ``transaction.atomic`` 块内，
       业务回滚时幂等键一并回滚，避免「键占了但钱没动」导致用户永久无法重试。

    ``scope`` 标注业务（如 ``withdraw`` / ``order.create``）并约束成功回执的恢复，
    **不参与**唯一约束 —— 同一个 request_id 在任何业务上都只允许用一次，
    这样客户端只要保证 UUID 不复用即可，无需理解后端的业务分区。
    """

    account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        related_name='idempotency_keys',
    )
    request_id = models.CharField(
        max_length=64,
        help_text='客户端生成的幂等键（client_request_id），建议 UUID hex',
    )
    scope = models.CharField(
        max_length=64, blank=True, default='',
        help_text='业务标注，仅用于排障，不参与唯一约束',
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    # 与资金事务同时写入；旧记录保持空值，不能从金额/时间猜测回执。
    request_fingerprint = models.CharField(max_length=64, blank=True, default='')
    response = models.JSONField(null=True, blank=True)

    class Meta:
        verbose_name = 'IdempotencyKey'
        verbose_name_plural = 'IdempotencyKeys'
        constraints = [
            models.UniqueConstraint(
                fields=['account', 'request_id'],
                name='uniq_idempotency_account_request',
            ),
        ]
        indexes = [
            models.Index(
                fields=['account', '-created_at'],
                name='idempotency_account_time_idx',
            ),
        ]

    def __str__(self):
        return f'{self.account_id}:{self.request_id}'


class SystemConfig(models.Model):
    """轻量键值配置表：后台可改的运行时参数（如平台抽成率）。"""

    key = models.CharField(max_length=64, unique=True, db_index=True)
    value = models.CharField(max_length=255, blank=True, default='')
    remark = models.CharField(max_length=255, blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'SystemConfig'
        verbose_name_plural = 'SystemConfigs'

    def __str__(self):
        return f"{self.key}={self.value}"


def new_wallet_coin_units(*, using=None):
    """Read the book unit for a new wallet on its owning physical database."""
    value = SystemConfig.objects.using(using).filter(key=WALLET_COIN_UNITS_KEY).values_list('value', flat=True).first()
    if value is None:
        return LEGACY_COIN_UNITS
    return submitted_coin_units(value)


class WalletBookWriteGate(models.Model):
    """Per-store admission and last pause request for wallet book conversion."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    paused = models.BooleanField(default=False)
    pause_request_id = models.CharField(max_length=64, blank=True, default='')

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name='wallet_book_write_gate_singleton'),
            models.CheckConstraint(condition=models.Q(paused=False) | ~models.Q(pause_request_id=''),
                                   name='wallet_book_pause_requires_request'),
        ]


class WalletBookPause(models.Model):
    """Remember each completed pause so delayed requests cannot pause a store again."""

    request_id = models.CharField(max_length=64, primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True)
    conversion_result = models.JSONField(null=True)
    resumed_at = models.DateTimeField(null=True)
    resumed_coin_units = models.PositiveSmallIntegerField(choices=COIN_UNIT_CHOICES, null=True)


def get_commission_rate():
    """返回当前平台抽成率（百分比，0-100 的整数）。

    优先读取 SystemConfig，未配置或非法时回落 settings.PLATFORM_COMMISSION_RATE。
    """
    default = getattr(settings, 'PLATFORM_COMMISSION_RATE', 20)
    config = SystemConfig.objects.filter(key=COMMISSION_RATE_KEY).first()
    if not config:
        return default
    try:
        rate = int(config.value)
    except (TypeError, ValueError):
        return default
    if rate < 0 or rate > 100:
        return default
    return rate


def compute_withdraw_tax(amount, tax_rate):
    """按税率计算提现税额（内部账务单位，四舍五入取整）。

    刻意不用内建 ``round``：它是「银行家舍入」（round-half-to-even），
    ``round(2.5) == 2``、``round(0.5) == 0``，且中间量走二进制浮点还会引入
    ``0.1 + 0.2 != 0.3`` 这类误差。税额是要对外解释的钱，必须用十进制
    ROUND_HALF_UP，保证「.5 一律进位」且结果可被人工用计算器复算。
    """
    if amount <= 0 or tax_rate <= 0:
        return 0
    tax = (Decimal(int(amount)) * Decimal(int(tax_rate)) / Decimal(100)).quantize(
        Decimal('1'), rounding=ROUND_HALF_UP,
    )
    # 税额不允许超过本金，避免异常税率配置击穿 actual_amount 的非负约束。
    return min(int(tax), int(amount))


def _get_int_config(key, default, *, minimum=0, maximum=None, lock=False):
    """读取一条整数型 SystemConfig，非法值一律回落默认值。

    Args:
        key: SystemConfig 主键名。
        default: 未配置或配置非法时的回落值。
        minimum: 允许的最小值（含）。
        maximum: 允许的最大值（含）；None 表示不设上限。
    """
    rows = SystemConfig.objects.filter(key=key).only('value')
    if lock:
        from stores.db import transaction
        if not transaction.get_connection().in_atomic_block:
            raise RuntimeError('通行证配置当前读须在持锁事务内执行')
        rows = rows.select_for_update()
    config = rows.first()
    return parse_int_config(config.value if config else None, default, minimum=minimum, maximum=maximum)


def parse_int_config(raw, default, *, minimum=0, maximum=None):
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if value < minimum:
        return default
    if maximum is not None and value > maximum:
        return default
    return value


def get_pass_daily_price(tier, *, lock=False):
    """返回指定通行证档位的日价（内部账务单位整数）。

    档位取值同 ``users.EscortProfile.PassTier``；空串代表「无通行证」。
    未配置时回落 ``DEFAULT_PASS_DAILY_PRICES``，保持与历史硬编码一致。
    """
    normalized = (tier or PASS_TIER_NONE).upper()
    default = DEFAULT_PASS_DAILY_PRICES.get(normalized, 0)
    return _get_int_config(
        f'{PASS_DAILY_PRICE_KEY_PREFIX}{normalized}', default, minimum=0, lock=lock,
    )


def get_pass_delay_seconds(tier):
    """返回指定通行证档位在公共单池中的可见延迟（秒）。

    档位越高延迟越短；空串（无通行证）延迟最长。未配置时回落
    ``DEFAULT_PASS_DELAY_SECONDS``，保持与历史硬编码一致。
    """
    normalized = (tier or '').upper()
    default = DEFAULT_PASS_DELAY_SECONDS.get(normalized)
    if default is None:
        default = DEFAULT_PASS_DELAY_SECONDS.get('', 300)
    key_tier = normalized or PASS_TIER_NONE
    return _get_int_config(
        f'{PASS_DELAY_SECONDS_KEY_PREFIX}{key_tier}', default, minimum=0,
    )


def get_platform_wallet(for_update=False):
    """返回平台系统账户的钱包，用于归集 shop_income（店铺/平台留存）。

    平台系统用户由数据迁移创建（禁止登录），其钱包由 post_save 信号自动建立。
    Args:
        for_update: 为 True 时对钱包行加锁（须在 transaction.atomic 内调用）。
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()
    user, created = User.objects.get_or_create(
        username=settings.PLATFORM_SYSTEM_USERNAME,
        defaults={
            'is_active': False,
            'is_staff': False,
            'is_superuser': False,
            'role': 'ADMIN',
            'nickname': '平台账户',
        },
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=['password'])
    qs = Wallet.objects.all()
    if for_update:
        qs = qs.select_for_update()
    wallet, _ = qs.get_or_create(user=user, defaults={'coin_units_per_coin': new_wallet_coin_units})
    return wallet


class ProviderReport(models.Model):
    """陪玩报单：平台订单完成后上传过程截图，历史数据兼容手工报单。"""

    class Status(models.TextChoices):
        DRAFT = 'DRAFT', '待提交'
        PENDING = 'PENDING', '待审核'
        APPROVED = 'APPROVED', '已通过'
        REJECTED = 'REJECTED', '已驳回'

    @property
    def can_withdraw(self):
        return self.status == self.Status.PENDING

    provider = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='provider_reports'
    )
    provider_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='provider_reports',
    )
    order = models.ForeignKey(
        'orders.Order', on_delete=models.CASCADE, null=True, blank=True,
        related_name='provider_reports',
    )
    game_name = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True, default='')
    amount = models.PositiveIntegerField()  # 报单浪花金额（内部账务单位）
    proof_image = models.ImageField(upload_to='reports/', blank=True, null=True)
    entry_image = models.ImageField(upload_to='reports/entry/', blank=True, null=True)
    completion_image = models.ImageField(upload_to='reports/completion/', blank=True, null=True)
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    commission_rate = models.PositiveSmallIntegerField(default=0)  # 审核时固化的抽成率快照(%)
    payout_amount = models.PositiveIntegerField(default=0)  # 审核通过陪玩实得浪花（内部账务单位）
    remark = models.CharField(max_length=255, blank=True, default='')
    audit_remark = models.CharField(max_length=255, blank=True, default='')
    auditor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='audited_reports',
    )
    auditor_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audited_reports',
    )
    transaction = models.ForeignKey(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    audited_at = models.DateTimeField(null=True, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'ProviderReport'
        verbose_name_plural = 'ProviderReports'
        constraints = [
            models.UniqueConstraint(
                fields=['provider', 'order'], name='uniq_provider_order_report',
            ),
            models.UniqueConstraint(
                fields=['provider_account', 'order'],
                name='uniq_provider_account_report',
            ),
            models.CheckConstraint(
                # 双陪均分可能产生 0 基数；只允许关联订单的履约报单为 0。
                condition=models.Q(amount__gt=0) | models.Q(amount=0, order__isnull=False),
                name='provider_report_amount_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(commission_rate__range=(0, 100)),
                name='provider_report_rate_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(payout_amount__lte=models.F('amount')),
                name='provider_report_payout_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=['DRAFT', 'PENDING', 'APPROVED', 'REJECTED']),
                name='provider_report_status_valid',
            ),
        ]
        indexes = [
            models.Index(
                fields=['provider_account', 'status', '-created_at'],
                name='report_account_status_idx',
            ),
            models.Index(
                fields=['status', '-created_at'],
                name='report_status_time_idx',
            ),
        ]

    def __str__(self):
        return f"报单#{self.pk} {self.game_name} {self.amount / 10:g}{current_currency_name()} [{self.status}]"


class ProviderReportImage(models.Model):
    """报单战绩截图；一份报单允许上传多张。"""

    report = models.ForeignKey(ProviderReport, on_delete=models.CASCADE, related_name='result_images')
    image = models.ImageField(upload_to='reports/results/')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']


class WithdrawRequest(models.Model):
    """提现申请：陪玩发起，后台审核。

    申请时冻结资金（balance 减、frozen_amount 加），并创建 PENDING 流水。
    审核通过：扣除冻结（实际打款）、流水转 SUCCESS。
    审核驳回：解冻并退还可用余额、流水转 FAILED。
    """

    class Status(models.TextChoices):
        PENDING = 'PENDING', '待审核'
        APPROVED = 'APPROVED', '已通过'
        REJECTED = 'REJECTED', '已驳回'
        STORE_APPROVED = 'STORE_APPROVED', '门店初审通过'
        PLATFORM_APPROVED = 'PLATFORM_APPROVED', '平台终审通过，待打款'
        PAYMENT_UNKNOWN = 'PAYMENT_UNKNOWN', '打款结果待核实'
        PAID = 'PAID', '已打款'
        CANCELLED = 'CANCELLED', '已取消'

    class PayeeMethod(models.TextChoices):
        WECHAT = 'WECHAT', '微信'
        ALIPAY = 'ALIPAY', '支付宝'
        BANK = 'BANK', '银行卡'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='withdraw_requests',
        null=True, blank=True,
    )
    account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='withdraw_requests',
    )
    account_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    coin_units_per_coin = models.PositiveSmallIntegerField(default=LEGACY_COIN_UNITS, choices=COIN_UNIT_CHOICES)
    amount = models.PositiveBigIntegerField()  # 提现浪花（本笔申请的账务单位）
    tax_rate = models.PositiveIntegerField(
        default=0, help_text='申请时快照的提现税率（百分比，0-100）',
    )
    tax_amount = models.PositiveBigIntegerField(
        default=0, help_text='按税率计算的税额（内部账务单位）',
    )
    actual_amount = models.PositiveBigIntegerField(
        default=0, help_text='扣费后净额，包含不足人民币一分的余额（本笔申请的账务单位）',
    )
    payee_method = models.CharField(max_length=20, choices=PayeeMethod.choices)
    payee_account = models.CharField(max_length=100)  # 收款账号
    payee_name = models.CharField(max_length=50)  # 收款人姓名
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    workflow_version = models.PositiveSmallIntegerField(default=1, help_text='1: 历史单级审核；2: 门店初审及平台财务终审')
    platform_reviewer_id = models.UUIDField(null=True, blank=True)
    platform_reviewed_at = models.DateTimeField(null=True, blank=True)
    platform_payer_id = models.UUIDField(null=True, blank=True)
    payout_recorded_at = models.DateTimeField(null=True, blank=True)
    remark = models.CharField(max_length=255, blank=True, default='')
    audit_remark = models.CharField(max_length=255, blank=True, default='')
    payout_reference = models.CharField(
        max_length=100, blank=True, default='',
        help_text='实际打款的渠道流水号或人工转账凭证编号',
    )
    paid_at = models.DateTimeField(null=True, blank=True)
    claimed_by_account = models.ForeignKey(
        'club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, blank=True,
        related_name='claimed_withdrawals',
        help_text='先领取后线下打款，仅领取人可审核',
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    auditor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='audited_withdrawals',
    )
    auditor_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='audited_withdrawals',
    )
    transaction = models.ForeignKey(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    tail_return_transaction = models.OneToOneField(
        Transaction, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    audited_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'WithdrawRequest'
        verbose_name_plural = 'WithdrawRequests'
        indexes = [
            models.Index(
                fields=['account', 'status', '-created_at'],
                name='withdraw_account_status_idx',
            ),
            models.Index(
                fields=['status', '-created_at'],
                name='withdraw_status_time_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(coin_units_per_coin__in=[10, 100]), name='withdraw_coin_unit_valid'),
            models.CheckConstraint(
                condition=models.Q(user__isnull=False) | models.Q(account__isnull=False),
                name='withdraw_has_owner',
            ),
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name='withdraw_amount_positive',
            ),
            models.CheckConstraint(
                condition=models.Q(tax_rate__range=(0, 100)),
                name='withdraw_tax_rate_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(tax_amount__lte=models.F('amount')),
                name='withdraw_tax_amount_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(
                    actual_amount=models.F('amount') - models.F('tax_amount')
                ),
                name='withdraw_actual_amount_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=['PENDING', 'APPROVED', 'REJECTED', 'STORE_APPROVED',
                                               'PLATFORM_APPROVED', 'PAYMENT_UNKNOWN', 'PAID', 'CANCELLED']),
                name='withdraw_status_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(payee_method__in=['WECHAT', 'ALIPAY', 'BANK']),
                name='withdraw_payee_method_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        # actual_amount 是 amount 与 tax_amount 的派生快照，统一在模型层计算，
        # 避免后台脚本、管理命令或测试绕过 API serializer 时写入不一致数据。
        self.actual_amount = self.amount - self.tax_amount
        update_fields = kwargs.get('update_fields')
        if update_fields and {'amount', 'tax_amount'} & set(update_fields):
            kwargs['update_fields'] = set(update_fields) | {'actual_amount'}
        super().save(*args, **kwargs)

    def __str__(self):
        owner = self.account if self.account_id else self.user
        return f"提现#{self.pk} {owner.username if owner else ''} {self.amount // self.coin_units_per_coin}{current_currency_name()} [{self.status}]"

    @property
    def payout_fen(self):
        return coin_cash_parts(self.actual_amount, self.coin_units_per_coin)[0]

    @property
    def retained_hundredths(self):
        return coin_cash_parts(self.actual_amount, self.coin_units_per_coin)[1]

    def frozen_amount_in(self, wallet_units):
        return convert_coin_units(self.amount, self.coin_units_per_coin, wallet_units)


class WithdrawalRelease(models.Model):
    """Actual return of one unpaid withdrawal's frozen balance."""
    withdrawal = models.OneToOneField(WithdrawRequest, on_delete=models.PROTECT, related_name='release')
    wallet = models.ForeignKey(Wallet, on_delete=models.PROTECT, related_name='+')
    original_transaction = models.OneToOneField(Transaction, on_delete=models.PROTECT, related_name='+')
    coin_units_per_coin = models.PositiveSmallIntegerField(default=LEGACY_COIN_UNITS, choices=COIN_UNIT_CHOICES)
    amount = models.PositiveBigIntegerField()
    balance_before = models.BigIntegerField()
    balance_after = models.BigIntegerField()
    frozen_before = models.BigIntegerField()
    frozen_after = models.BigIntegerField()
    actor_kind = models.CharField(max_length=12, choices=[('OWNER', '本人'), ('STORE', '门店'), ('PLATFORM', '平台')])
    actor_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
                                      null=True, blank=True, related_name='+')
    platform_actor_id = models.UUIDField(null=True, blank=True)
    reason = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(coin_units_per_coin__in=[10, 100]), name='withdraw_release_coin_unit_valid'),
            models.CheckConstraint(condition=models.Q(amount__gt=0), name='withdraw_release_amount_positive'),
            models.CheckConstraint(condition=models.Q(balance_after=models.F('balance_before') + models.F('amount')),
                                   name='withdraw_release_balance_valid'),
            models.CheckConstraint(condition=models.Q(frozen_before=models.F('frozen_after') + models.F('amount')),
                                   name='withdraw_release_frozen_valid'),
            models.CheckConstraint(condition=(
                models.Q(actor_kind__in=['OWNER', 'STORE'], actor_account__isnull=False, platform_actor_id__isnull=True)
                | models.Q(actor_kind='PLATFORM', actor_account__isnull=True, platform_actor_id__isnull=False)),
                name='withdraw_release_actor_valid'),
        ]


class WithdrawalPlatformEvent(models.Model):
    """门店库内的持久事实，不把平台账号误作门店员工外键。"""
    withdrawal = models.ForeignKey(WithdrawRequest, on_delete=models.PROTECT, related_name='platform_events')
    platform_actor_id = models.UUIDField()
    actor_name = models.CharField(max_length=150)
    action = models.CharField(max_length=32)
    request_id = models.CharField(max_length=64)
    request_fingerprint = models.CharField(max_length=64)
    from_status = models.CharField(max_length=20)
    to_status = models.CharField(max_length=20)
    detail = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['platform_actor_id', 'request_id'], name='withdraw_platform_request_unique')]


class WithdrawalAccount(models.Model):
    """陪玩保存的收款资料；提现申请另存快照，不引用可变字段。"""
    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.CASCADE,
                                related_name='withdrawal_accounts')
    business_cycle = models.PositiveIntegerField(editable=False)
    payee_method = models.CharField(max_length=20, choices=WithdrawRequest.PayeeMethod.choices)
    payee_account = models.CharField(max_length=100)
    payee_name = models.CharField(max_length=50)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['payee_method']
        constraints = [
            models.UniqueConstraint(fields=['account', 'business_cycle', 'payee_method'], name='withdraw_cycle_method_unique'),
            models.CheckConstraint(condition=models.Q(payee_method__in=['WECHAT', 'ALIPAY', 'BANK']),
                                   name='saved_payee_method_valid'),
            models.CheckConstraint(condition=models.Q(version__gte=1), name='saved_payee_version_positive'),
        ]


class RechargeRecord(models.Model):
    """企微充值记录：按 1:10 兑换规则录入浪花，可附带赠送浪花。

    实充与赠送各落一条对应流水（TOPUP / GIFT），并累加进钱包统计字段。
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='recharge_records', null=True, blank=True
    )
    account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='recharge_records',
    )
    account_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    amount = models.PositiveBigIntegerField()  # 本金流水使用的单位
    gift_amount = models.PositiveBigIntegerField(default=0)  # 沿用原本金单位
    bonus_snapshot = models.JSONField(null=True, blank=True, editable=False)  # 新规则档位及计算快照；历史不补造
    trade_no = models.CharField(
        max_length=64, blank=True, default='',
        help_text='第三方交易/转账流水号，用于对账溯源',
    )
    receipt_key = models.CharField(max_length=64, null=True, blank=True, unique=True, editable=False)
    receipt_fingerprint = models.CharField(max_length=64, null=True, blank=True, editable=False)
    proof_image = models.ImageField(
        upload_to='recharges/', blank=True, null=True,
        help_text='充值凭证截图（转账/收款截图）',
    )
    remark = models.CharField(max_length=255, blank=True, default='')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='operated_recharges',
    )
    operator_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='operated_recharges',
    )
    recharge_tx = models.ForeignKey(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    gift_tx = models.ForeignKey(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'RechargeRecord'
        verbose_name_plural = 'RechargeRecords'
        indexes = [
            models.Index(
                fields=['account', '-created_at'],
                name='recharge_account_time_idx',
            ),
            models.Index(
                fields=['trade_no'],
                name='recharge_trade_no_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(user__isnull=False) | models.Q(account__isnull=False), name='recharge_has_owner'),
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name='recharge_amount_positive',
            ),
        ]

    @property
    def total_amount(self) -> int:
        return self.amount + self.gift_amount

    @property
    def coin_units_per_coin(self) -> int:
        return self.recharge_tx.coin_units_per_coin if self.recharge_tx_id else LEGACY_COIN_UNITS

    @property
    def paid_fen(self):
        tx = self.recharge_tx
        if not tx or tx.tx_type != Transaction.TxType.TOPUP or tx.amount != self.amount or tx.status != Transaction.Status.SUCCESS:
            return None
        fen, tail = coin_cash_parts(self.amount, self.coin_units_per_coin)
        return fen if not tail else None

    def __str__(self):
        return (
            f"企微充值#{self.pk} {(self.account if self.account_id else self.user).username} "
            f"充值{self.amount // self.coin_units_per_coin}{current_currency_name()}，"
            f"到账{self.total_amount // self.coin_units_per_coin}{current_currency_name()}"
        )


class RechargeGiftApproval(models.Model):
    """Approval and final credit of a deviation from the prepaid bonus."""
    class Status(models.TextChoices):
        PENDING = 'PENDING', '待审批'
        APPROVED = 'APPROVED', '已通过'
        REJECTED = 'REJECTED', '已驳回'

    recharge = models.OneToOneField(RechargeRecord, on_delete=models.PROTECT, related_name='gift_approval')
    standard_amount = models.PositiveBigIntegerField()
    requested_amount = models.PositiveBigIntegerField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    decision_reason = models.CharField(max_length=255, blank=True, default='')
    decided_by = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(status__in=['PENDING', 'APPROVED', 'REJECTED']),
                                               name='recharge_gift_approval_status_valid')]


class DisposeRecord(models.Model):
    """奖励罚款记录：后台对陪玩进行奖励或罚款，直接影响其钱包余额。"""

    class DisposeType(models.TextChoices):
        REWARD = 'REWARD', '奖励'
        PENALTY = 'PENALTY', '罚款'

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='dispose_records'
    )
    account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='dispose_records',
    )
    dispose_type = models.CharField(
        max_length=16, choices=DisposeType.choices, db_index=True
    )
    amount = models.PositiveBigIntegerField()  # 奖励或罚款金额，保留原流水单位
    coin_units_per_coin = models.PositiveSmallIntegerField(default=LEGACY_COIN_UNITS, choices=COIN_UNIT_CHOICES)
    reason = models.CharField(max_length=255, blank=True, default='')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='operated_disposes',
    )
    operator_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='operated_disposes',
    )
    transaction = models.ForeignKey(
        Transaction, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'DisposeRecord'
        verbose_name_plural = 'DisposeRecords'
        indexes = [
            models.Index(
                fields=['account', 'dispose_type', '-created_at'],
                name='dispose_account_type_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name='dispose_amount_positive',
            ),
            models.CheckConstraint(
                condition=models.Q(dispose_type__in=['REWARD', 'PENALTY']),
                name='dispose_type_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(coin_units_per_coin=10) | models.Q(coin_units_per_coin=100, transaction__isnull=False),
                name='dispose_coin_unit_valid',
            ),
        ]

    def __str__(self):
        return f"{self.get_dispose_type_display()}#{self.pk} {self.user.username} {self.amount // self.coin_units_per_coin}{current_currency_name()}"


from .cash_deposit_models import CashDepositTopup  # noqa: E402,F401
from .deposit_payment_models import DepositPaymentSnapshot  # noqa: E402,F401
from .deposit_application_models import DepositRefundApplication  # noqa: E402,F401
from .precise_deposit_models import PreciseEarningsDeposit  # noqa: E402,F401
from .refund_deposit_models import RefundDepositCashRepayment, RefundDepositDeficit, RefundDepositIncomeApplication, RefundDepositRepayment  # noqa: E402,F401
from .refund_deposit_models import RefundDepositRecoveryPermit  # noqa: E402,F401
from .wechat_recharge_models import (  # noqa: E402,F401
    WeChatRechargeClosureRefund, WeChatRechargeExternalRefund, WeChatRechargeIntent, WeChatRechargeReceipt,
)
from .wechat_recharge_models import WeChatRechargeRefundRequest  # noqa: E402,F401
from .store_card_models import BossCard, PrepaidCardProduct, StoreCardReceipt, StoreReceiptClaim  # noqa: E402,F401
from .store_card_cash_proof import StoreCardCashProof  # noqa: E402,F401
from .store_card_issuance import StoreCardIssuancePolicy  # noqa: E402,F401
from .store_card_funding import StoreCardCredit  # noqa: E402,F401
from .store_card_perk_models import StoreCardPerk, StoreCardPerkEvent  # noqa: E402,F401
from .store_card_bank import StoreCardBankEntry, StoreCardPurchaseOrder  # noqa: E402,F401
from .store_card_payment import StoreCardOrderPayment, StoreCardOrderReturn  # noqa: E402,F401
from .store_card_refund_models import StoreCardRefundCase, StoreCardRefundEvent  # noqa: E402,F401
from .closure_asset_models import (  # noqa: E402,F401
    StoreClosureAssetDisposal, StoreClosureBenefitGrantDisposal,
    StoreClosurePayrollConfirmation, StoreClosureRightsConfirmation,
)
