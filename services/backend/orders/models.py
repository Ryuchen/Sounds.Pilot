import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from stores.context import current_currency_name


def default_settlement_mode():
    return getattr(settings, 'ORDER_SETTLEMENT_MODE', 'REPORT_APPROVAL')


class PaymentRuleVersion(models.Model):
    """Append-only store configuration. A revision can have only one successor."""
    previous = models.PositiveBigIntegerField(unique=True)
    policy = models.JSONField()
    actor_id = models.PositiveBigIntegerField()
    actor_cycle = models.PositiveIntegerField()
    request_id = models.UUIDField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)


class OrderTimeoutConfig(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    minutes = models.PositiveSmallIntegerField(default=30, validators=[MinValueValidator(1), MaxValueValidator(1440)])
    revision = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name='order_timeout_config_singleton'),
            models.CheckConstraint(condition=models.Q(minutes__range=(1, 1440)), name='order_timeout_config_range'),
        ]


class OrderTimeoutConfigHistory(models.Model):
    operator_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.SET_NULL, null=True, related_name='+')
    operator_name = models.CharField(max_length=150, blank=True, default='')
    previous_minutes = models.PositiveSmallIntegerField()
    minutes = models.PositiveSmallIntegerField()
    revision = models.PositiveIntegerField(unique=True)
    created_at = models.DateTimeField(auto_now_add=True)


class ProviderDispatchLock(models.Model):
    """每名打手一个派单互斥行，生命周期与业务账号一致。"""

    account = models.OneToOneField(
        'club_accounts.ClubAccount', on_delete=models.CASCADE,
        primary_key=True, related_name='dispatch_lock',
    )


class GameCategory(models.Model):
    """游戏类目字典：具体游戏（王者荣耀、和平精英等），供服务项下拉选择。"""

    name = models.CharField(max_length=50, unique=True)
    icon = models.ImageField(
        upload_to='game_categories/',
        blank=True,
        null=True,
        verbose_name='图标',
        help_text='游戏图标，建议使用正方形图片；未上传时前端展示默认图标',
    )
    remark = models.CharField(max_length=255, blank=True, default='')
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sort_order', 'id']

    def __str__(self):
        return self.name


class GameCommissionProfile(models.Model):
    """Explicit store-local game identity and draft commission rules."""

    class Game(models.TextChoices):
        DELTA = 'DELTA', '三角洲行动'
        VALORANT = 'VALORANT', '瓦罗兰特'
        LEAGUE = 'LEAGUE', '英雄联盟'

    game_category = models.OneToOneField(GameCategory, on_delete=models.PROTECT,
        related_name='commission_profile')
    game = models.CharField(max_length=12, choices=Game.choices, unique=True)
    rules = models.JSONField(default=dict)
    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(game__in=['DELTA', 'VALORANT', 'LEAGUE']), name='game_commission_game_valid'),
            models.CheckConstraint(condition=models.Q(version__gte=1), name='game_commission_version_positive'),
        ]


class ServiceCategory(models.Model):
    """分类字典：服务性质（陪玩服务/礼品套餐等），is_gift 标记是否礼物类。"""

    name = models.CharField(max_length=50, unique=True)
    order_kind = models.CharField(max_length=16, blank=True, default='', choices=[('', '其他'), ('GUARD', '护航'), ('COMPANION', '陪玩'), ('GRIND', '代肝'), ('RANK', '上分')])
    is_gift = models.BooleanField(default=False, help_text='是否礼物类：影响看板礼物/游戏流水拆分')
    remark = models.CharField(max_length=255, blank=True, default='')
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sort_order', 'id']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.order_kind and not self.is_gift:
            self.order_kind = {'护航':'GUARD','陪玩':'COMPANION','陪玩单':'COMPANION','代肝':'GRIND','上分':'RANK'}.get(self.name, '')
        super().save(*args, **kwargs)


class Gameplay(models.Model):
    class Kind(models.TextChoices):
        STANDARD = 'STANDARD', '普通玩法'
        ROULETTE = 'ROULETTE', '转盘单'

    name = models.CharField(max_length=40, unique=True)
    code = models.SlugField(max_length=40, unique=True)
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.STANDARD)
    subtitle = models.CharField(max_length=100, blank=True, default='')
    cover_url = models.URLField(blank=True, default='')
    theme = models.CharField(max_length=20, default='roulette', choices=[
        (v, v) for v in ['roulette', 'experience', 'companion', 'fun', 'mission', 'extraction', 'prison', 'custom']
    ])
    rules = models.TextField(blank=True, default='')
    details_html = models.TextField(blank=True, default='', help_text='价目下方的玩法富文本；商品可单独覆盖')
    is_archived = models.BooleanField(default=False, db_index=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sort_order', 'id']

    def __str__(self):
        return self.name


class ServiceItem(models.Model):
    commission_override = models.BooleanField(default=False, help_text='显式自定义抽成；关闭时沿用原自动规则')
    commission_type = models.CharField(max_length=10, choices=[('PERCENT','百分比'),('FIXED','整单固定金额')], default='PERCENT')
    commission_fixed = models.PositiveIntegerField(default=0, validators=[MaxValueValidator(2147483647)], help_text='整笔订单只扣一次；内部账务单位')
    class CommissionPolicy(models.TextChoices):
        LEGACY = 'LEGACY', '原有抽成规则'
        EXPERIENCE = 'EXPERIENCE', '体验单：低于100元抽3元，100元及以上抽10%'
        COMPANION = 'COMPANION', '陪玩单：20%'
        REGULAR = 'REGULAR', '常规单：陪玩等级抽成'
        FUN = 'FUN', '趣味单：陪玩等级抽成'

    class ExperienceKind(models.TextChoices):
        NONE = '', '普通服务'
        NEW_FIRST = 'NEW_FIRST', '新客首单'
        NEW_VALUE = 'NEW_VALUE', '新客超值'
        DAILY = 'DAILY', '每日一单'
        DAILY_VALUE = 'DAILY_VALUE', '每日超值'

    experience_kind = models.CharField(max_length=16, choices=ExperienceKind.choices, blank=True, default='')
    allows_discount_coupons = models.BooleanField(default=False, help_text='仅开启的普通服务可使用折扣券')
    service_type = models.CharField(max_length=20, default='REGULAR', choices=[('REGULAR', '常规单'), ('ACTIVITY_LIMITED', '活动限定单'), ('PROMOTIONAL', '促销单'), ('COMPANION', '陪玩单'), ('EXPERIENCE', '体验单')])
    benefit_kind = models.CharField(max_length=20, blank=True, default='', choices=[('', '无'), ('COMPANION_HOUR', '小时陪玩'), ('SAFEBOX_33', '33安全箱代肝主套餐')])
    commission_policy = models.CharField(max_length=12, choices=CommissionPolicy.choices, default=CommissionPolicy.LEGACY)
    provider_kind = models.CharField(max_length=12, blank=True, default='', db_default='', choices=[('','未配置'),('GUARD','护航'),('COMPANION','陪玩'),('GRIND','代肝'),('RANK','上分')])
    provider_grade = models.CharField(max_length=16, blank=True, default='', db_default='', choices=[('','不限档位'),('ENTERTAINMENT','娱乐'),('TECHNICAL','技术'),('MASTER','大师'),('KING','王者'),('LEGEND','传奇'),('GLORY','荣耀'),('STAR','明星'),('OPEN','不分档')])
    class PurchaseMode(models.TextChoices):
        DIRECT = 'DIRECT', '直接下单'
        CONSULT = 'CONSULT', '客服确认'

    class Platform(models.TextChoices):
        MOBILE = 'MOBILE', '手游'
        PC = 'PC', '端游'

    class SecurityLevel(models.TextChoices):
        CONFIDENTIAL = 'CONFIDENTIAL', '机密'
        TOP_SECRET = 'TOP_SECRET', '绝密'
        ANY = 'ANY', '不限难度'

    catalog_key = models.CharField(max_length=100, unique=True, null=True, blank=True)
    catalog_source = models.TextField(blank=True, default='')
    catalog_family = models.CharField(max_length=100, blank=True, default='', help_text='同一游戏、目录下相同名称的玩法合并展示')
    catalog_variant = models.CharField(max_length=150, blank=True, default='', help_text='玩法详情内的套餐档位名称')
    price_unit = models.CharField(max_length=20, default='份')
    billing_provider_count = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(2)], help_text='每人计价的双陪套餐为2；已含全部陪玩的总价为1')
    fulfillment_provider_count = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(2)], help_text='服务实际履约陪玩人数')
    gift_naming_days = models.PositiveIntegerField(default=0, validators=[MaxValueValidator(3650)], help_text='每件礼物累计的冠名天数，0 表示无冠名权益')
    gift_festival = models.CharField(max_length=40, blank=True, default='', help_text='节日限定标识；为空表示常规礼物')
    gift_starts_at = models.DateTimeField(null=True, blank=True)
    gift_ends_at = models.DateTimeField(null=True, blank=True)
    is_addon = models.BooleanField(default=False, help_text='须关联主订单的加仓、升级或其他附加费用')
    room_enabled = models.BooleanField(default=False, help_text='付款且陪玩安排完成后创建通用订单房间')
    purchase_mode = models.CharField(max_length=10, choices=PurchaseMode.choices, default=PurchaseMode.DIRECT)
    purchase_note = models.CharField(max_length=255, blank=True, default='')

    gameplay = models.ForeignKey(Gameplay, null=True, blank=True, on_delete=models.PROTECT, related_name='services')
    platform = models.CharField(max_length=10, choices=Platform.choices, blank=True, default='')
    security_level = models.CharField(max_length=15, choices=SecurityLevel.choices, blank=True, default='')
    rules = models.TextField(blank=True, default='')
    details_html = models.TextField(blank=True, default='', help_text='当前价目玩法详情；留空使用所属玩法的富文本')
    rules_images = models.JSONField(default=list, blank=True)
    introduction_images = models.JSONField(default=list, blank=True, help_text='玩法简介广告，与完整履约规则分别展示')
    roulette_pool = models.JSONField(default=list, blank=True)
    name = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True, default='')
    price = models.PositiveIntegerField()  # 浪花价格（内部账务单位）
    game_category = models.ForeignKey(
        GameCategory, on_delete=models.PROTECT, null=True, blank=True,
        related_name='service_items',
    )
    service_category = models.ForeignKey(
        ServiceCategory, on_delete=models.PROTECT, null=True, blank=True,
        related_name='service_items',
    )
    # 要求陪玩档位：仅档位 >= 此档位的陪玩可接单/被派单；null 表示不限档位。
    # 档位高低以 EscortLevel.sort_order 比较（值越大档位越高）。
    required_level = models.ForeignKey(
        'users.EscortLevel', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='required_service_items',
    )
    # 平台抽成率(%)：null 表示未单独配置，下单时回落全局 SystemConfig
    commission_rate = models.PositiveSmallIntegerField(
        null=True, blank=True, validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    cover_url = models.URLField(blank=True, default='')
    images = models.JSONField(default=list, blank=True)
    highlights = models.JSONField(default=list, blank=True)
    sort_order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['sort_order', 'id']
        indexes = [
            models.Index(
                fields=['is_active', 'sort_order', 'id'],
                name='svc_item_active_sort_idx',
            ),
            models.Index(
                fields=['game_category', 'is_active', 'sort_order'],
                name='svc_item_game_active_idx',
            ),
            models.Index(
                fields=['service_category', 'is_active', 'sort_order'],
                name='svc_item_type_active_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(commission_type__in=['PERCENT','FIXED']), name='service_commission_type_valid'),
            models.CheckConstraint(
                condition=models.Q(price__gt=0),
                name='svc_item_price_positive',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(commission_rate__isnull=True)
                    | models.Q(commission_rate__range=(0, 100))
                ),
                name='svc_item_commission_valid',
            ),
        ]

    def __str__(self):
        return f"{self.name} - {self.price / 10:g}{current_currency_name()}"


class ServiceFavorite(models.Model):
    """老板收藏的服务。"""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='service_favorites'
    )
    account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='service_favorites',
    )
    service = models.ForeignKey(
        ServiceItem, on_delete=models.CASCADE, related_name='favorited_by'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('user', 'service')
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['account', 'service'],
                name='uniq_favorite_account_service',
            ),
        ]
        indexes = [
            models.Index(
                fields=['account', '-created_at'],
                name='favorite_account_time_idx',
            ),
        ]

    def __str__(self):
        return f"Favorite<{self.user_id} - {self.service_id}>"


class Order(models.Model):
    class SettlementMode(models.TextChoices):
        COMPLETION = 'COMPLETION', '完成服务结算'
        REPORT_APPROVAL = 'REPORT_APPROVAL', '报单审核后结算'

    class Status(models.TextChoices):
        PENDING = 'PENDING', '待接单'
        GRABBED = 'GRABBED', '已接单'
        IN_SERVICE = 'IN_SERVICE', '服务中'
        COMPLETED = 'COMPLETED', '已完成'
        CANCELLED = 'CANCELLED', '已取消'

    class PaymentStatus(models.TextChoices):
        UNPAID = 'UNPAID', '未支付'
        PAID = 'PAID', '已支付'
        REFUNDED = 'REFUNDED', '已退款'
        PARTIALLY_REFUNDED = 'PARTIALLY_REFUNDED', '部分退款'

    class EscortMode(models.TextChoices):
        SINGLE = 'SINGLE', '单陪'
        DOUBLE = 'DOUBLE', '双陪'

    class DispatchRoute(models.TextChoices):
        PUBLIC = 'PUBLIC', '公开接单'
        STAFF = 'STAFF', '客服派单'

    # 终态：进入后不可再转换
    PAID_STATES = (PaymentStatus.PAID, PaymentStatus.PARTIALLY_REFUNDED)
    PAYMENT_HISTORY_STATES = (*PAID_STATES, PaymentStatus.REFUNDED)
    TERMINAL_STATUSES = {Status.COMPLETED, Status.CANCELLED}

    # 单个陪玩同时进行中订单（已接单 + 服务中）的数量上限
    MAX_CONCURRENT_ORDERS = 3

    business_cycle = models.PositiveIntegerField(default=1, editable=False)
    experience_kind = models.CharField(max_length=16, blank=True, default='', editable=False)
    is_gift_snapshot = models.BooleanField(default=False, editable=False)
    gift_category_id_snapshot = models.PositiveBigIntegerField(null=True, blank=True, editable=False, db_index=True)
    gift_provider_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    room_required_snapshot = models.BooleanField(null=True, blank=True, editable=False)
    required_provider_count = models.PositiveSmallIntegerField(
        null=True, blank=True, editable=False,
        validators=[MinValueValidator(1), MaxValueValidator(2)],
        help_text='新订单成交时需要的陪玩人数；历史订单为空，不从后改目录补推',
    )
    report_ready_at = models.DateTimeField(null=True, blank=True, editable=False)
    consumption_ready_at = models.DateTimeField(null=True, blank=True, db_index=True, editable=False)
    consumption_confirmed_at = models.DateTimeField(null=True, blank=True, editable=False)
    order_no = models.CharField(max_length=32, unique=True, blank=True, default='', db_index=True)
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='placed_orders', null=True, blank=True)
    provider = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='received_orders')
    customer_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='placed_orders',
    )
    provider_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='received_orders',
    )
    service = models.ForeignKey(ServiceItem, on_delete=models.PROTECT)
    source_order = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='tip_orders',
    )
    support_contact = models.ForeignKey(
        'support.SupportContactCard', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='orders',
    )
    support_contact_name_snapshot = models.CharField(max_length=50, blank=True, default='')
    responsible_staff = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
                                          null=True, blank=True, related_name='responsible_orders')
    class ProviderGender(models.TextChoices):
        ANY = 'ANY', '不限'
        MALE = 'MALE', '男陪'
        FEMALE = 'FEMALE', '女陪'

    provider_gender = models.CharField(max_length=6, choices=ProviderGender.choices, default=ProviderGender.ANY, db_default=ProviderGender.ANY)
    amount = models.PositiveIntegerField()
    game_rounds = models.PositiveIntegerField(default=1)
    customer_phone_snapshot = models.CharField(max_length=20, blank=True, default='')
    dispatch_route = models.CharField(max_length=6, choices=DispatchRoute.choices, default=DispatchRoute.PUBLIC, db_default=DispatchRoute.PUBLIC, editable=False)
    requires_boss_selection = models.BooleanField(default=False)
    provider_name_snapshot = models.CharField(max_length=50, blank=True, default='')
    provider_requirement_snapshot = models.JSONField(default=dict, db_default={}, blank=True)
    game_commission_snapshot = models.JSONField(default=dict, db_default={}, blank=True)
    gameplay_snapshot = models.JSONField(default=dict, blank=True)
    roulette_result = models.JSONField(default=dict, blank=True)
    service_name_snapshot = models.CharField(max_length=100, blank=True, default='')
    unit_price_snapshot = models.PositiveIntegerField(default=0)
    price_unit_snapshot = models.CharField(max_length=20, blank=True, default='', editable=False)
    # 浪花计价明细（下单时以内部账务单位落库）
    original_amount = models.PositiveIntegerField(default=0)  # 原价：单价×局数
    boss_discount = models.PositiveIntegerField(default=0)  # 老板VIP折扣额
    promo_discount = models.PositiveIntegerField(default=0)  # 活动折扣额
    coupon_discount = models.PositiveIntegerField(default=0)  # 优惠券抵扣额
    promotion = models.ForeignKey(
        'promotions.Promotion', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='orders',
    )  # 命中的促销活动快照
    # 浪花拆账字段（下单时按服务抽成率计算并以内部账务单位落库）
    commission_type = models.CharField(max_length=10, choices=[('PERCENT','百分比'),('FIXED','整单固定金额')], default='PERCENT')
    commission_fixed = models.PositiveIntegerField(default=0, validators=[MaxValueValidator(2147483647)])  # 整单总扣额快照；旧逐人固定记录不回填
    commission_override = models.BooleanField(default=False)  # 自定义比例须独立于资格档位冻结
    commission_source = models.CharField(max_length=32, blank=True, default='')
    commission_rate = models.PositiveSmallIntegerField(default=0, null=True)  # 待分配时尚无本人抽成
    commission_allocation_pending = models.BooleanField(default=False)
    commission_policy = models.CharField(max_length=12, choices=ServiceItem.CommissionPolicy.choices, default='LEGACY')
    income_hold_hours = models.PositiveSmallIntegerField(default=0)
    gift_aftersale_hours = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    gift_freeze_hours = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    gift_vip_enabled_snapshot = models.BooleanField(null=True, blank=True, editable=False)
    gift_points_snapshot = models.JSONField(null=True, blank=True, editable=False)
    # NULL identifies legacy service payments, whose original source and
    # benefit terms must not be retroactively reconstructed.
    wallet_split_snapshot = models.TextField(null=True, editable=False)
    funding_terms = models.JSONField(null=True, blank=True, editable=False)
    funding_confirmation = models.JSONField(null=True, blank=True, editable=False)
    funding_benefits_resolved_at = models.DateTimeField(null=True, blank=True, editable=False)
    funding_award_refunded_principal = models.PositiveIntegerField(null=True, blank=True, editable=False)
    service_aftersale_hours = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    service_freeze_hours = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    service_clock_version = models.PositiveIntegerField(null=True, blank=True, editable=False)
    service_deposit_percent = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    provider_income = models.PositiveIntegerField(default=0, null=True)  # 待分配时未知
    # Verified external store funding reserved for this order's settlement.
    settlement_store_funding = models.PositiveIntegerField(default=0)
    # Net add-on cash available to support the main order's combined settlement.
    settlement_addon_contribution = models.PositiveIntegerField(default=0)
    inviter = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='referred_orders',
    )  # 下单老板的推荐人快照
    inviter_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='referred_orders',
    )
    inviter_commission = models.PositiveIntegerField(default=0)  # 推荐人分佣
    inviter_commission_rate_snapshot = models.PositiveSmallIntegerField(default=0)
    shop_income = models.PositiveIntegerField(default=0, null=True)  # 待分配时未知
    # 老板下单时填写的游戏账号资料（结构化落库，供陪玩端与后台读取）
    game_region = models.CharField(max_length=50, blank=True, default='')
    game_nickname = models.CharField(max_length=50, blank=True, default='')
    game_uid = models.CharField(max_length=50, blank=True, default='')
    remark = models.CharField(max_length=255, blank=True, default='')
    payment_status = models.CharField(
        max_length=20,
        choices=PaymentStatus.choices,
        default=PaymentStatus.PAID,
        db_index=True,
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    escort_mode = models.CharField(
        max_length=10, choices=EscortMode.choices, default=EscortMode.SINGLE, db_index=True
    )  # 单陪/双陪
    grabbed_at = models.DateTimeField(blank=True, null=True)
    in_service_at = models.DateTimeField(blank=True, null=True)
    completed_at = models.DateTimeField(blank=True, null=True)
    settlement_mode = models.CharField(max_length=20, choices=SettlementMode.choices, default=default_settlement_mode)
    settled_at = models.DateTimeField(blank=True, null=True)
    cancelled_at = models.DateTimeField(blank=True, null=True)
    refunded_at = models.DateTimeField(blank=True, null=True)
    cancel_reason = models.CharField(max_length=255, blank=True, default='')
    auto_cancel_at = models.DateTimeField(blank=True, null=True, db_index=True)  # 超时自动取消时间
    pool_entered_at = models.DateTimeField(blank=True, null=True, editable=False)
    pending_timeout_minutes = models.PositiveSmallIntegerField(null=True, blank=True, editable=False,
        validators=[MinValueValidator(1), MaxValueValidator(1440)])
    reject_count = models.PositiveIntegerField(default=0)  # 累计被拒单次数
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['customer_account', 'status', '-created_at'],
                name='order_customer_status_idx',
            ),
            models.Index(
                fields=['provider_account', 'status', '-created_at'],
                name='order_provider_status_idx',
            ),
            models.Index(
                fields=['status', 'auto_cancel_at'],
                name='order_timeout_scan_idx',
            ),
            models.Index(
                fields=['service', '-created_at'],
                name='order_service_time_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(customer__isnull=False) | models.Q(customer_account__isnull=False), name='order_has_customer'),
            models.CheckConstraint(condition=models.Q(dispatch_route__in=['PUBLIC', 'STAFF']), name='order_dispatch_route_valid'),
            models.CheckConstraint(condition=models.Q(pending_timeout_minutes__isnull=True) | models.Q(pending_timeout_minutes__range=(1, 1440)), name='order_pending_timeout_range'),
            models.CheckConstraint(
                condition=models.Q(game_rounds__gte=1),
                name='order_rounds_positive',
            ),
            models.CheckConstraint(condition=models.Q(commission_type__in=['PERCENT','FIXED']), name='order_commission_type_valid'),
            models.CheckConstraint(
                condition=models.Q(commission_rate__range=(0, 100)),
                name='order_commission_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=['PENDING', 'GRABBED', 'IN_SERVICE', 'COMPLETED', 'CANCELLED']
                ),
                name='order_status_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(payment_status__in=['UNPAID', 'PAID', 'REFUNDED','PARTIALLY_REFUNDED']),
                name='order_payment_status_valid',
            ),
            # 未结算允许推荐佣金超出当前门店抽成，缺口须实际补资；
            # 已结算时三项分账必须被支付及已核实的补资覆盖。
            models.CheckConstraint(
                condition=(models.Q(settled_at__isnull=True, inviter_commission__lte=models.F('amount'),
                                    provider_income__lte=models.F('amount') - models.F('shop_income')) | models.Q(
                    provider_income__lte=(
                        models.F('amount') + models.F('settlement_store_funding') + models.F('settlement_addon_contribution')
                        - models.F('inviter_commission')
                        - models.F('shop_income')
                    )
                )),
                name='order_split_not_exceed_amount',
            ),
            models.CheckConstraint(
                condition=models.Q(settlement_store_funding=0) | models.Q(funding_terms__isnull=False),
                name='order_store_funding_requires_terms',
            ),
            models.CheckConstraint(
                condition=models.Q(settlement_addon_contribution=0) | models.Q(funding_terms__isnull=False),
                name='order_addon_support_requires_terms',
            ),
            models.CheckConstraint(
                condition=models.Q(escort_mode__in=['SINGLE', 'DOUBLE']),
                name='order_escort_mode_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding and self.service_id:
            if self.pending_timeout_minutes is None:
                from .timeout import current_timeout_config
                self.pending_timeout_minutes = current_timeout_config().minutes
            if self.required_provider_count is None:
                self.required_provider_count = self.service.fulfillment_provider_count
            from .gameplay import make_order_snapshot
            from wallet.club_rules import order_hold_hours
            self.business_cycle = self.customer_account.business_cycle if self.customer_account_id else 1
            self.price_unit_snapshot = self.service.price_unit
            self.experience_kind = self.service.experience_kind
            self.is_gift_snapshot = bool(self.service.service_category_id and self.service.service_category.is_gift)
            self.gift_category_id_snapshot = self.service.service_category_id if self.is_gift_snapshot else None
            self.room_required_snapshot = bool(self.service.room_enabled and not self.is_gift_snapshot and not self.service.is_addon)
            if self.is_gift_snapshot:
                from wallet.settlement_clocks import current_rules
                gift_clocks = current_rules()
                self.gift_aftersale_hours = gift_clocks['aftersale_hours']
                self.gift_freeze_hours = gift_clocks['income_freeze_hours']
            elif (self.payment_status == self.PaymentStatus.PAID and self.service_aftersale_hours is None):
                from wallet.settlement_clocks import current_rules
                from wallet.club_rules import deposit_income_percent
                clocks = current_rules()
                self.service_aftersale_hours = clocks['aftersale_hours']
                self.service_freeze_hours = clocks['income_freeze_hours']
                self.service_clock_version = clocks['version']
                self.service_deposit_percent = deposit_income_percent()
            self.commission_policy = self.service.commission_policy
            from users.qualifications import service_requirement
            requirement=service_requirement(self.service)
            self.provider_requirement_snapshot = dict(requirement, commission_rate=self.commission_rate) if requirement else {}
            self.income_hold_hours = order_hold_hours()
            if self.inviter_id or self.inviter_account_id:
                if self.customer_account_id and self.customer_account.inviter_id:
                    self.inviter_commission_rate_snapshot = self.customer_account.inviter_commission_rate
                elif self.customer_id:
                    self.inviter_commission_rate_snapshot = self.customer.inviter_commission_rate
                elif self.customer_account_id:
                    self.inviter_commission_rate_snapshot = self.customer_account.inviter_commission_rate
            self.gameplay_snapshot, self.roulette_result = make_order_snapshot(
                self.service, self.game_rounds,
                companion_assignment=(self.escort_mode == self.EscortMode.DOUBLE
                                      or self.required_provider_count == 2),
            )
        if not self.order_no:
            self.order_no = f"ORD{uuid.uuid4().hex[:20].upper()}"
        if not self.service_name_snapshot and self.service_id:
            self.service_name_snapshot = self.service.name
        if not self.unit_price_snapshot and self.service_id:
            self.unit_price_snapshot = self.service.price
        if not self.customer_phone_snapshot and (self.customer_account_id or self.customer_id):
            self.customer_phone_snapshot = (self.customer_account if self.customer_account_id else self.customer).phone or ''
        if not self.provider_name_snapshot and self.provider_id:
            self.provider_name_snapshot = self.provider.nickname or self.provider.username
        if not self.support_contact_name_snapshot and self.support_contact_id:
            self.support_contact_name_snapshot = self.support_contact.name
        super().save(*args, **kwargs)

    @property
    def fulfillment(self):
        from .gameplay import fulfillment_text
        return fulfillment_text(self)

    @property
    def requires_team_evidence(self):
        return self.escort_mode == self.EscortMode.DOUBLE and self.requires_boss_selection

    def staff_fulfillment_error(self, *, completing):
        if self.payment_status != self.PaymentStatus.PAID:
            return '订单未支付或已退款，不能完成服务' if completing else '订单未支付或已退款，不能开始服务'
        if not self.provider_id:
            return '订单没有履约陪玩，请先核对派单' if completing else '请先指派陪玩'
        return self.completion_block_reason() if completing else ''

    def is_partially_settled_transfer(self):
        if not (self.payment_status == 'PAID' and self.amount > 0
                and self.settlement_mode == 'COMPLETION' and not self.settled_at):
            return False
        shares = list(self.providers.all())
        return (any(row.settled_at and row.provider_income for row in shares)
                and any(not row.settled_at for row in shares))

    def completion_block_reason(self):
        cases = [case for case in self.aftersales.all() if case.status == 'OPEN']
        if not cases:
            return ''
        if self.is_partially_settled_transfer() or self._current_transfer_under_review(cases):
            return '售后处理中，暂不能结单，请等待客服处理'
        return ''

    def _current_transfer_under_review(self, cases):
        # 分段报单在整单完成前不入账，按本次接替的履约段核对售后范围。
        from .aftersale_scope import applies_to
        from .team_rules import required_team_size
        if (self.status != self.Status.IN_SERVICE or required_team_size(self) != 1
                or not self.provider_account_id):
            return False
        segments = OrderParticipationSegment.objects.filter(
            attribution__order=self, provider_account_id=self.provider_account_id,
            released_at__isnull=True, original_transfer_in__isnull=False)
        for case in cases:
            if case.addon_payment_id or not applies_to(case, self.provider_account_id):
                continue
            selected = case.affected_segment_ids
            if (segments.filter(pk__in=selected) if selected else segments).exists():
                return True
        return False

    def service_transfer_error(self):
        if self.status != self.Status.IN_SERVICE:
            return '仅服务中的订单可转单'
        if getattr(self, 'direct_payment', None):
            return '微信支付订单转单及结算尚未开放'
        if self.completion_block_reason():
            return '售后处理中，请先处理售后再转单'
        return self.transfer_block_reason()

    @property
    def has_wallet_split(self):
        from .referral import PREFIX
        return self.wallet_split_snapshot is not None and not self.wallet_split_snapshot.startswith(PREFIX)

    def transfer_block_reason(self):
        if self.has_wallet_split:
            return '该订单已按原陪玩冻结分账，暂不支持改派或转单'
        return ''

    def refunded_amount(self):
        if 'refund_records' in getattr(self, '_prefetched_objects_cache', {}):
            return sum(row.amount for row in self.refund_records.all())
        return OrderRefund.objects.filter(order=self).aggregate(total=models.Sum('amount'))['total'] or 0

    @property
    def is_terminal(self) -> bool:
        return self.status in self.TERMINAL_STATUSES


class KookDispatchRecord(models.Model):
    """订单推送到 KOOK 派单频道的可审计发送记录。"""

    class Trigger(models.TextChoices):
        NEW_ORDER = 'NEW_ORDER', '新订单待派单'
        PROVIDER_REJECTED = 'PROVIDER_REJECTED', '陪玩拒单后二次派单'

    class Status(models.TextChoices):
        PENDING = 'PENDING', '待发送'
        SENDING = 'SENDING', '发送中'
        SENT = 'SENT', '已发送'
        FAILED = 'FAILED', '发送失败'
        UNKNOWN = 'UNKNOWN', '结果待核对'
        SKIPPED = 'SKIPPED', '已跳过'

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='kook_dispatches')
    # 0 表示首次待派单，后续使用订单 reject_count，保证同一次事件只创建一条记录。
    sequence = models.PositiveIntegerField(default=0)
    trigger = models.CharField(max_length=30, choices=Trigger.choices)
    channel_id = models.CharField(max_length=64)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    message_id = models.CharField(max_length=100, blank=True, default='')
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(blank=True, null=True)
    content = models.TextField(blank=True, default='')
    route_key = models.CharField(max_length=64, blank=True, default='')
    card_content = models.TextField(blank=True, default='')
    content_contract_version = models.PositiveSmallIntegerField(default=0)
    pool_delivery_due_at = models.DateTimeField(null=True, blank=True, editable=False)
    pool_recovery_lease_until = models.DateTimeField(null=True, blank=True, editable=False)
    # The publisher raised; this does not prove the broker rejected the task.
    pool_enqueue_failed = models.BooleanField(default=False, editable=False)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['order', 'sequence'], name='uniq_kook_dispatch_order_sequence',
            ),
            models.CheckConstraint(
                condition=models.Q(trigger__in=['NEW_ORDER', 'PROVIDER_REJECTED']),
                name='kook_dispatch_trigger_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=['PENDING', 'SENDING', 'SENT', 'FAILED', 'UNKNOWN', 'SKIPPED']),
                name='kook_dispatch_status_valid',
            ),
        ]
        indexes = [
            models.Index(
                fields=['status', 'created_at'],
                name='kook_dispatch_status_idx',
            ),
            models.Index(fields=['content_contract_version', 'status', 'pool_delivery_due_at'],
                         name='kook_pool_due_idx'),
        ]

    def __str__(self):
        return f'KookDispatch<{self.order_id}:{self.sequence} {self.status}>'


class WecomDispatchRecord(models.Model):
    """企微群投递记录；只保存目标指纹，Webhook 密钥留在环境配置中。"""

    Status = KookDispatchRecord.Status
    Trigger = KookDispatchRecord.Trigger
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='wecom_dispatches')
    sequence = models.PositiveIntegerField(default=0)
    trigger = models.CharField(max_length=30, choices=Trigger.choices)
    channel_id = models.CharField(max_length=64)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    message_id = models.CharField(max_length=100, blank=True, default='')
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True, default='')
    content = models.TextField(blank=True, default='')
    content_contract_version = models.PositiveSmallIntegerField(default=0)
    pool_delivery_due_at = models.DateTimeField(null=True, blank=True, editable=False)
    pool_recovery_lease_until = models.DateTimeField(null=True, blank=True, editable=False)
    # The publisher raised; this does not prove the broker rejected the task.
    pool_enqueue_failed = models.BooleanField(default=False, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['order', 'sequence'], name='uniq_wecom_dispatch_sequence'),
            models.CheckConstraint(
                condition=models.Q(status__in=['PENDING', 'SENDING', 'SENT', 'FAILED', 'UNKNOWN', 'SKIPPED']),
                name='wecom_dispatch_status_valid',
            ),
        ]
        indexes = [models.Index(fields=['content_contract_version', 'status', 'pool_delivery_due_at'],
                                name='wecom_pool_due_idx')]


class OrderProvider(models.Model):
    """逐席保存已核定的分账和业务周期，履约转出与实际入账分别记录。"""

    @classmethod
    def create_from_share(cls, order, provider, account, share, *, name, snapshots, index):
        return cls.objects.create(
            order=order, provider=provider, provider_account=account, provider_business_cycle=account.business_cycle,
            provider_name_snapshot=name, settlement_base=share.settlement_base, commission_type=share.commission_type,
            commission_rate=share.commission_rate, commission_fixed=share.commission_fixed,
            provider_income=share.provider_income,
            game_commission_snapshot=snapshots[index] if snapshots is not None else order.game_commission_snapshot)

    class CommissionType(models.TextChoices):
        PERCENT = 'PERCENT', '百分比抽成'
        FIXED = 'FIXED', '固定金额抽成'

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='providers')
    provider = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='order_assignments',
    )
    provider_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    provider_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_assignments',
    )
    provider_name_snapshot = models.CharField(max_length=50, blank=True, default='')
    settlement_base = models.PositiveIntegerField(default=0)  # 分配给该打手的结算基数（内部账务单位）
    commission_type = models.CharField(
        max_length=10, choices=CommissionType.choices, default=CommissionType.PERCENT
    )  # 抽成计算方式
    commission_rate = models.PositiveSmallIntegerField(
        default=0, validators=[MinValueValidator(0), MaxValueValidator(100)]
    )  # 该打手抽成率快照(%)，百分比方式生效
    game_commission_snapshot = models.JSONField(default=dict, db_default={}, blank=True)
    commission_fixed = models.PositiveIntegerField(default=0)  # 固定抽成额快照（内部账务单位）
    provider_income = models.PositiveIntegerField(default=0)  # 该打手实得（内部账务单位）
    settled_at = models.DateTimeField(blank=True, null=True)  # 入账时间，空表示未结算
    released_at = models.DateTimeField(blank=True, null=True)  # 转出时间，与财务结算时间分开
    team_completion_pending = models.BooleanField(default=False, editable=False)  # 转回双陪后需重新提交本轮结单截图
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
        constraints = [
            models.UniqueConstraint(
                fields=['order', 'provider'], name='uniq_order_provider'
            ),
            models.UniqueConstraint(
                fields=['order', 'provider_account'],
                name='uniq_order_provider_account',
            ),
            models.CheckConstraint(
                condition=models.Q(commission_type__in=['PERCENT', 'FIXED']),
                name='order_provider_comm_type_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(commission_rate__range=(0, 100)),
                name='order_provider_rate_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(provider_income__lte=models.F('settlement_base')),
                name='order_provider_income_lte_base',
            ),
        ]

    def __str__(self):
        return f"OrderProvider<order={self.order_id} provider={self.provider_id}>"


class OrderCommissionRule(models.Model):
    """Versioned order-specific rule approved in the order's own store."""

    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name='commission_rules')
    version = models.PositiveIntegerField()
    commission_type = models.CharField(max_length=10, choices=OrderProvider.CommissionType.choices)
    value = models.PositiveIntegerField()
    operator = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['order', 'version'], name='order_commission_rule_version'),
            models.CheckConstraint(condition=models.Q(version__gt=0), name='order_commission_rule_positive'),
            models.CheckConstraint(
                condition=models.Q(commission_type='FIXED') | models.Q(commission_type='PERCENT', value__lte=100),
                name='order_commission_rule_value',
            ),
        ]


class OrderCommissionApplication(models.Model):
    """The rule used for a confirmed single-provider grab round."""

    rule = models.ForeignKey(OrderCommissionRule, on_delete=models.PROTECT, related_name='applications')
    round = models.OneToOneField('OrderGrabRound', on_delete=models.PROTECT, related_name='commission_application')
    provider_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    business_cycle = models.PositiveIntegerField()
    original_share_units = models.PositiveIntegerField()
    fee_units = models.PositiveIntegerField()
    provider_income_units = models.PositiveIntegerField()
    applied_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(
                original_share_units=models.F('fee_units') + models.F('provider_income_units'),
            ), name='order_commission_app_conserved'),
        ]


class OrderPaidServiceScope(models.Model):
    """Service eligibility at payment; absent means historical facts are unknown."""
    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name='paid_service_scope')
    scope = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)


class OrderOriginalAttribution(models.Model):
    """Payment-time boundary for original-price participation facts."""
    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name='original_attribution')
    original_amount = models.PositiveBigIntegerField()
    rounding_surplus = models.PositiveBigIntegerField(default=0)
    status = models.CharField(max_length=16, default='PENDING', choices=[
        ('PENDING', '等待分配'), ('ACTIVE', '已记录'), ('REVIEW', '待核对')])
    review_reason = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)


class OrderParticipationSegment(models.Model):
    """A single provider's particular entry into an original-price slot."""
    attribution = models.ForeignKey(OrderOriginalAttribution, on_delete=models.PROTECT, related_name='segments')
    provider_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    provider_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    slot = models.PositiveSmallIntegerField()
    original_share = models.PositiveBigIntegerField()
    accepted_at = models.DateTimeField()
    started_at = models.DateTimeField(null=True, blank=True)
    start_source = models.CharField(max_length=16, blank=True, default='')
    entry_image = models.ImageField(upload_to='reports/participation/', null=True, blank=True)
    completion_image = models.ImageField(upload_to='reports/participation/', null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=['provider_account', 'accepted_at'], name='participation_acct_time_idx')]


class OrderProviderCompletionFact(models.Model):
    """First accepted team completion image for one actual participation."""
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name='provider_completion_facts')
    provider_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    segment = models.OneToOneField(OrderParticipationSegment, on_delete=models.PROTECT,
                                   null=True, blank=True, related_name='completion_fact')
    # 未分段按订单和陪玩去重，分段记录返回 NULL，仍由 segment 单独保证唯一。
    unsegmented_account_id = models.GeneratedField(
        expression=models.Case(models.When(segment__isnull=True, then=models.F('provider_account_id'))),
        output_field=models.BigIntegerField(), db_persist=False, null=True)
    evidence = models.CharField(max_length=500)
    completed_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=['order', 'unsegmented_account_id'], name='uniq_order_unsegmented_account')]


class OrderOriginalShareTransfer(models.Model):
    """Audited agreement for splitting one service participation segment."""
    previous_segment = models.OneToOneField(OrderParticipationSegment, on_delete=models.PROTECT, related_name='original_transfer_out')
    next_segment = models.OneToOneField(OrderParticipationSegment, on_delete=models.PROTECT, related_name='original_transfer_in')
    original_share_before = models.PositiveBigIntegerField()
    retained_share = models.PositiveBigIntegerField()
    transferred_share = models.PositiveBigIntegerField()
    operator = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    agreement = models.CharField(max_length=500)
    created_at = models.DateTimeField()
    native_wallet_proof = models.JSONField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(original_share_before=models.F('retained_share') + models.F('transferred_share')),
                                   name='original_transfer_share_conserved'),
            models.CheckConstraint(condition=~models.Q(previous_segment=models.F('next_segment')),
                                   name='original_transfer_segments_distinct'),
        ]


class OrderSegmentFinancialCoverage(models.Model):
    """Whether deal-base facts can be proved for all of this order's segments."""
    attribution = models.OneToOneField(OrderOriginalAttribution, on_delete=models.PROTECT, related_name='financial_coverage')
    deal_amount = models.PositiveBigIntegerField()
    source = models.CharField(max_length=40)
    status = models.CharField(max_length=16, choices=[('PENDING', '等待分配'),
        ('ACTIVE', '已记录'), ('REVIEW', '待核对')], default='PENDING')
    review_reason = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)


class OrderSegmentFinancialSnapshot(models.Model):
    """Immutable entry economics; retained basis is set when the segment ends."""
    segment = models.OneToOneField(OrderParticipationSegment, on_delete=models.PROTECT, related_name='financial_snapshot')
    incoming_basis = models.PositiveBigIntegerField()
    retained_basis = models.PositiveBigIntegerField(null=True, blank=True)
    commission_type = models.CharField(max_length=10, choices=OrderProvider.CommissionType.choices)
    commission_rate = models.PositiveSmallIntegerField()
    commission_fixed = models.PositiveBigIntegerField()
    fixed_rule_total = models.PositiveBigIntegerField(null=True, blank=True)
    entry_fixed_rule = models.JSONField(null=True, blank=True)
    commission_source = models.CharField(max_length=40, blank=True, default='')
    income_at_entry = models.PositiveBigIntegerField()
    game_commission_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(commission_type__in=['PERCENT', 'FIXED']), name='segment_finance_type_valid'),
            models.CheckConstraint(condition=models.Q(commission_rate__range=(0, 100)), name='segment_finance_rate_valid'),
            models.CheckConstraint(condition=models.Q(income_at_entry__lte=models.F('incoming_basis')), name='segment_finance_income_lte_basis'),
            models.CheckConstraint(condition=models.Q(retained_basis__isnull=True) | models.Q(retained_basis__lte=models.F('incoming_basis')),
                                   name='segment_finance_retained_lte_basis'),
        ]


class OrderSegmentTransferBasis(models.Model):
    """Deal-base allocation, not a payout or a new commission snapshot."""
    transfer = models.OneToOneField(OrderOriginalShareTransfer, on_delete=models.PROTECT, related_name='deal_allocation')
    basis_before = models.PositiveBigIntegerField()
    retained_basis = models.PositiveBigIntegerField()
    transferred_basis = models.PositiveBigIntegerField()
    remainder_numerator = models.PositiveBigIntegerField()
    fixed_fee_store_shortfall = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(
            condition=models.Q(basis_before=models.F('retained_basis') + models.F('transferred_basis')),
            name='segment_deal_basis_conserved')]


class OrderSegmentReport(models.Model):
    """Per-participation report; legacy person/order reports remain intact."""
    segment = models.OneToOneField(OrderParticipationSegment, on_delete=models.PROTECT, related_name='segment_report')
    status = models.CharField(max_length=16, choices=[('DRAFT', '待提交'), ('PENDING', '待审核'),
        ('APPROVED', '已通过'), ('REJECTED', '已驳回')], default='DRAFT')
    version = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(status__in=['DRAFT','PENDING','APPROVED','REJECTED']),
                                               name='segment_report_status_valid')]


class OrderSegmentReportImage(models.Model):
    """Editable result evidence; previous submitted versions hold their own references."""
    report = models.ForeignKey(OrderSegmentReport, on_delete=models.PROTECT, related_name='draft_images')
    image = models.ImageField(upload_to='reports/segment_results/')
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)


class OrderSegmentReportSubmission(models.Model):
    """One auditable submission version, with immutable evidence references."""
    report = models.ForeignKey(OrderSegmentReport, on_delete=models.PROTECT, related_name='submissions')
    version = models.PositiveIntegerField()
    status = models.CharField(max_length=16, choices=[('PENDING','待审核'), ('APPROVED','已通过'),
                                                      ('REJECTED','已驳回'), ('WITHDRAWN','已撤回')])
    entry_image = models.ImageField(upload_to='reports/participation/')
    completion_image = models.ImageField(upload_to='reports/participation/')
    submitted_at = models.DateTimeField()
    reviewed_at = models.DateTimeField(null=True, blank=True)
    reviewer = models.ForeignKey('club_accounts.ClubAccount', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    review_remark = models.CharField(max_length=500, blank=True, default='')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['report', 'version'], name='segment_report_version_unique'),
            models.CheckConstraint(condition=models.Q(version__gt=0), name='segment_report_version_positive'),
            models.CheckConstraint(condition=models.Q(status__in=['PENDING','APPROVED','REJECTED','WITHDRAWN']),
                                   name='segment_submission_status_valid')]


class OrderSegmentSubmissionImage(models.Model):
    submission = models.ForeignKey(OrderSegmentReportSubmission, on_delete=models.PROTECT, related_name='result_images')
    image = models.ImageField(upload_to='reports/segment_results/')


class OrderSegmentSettlementManifest(models.Model):
    """Frozen allocation used to reconcile independently released people."""
    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name='segment_settlement_manifest')
    plan = models.JSONField()
    plan_hash = models.CharField(max_length=64)
    legacy_wallet_cutover = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finalized_at = models.DateTimeField(null=True, blank=True)
    inviter_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
        null=True, blank=True, related_name='+')
    store_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
        null=True, blank=True, related_name='+')
    rounding_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
        null=True, blank=True, related_name='+')


class OrderSegmentPersonSettlement(models.Model):
    """Exactly one credited share per person, even when the person returned."""
    manifest = models.ForeignKey(OrderSegmentSettlementManifest, on_delete=models.PROTECT, related_name='people')
    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    amount = models.PositiveBigIntegerField()
    segment_ids = models.JSONField()
    report_versions = models.JSONField()
    income_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
        null=True, blank=True, related_name='+')
    deposit_debit = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
        null=True, blank=True, related_name='+')
    deposit_credit = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
        null=True, blank=True, related_name='+')
    settled_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['manifest', 'account'], name='segment_settlement_one_person'),
            models.CheckConstraint(condition=models.Q(amount=0, income_transaction__isnull=True)
                | models.Q(amount__gt=0, income_transaction__isnull=False), name='segment_income_tx_matches_amount'),
            models.CheckConstraint(condition=models.Q(deposit_debit__isnull=True, deposit_credit__isnull=True)
                | models.Q(deposit_debit__isnull=False, deposit_credit__isnull=False), name='segment_deposit_tx_pair'),
        ]


class OrderSegmentSettlementRevision(models.Model):
    """Auditable transition from a partly paid plan to its refunded plan."""
    manifest = models.ForeignKey(OrderSegmentSettlementManifest, on_delete=models.PROTECT, related_name='revisions')
    posting = models.OneToOneField('orders.PointsNegotiationPosting', on_delete=models.PROTECT,
                                   related_name='segment_settlement_revision')
    before_plan_hash = models.CharField(max_length=64)
    after_plan = models.JSONField()
    after_plan_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)


class OrderPrestartHandoff(models.Model):
    """Auditable replacement before any participant has begun fulfillment."""
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name='prestart_handoffs')
    old_provider = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    new_provider = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    operator = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    old_snapshot = models.JSONField(default=dict)
    new_snapshot = models.JSONField(default=dict)
    reason = models.CharField(max_length=255)
    client_request_id = models.CharField(max_length=64, null=True, blank=True, editable=False)
    request_fingerprint = models.CharField(max_length=64, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('order', 'client_request_id'), name='prestart_handoff_original_request')]


class OrderPlatformSubsidy(models.Model):
    """Separately records the platform-funded basis of a zero-paid order."""
    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name='platform_subsidy')
    coupon_id_snapshot = models.PositiveBigIntegerField()
    basis = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(basis__gt=0), name='order_subsidy_basis_positive')]


class OrderPlatformSubsidyShare(models.Model):
    """A provider's frozen entitlement and the corresponding paid ledger entries."""
    subsidy = models.ForeignKey(OrderPlatformSubsidy, on_delete=models.PROTECT, related_name='shares')
    assignment = models.OneToOneField(OrderProvider, on_delete=models.PROTECT, related_name='platform_subsidy_share')
    amount = models.PositiveIntegerField()
    retained_amount = models.PositiveIntegerField(default=0)
    paid_at = models.DateTimeField(null=True, blank=True)
    payout_coin_units_per_coin = models.PositiveSmallIntegerField(null=True, blank=True, editable=False)
    expense_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, null=True, blank=True, related_name='funded_subsidy_share')
    income_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, null=True, blank=True, related_name='received_subsidy_share')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(expense_transaction__isnull=True, income_transaction__isnull=True)
                           | models.Q(expense_transaction__isnull=False, income_transaction__isnull=False)),
                name='order_subsidy_share_tx_pair',
            ),
            models.CheckConstraint(
                condition=(models.Q(payout_coin_units_per_coin__isnull=True)
                           | models.Q(payout_coin_units_per_coin=100, paid_at__isnull=False,
                                      expense_transaction__isnull=False, income_transaction__isnull=False)),
                name='order_subsidy_share_precise_payout_valid',
            ),
        ]


class OrderPreciseSubsidyEntitlement(models.Model):
    """Original exact entitlement for a safety box bought at wallet precision."""
    share = models.OneToOneField(OrderPlatformSubsidyShare, on_delete=models.PROTECT, related_name='precise_entitlement')
    payment = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, related_name='precise_subsidy_entitlement')
    entry = models.OneToOneField(OrderSegmentFinancialSnapshot, on_delete=models.PROTECT, related_name='precise_subsidy_entitlement')
    amount_hundredths = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)


class OrderStatusLog(models.Model):
    """订单状态变更审计日志"""

    class Action(models.TextChoices):
        CREATE = 'CREATE', '创建'
        GRAB = 'GRAB', '接单'
        ASSIGN = 'ASSIGN', '派单'
        START = 'START', '开始服务'
        COMPLETE = 'COMPLETE', '完成'
        REJECT = 'REJECT', '拒单'
        CANCEL = 'CANCEL', '取消'
        REFUND = 'REFUND', '退款'
        NEGOTIATED_STOP = 'NEGOTIATED_STOP', '协商终止'
        TRANSFER = 'TRANSFER', '转单'
        AUTO_CANCEL = 'AUTO_CANCEL', '超时自动取消'
        TEAM_WORKFLOW = 'TEAM_WORKFLOW', '启用双人凭证流程'

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='status_logs')
    action = models.CharField(max_length=20, choices=Action.choices, db_index=True)
    from_status = models.CharField(max_length=20, blank=True, default='')
    to_status = models.CharField(max_length=20, blank=True, default='')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_status_logs',
    )
    operator_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='order_status_logs',
    )
    reason = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['order', 'created_at']),
        ]

    def __str__(self):
        return f"OrderStatusLog<{self.order_id} {self.from_status}->{self.to_status}>"


class Evaluation(models.Model):
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name='evaluations')
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='given_evaluations', null=True, blank=True)
    provider = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='received_evaluations')
    customer_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='given_evaluations',
    )
    provider_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='received_evaluations',
    )
    score = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])  # 综合评分
    skill_score = models.PositiveSmallIntegerField(
        default=5, validators=[MinValueValidator(1), MaxValueValidator(5)]
    )  # 技术
    attitude_score = models.PositiveSmallIntegerField(
        default=5, validators=[MinValueValidator(1), MaxValueValidator(5)]
    )  # 服务态度
    communication_score = models.PositiveSmallIntegerField(
        default=5, validators=[MinValueValidator(1), MaxValueValidator(5)]
    )  # 沟通
    content = models.TextField(blank=True, default='')
    is_anonymous = models.BooleanField(default=False)
    low_rating_aftersale_state = models.CharField(max_length=16, blank=True, default='', editable=False,
        choices=[('', '非低星或历史未核实'), ('OPENED', '已创建售后'), ('ATTACHED', '已关联处理中售后'),
                 ('CLOSED', '已有售后已结案'), ('EXPIRED', '售后期已结束'), ('INELIGIBLE', '订单不可创建售后')])
    low_rating_aftersale = models.ForeignKey('AfterSale', on_delete=models.PROTECT, null=True, blank=True,
                                             related_name='low_rating_evaluations', editable=False)
    voided_at = models.DateTimeField(null=True, blank=True, editable=False)
    void_reason = models.CharField(max_length=1000, blank=True, default='', editable=False)
    voided_by = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, blank=True,
                                  related_name='voided_evaluations', editable=False)
    reply_content = models.TextField(blank=True, default='')
    # Older replies have no reliable author evidence; do not infer one.
    reply_author = models.CharField(max_length=12, blank=True, default='', choices=[
        ('', '来源未知'), ('PROVIDER', '陪玩'), ('STAFF', '客服'),
    ])
    replied_at = models.DateTimeField(blank=True, null=True)
    reply_version = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(
                fields=['provider_account', '-created_at'],
                name='evaluation_provider_time_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(customer__isnull=False) | models.Q(customer_account__isnull=False), name='evaluation_has_customer'),
            models.UniqueConstraint(fields=['order', 'provider'], name='evaluation_order_provider_unique'),
            models.CheckConstraint(
                condition=models.Q(score__range=(1, 5)),
                name='evaluation_score_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(skill_score__range=(1, 5)),
                name='evaluation_skill_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(attitude_score__range=(1, 5)),
                name='evaluation_attitude_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(communication_score__range=(1, 5)),
                name='evaluation_communication_valid',
            ),
        ]

    @property
    def is_low_rating(self) -> bool:
        return min(self.score, self.skill_score, self.attitude_score, self.communication_score) <= 2

    @property
    def avg_score(self) -> float:
        """技术/服务/沟通三维均分，保留 1 位小数。"""
        return round((self.skill_score + self.attitude_score + self.communication_score) / 3, 1)

    def __str__(self):
        return f"Evaluation<{self.order_id}>"


class Reservation(models.Model):
    """预约单（ORD-1/2）：老板先锁陪玩的一段时间，到点再转成正式订单。

    与 ``Order`` 是两套独立的 ID 空间和生命周期 —— 预约只占「时间」，
    不占钱；只有 ``CONFIRMED -> CONVERTED`` 那一刻才走扣款建单。这样
    「约了没来」不会产生资金流水，也不会污染订单履约率统计。
    """

    class Status(models.TextChoices):
        PENDING = 'PENDING', '待确认'
        CONFIRMED = 'CONFIRMED', '已确认'
        REJECTED = 'REJECTED', '已拒绝'
        CANCELLED = 'CANCELLED', '已取消'
        CONVERTED = 'CONVERTED', '已转订单'
        EXPIRED = 'EXPIRED', '已过期'

    # 终态：进入后不可再流转
    TERMINAL_STATUSES = {
        Status.REJECTED, Status.CANCELLED, Status.CONVERTED, Status.EXPIRED,
    }
    # 未转单预约的占用态；转单后的订单还需按当前履约人员和状态判定占用。
    ACTIVE_STATUSES = {Status.PENDING, Status.CONFIRMED}

    reservation_no = models.CharField(
        max_length=32, unique=True, blank=True, default='', db_index=True,
    )
    customer = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='placed_reservations',
        null=True,
        blank=True,
    )
    customer_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='placed_reservations',
    )
    customer_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    invitation_notice_intent = models.JSONField(null=True, blank=True, editable=False)
    provider = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='received_reservations',
    )
    provider_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.CASCADE,
        related_name='received_reservations',
    )
    provider_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    service = models.ForeignKey(ServiceItem, on_delete=models.PROTECT)
    # The team size belongs to the booking, not the current catalog row.
    required_provider_count = models.PositiveSmallIntegerField(default=1)
    # 转单产物：一条预约最多转出一张订单，转完即终态
    order = models.OneToOneField(
        Order,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reservation',
    )
    start_time = models.DateTimeField(db_index=True)
    end_time = models.DateTimeField(db_index=True)
    duration_minutes = models.PositiveIntegerField(default=0)
    game_rounds = models.PositiveIntegerField(default=1)
    # 预约时的报价快照（内部账务单位）。转单时以转单当刻重新计价为准，
    # 这里只用于列表展示与「价格变了吗」的对比，不参与任何账务计算。
    estimated_amount = models.PositiveIntegerField(default=0)
    service_name_snapshot = models.CharField(max_length=100, blank=True, default='')
    provider_name_snapshot = models.CharField(max_length=50, blank=True, default='')
    game_region = models.CharField(max_length=50, blank=True, default='')
    game_nickname = models.CharField(max_length=50, blank=True, default='')
    game_uid = models.CharField(max_length=50, blank=True, default='')
    remark = models.CharField(max_length=255, blank=True, default='')
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    confirmed_at = models.DateTimeField(blank=True, null=True)
    confirmation_deadline = models.DateTimeField(null=True, blank=True, editable=False, db_index=True)
    confirmation_timeout_minutes = models.PositiveIntegerField(null=True, blank=True, editable=False)
    confirmation_config_version = models.PositiveIntegerField(null=True, blank=True, editable=False)
    payment_deadline = models.DateTimeField(null=True, blank=True, editable=False, db_index=True)
    payment_timeout_minutes = models.PositiveIntegerField(null=True, blank=True, editable=False)
    payment_config_version = models.PositiveIntegerField(null=True, blank=True, editable=False)
    rejected_at = models.DateTimeField(blank=True, null=True)
    cancelled_at = models.DateTimeField(blank=True, null=True)
    converted_at = models.DateTimeField(blank=True, null=True)
    expired_at = models.DateTimeField(blank=True, null=True)
    cancel_reason = models.CharField(max_length=255, blank=True, default='')
    reject_reason = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-start_time', '-id']
        indexes = [
            # 冲突检测主路径：先按陪玩 + 占用态收窄，再按开始时间做范围扫描
            models.Index(
                fields=['provider_account', 'status', 'start_time'],
                name='reservation_provider_idx',
            ),
            models.Index(
                fields=['customer_account', 'status', '-start_time'],
                name='reservation_customer_idx',
            ),
            # 过期扫描：找「还占着时间片但已经过了结束时间」的预约
            models.Index(
                fields=['status', 'end_time'],
                name='reservation_expire_scan_idx',
            ),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(customer__isnull=False) | models.Q(customer_account__isnull=False), name='reservation_has_customer'),
            models.CheckConstraint(condition=models.Q(required_provider_count__in=[1, 2]), name='reservation_team_size_valid'),
            models.CheckConstraint(
                condition=(models.Q(confirmation_deadline__isnull=True, confirmation_timeout_minutes__isnull=True,
                                    confirmation_config_version__isnull=True)
                    | models.Q(confirmation_deadline__isnull=False, confirmation_timeout_minutes__isnull=False,
                               confirmation_config_version__isnull=False, confirmation_timeout_minutes__gte=1,
                               confirmation_config_version__gte=1, confirmation_deadline__lte=models.F('start_time'))),
                name='reservation_confirm_snapshot_valid',
            ),
            models.CheckConstraint(
                condition=(models.Q(payment_deadline__isnull=True, payment_timeout_minutes__isnull=True,
                                    payment_config_version__isnull=True)
                    | models.Q(payment_deadline__isnull=False, payment_timeout_minutes__isnull=False,
                               payment_config_version__isnull=False, payment_timeout_minutes__gte=1,
                               payment_config_version__gte=1, confirmation_deadline__isnull=False,
                               payment_deadline__lte=models.F('start_time'))),
                name='reservation_payment_snapshot_valid',
            ),
            models.CheckConstraint(
                condition=(models.Q(confirmation_config_version__isnull=True)
                    | ~models.Q(status__in=['CONFIRMED', 'CONVERTED'])
                    | models.Q(payment_deadline__isnull=False)),
                name='reservation_confirmed_has_payment_deadline',
            ),
            models.CheckConstraint(
                condition=models.Q(end_time__gt=models.F('start_time')),
                name='reservation_time_window_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(duration_minutes__gte=1),
                name='reservation_duration_positive',
            ),
            models.CheckConstraint(
                condition=models.Q(game_rounds__gte=1),
                name='reservation_rounds_positive',
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=[
                        'PENDING', 'CONFIRMED', 'REJECTED',
                        'CANCELLED', 'CONVERTED', 'EXPIRED',
                    ]
                ),
                name='reservation_status_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.reservation_no:
            self.reservation_no = f"RSV{uuid.uuid4().hex[:20].upper()}"
        if not self.service_name_snapshot and self.service_id:
            self.service_name_snapshot = self.service.name
        if not self.provider_name_snapshot and self.provider_account_id:
            account = self.provider_account
            profile = getattr(account, 'escort_profile', None)
            self.provider_name_snapshot = (
                (profile.display_name if profile else '')
                or account.nickname
                or account.username
            )
        if self.start_time and self.end_time and not self.duration_minutes:
            delta = self.end_time - self.start_time
            self.duration_minutes = max(int(delta.total_seconds() // 60), 0)
        super().save(*args, **kwargs)

    @property
    def is_terminal(self) -> bool:
        return self.status in self.TERMINAL_STATUSES

    def __str__(self):
        return f"Reservation<{self.reservation_no} {self.status}>"


class ReservationSeat(models.Model):
    """Current assignment for one seat of a two-provider appointment."""

    class Status(models.TextChoices):
        VACANT = 'VACANT', '待选人'
        PENDING = 'PENDING', '待确认'
        CONFIRMED = 'CONFIRMED', '已确认'

    reservation = models.ForeignKey(Reservation, on_delete=models.CASCADE, related_name='seats')
    number = models.PositiveSmallIntegerField()
    provider_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
                                         related_name='reservation_seats', null=True, blank=True)
    provider_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    provider = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                 related_name='reservation_seats', null=True, blank=True)
    provider_name_snapshot = models.CharField(max_length=50, blank=True, default='')
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.VACANT)
    confirmation_deadline = models.DateTimeField(null=True, blank=True)
    confirmed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['number']
        constraints = [
            models.UniqueConstraint(fields=['reservation', 'number'], name='reservation_seat_number_unique'),
            models.UniqueConstraint(fields=['reservation', 'provider_account'], name='reservation_seat_provider_unique'),
            models.CheckConstraint(condition=models.Q(number__in=[1, 2]), name='reservation_seat_number_valid'),
            models.CheckConstraint(condition=(
                models.Q(status='VACANT', provider_account__isnull=True, provider__isnull=True,
                         confirmation_deadline__isnull=True, confirmed_at__isnull=True)
                | models.Q(status='PENDING', provider_account__isnull=False,
                           confirmation_deadline__isnull=False, confirmed_at__isnull=True)
                | models.Q(status='CONFIRMED', provider_account__isnull=False,
                           confirmation_deadline__isnull=False, confirmed_at__isnull=False)),
                name='reservation_seat_status_valid'),
        ]
        indexes = [models.Index(fields=['provider_account', 'status'], name='reservation_seat_provider_idx')]


class ReservationSeatEvent(models.Model):
    """Immutable evidence for an assignment, decision or replacement."""

    reservation = models.ForeignKey(Reservation, on_delete=models.CASCADE, related_name='seat_events')
    seat_number = models.PositiveSmallIntegerField()
    action = models.CharField(max_length=20)
    provider_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
                                         related_name='+', null=True, blank=True)
    provider_business_cycle = models.PositiveIntegerField(null=True, blank=True, editable=False)
    actor_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT,
                                      related_name='+', null=True, blank=True)
    reason = models.CharField(max_length=255, blank=True, default='')
    invitation_notice_intent = models.JSONField(null=True, blank=True, editable=False)
    status_notice_intent = models.JSONField(null=True, blank=True, editable=False)
    occurred_at = models.DateTimeField()

    class Meta:
        ordering = ['id']
        indexes = [models.Index(fields=['reservation', 'seat_number', 'id'], name='reservation_seat_event_idx')]


class ReservationStatusLog(models.Model):
    """预约状态变更审计日志：与 ``OrderStatusLog`` 同构，但独立成表。

    合表会让两套生命周期的 action 枚举互相污染（订单没有「转单」，
    预约没有「接单」），查询时还得处处带 kind 过滤，得不偿失。
    """

    class Action(models.TextChoices):
        CREATE = 'CREATE', '创建预约'
        CONFIRM = 'CONFIRM', '确认预约'
        REJECT = 'REJECT', '拒绝预约'
        CANCEL = 'CANCEL', '取消预约'
        CONVERT = 'CONVERT', '转为订单'
        EXPIRE = 'EXPIRE', '过期失效'

    reservation = models.ForeignKey(
        Reservation, on_delete=models.CASCADE, related_name='status_logs',
    )
    action = models.CharField(max_length=20, choices=Action.choices, db_index=True)
    from_status = models.CharField(max_length=20, blank=True, default='')
    to_status = models.CharField(max_length=20, blank=True, default='')
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reservation_status_logs',
    )
    operator_account = models.ForeignKey(
        'club_accounts.ClubAccount',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reservation_status_logs',
    )
    reason = models.CharField(max_length=255, blank=True, default='')
    status_notice_intent = models.JSONField(null=True, blank=True, editable=False)
    notification_intents = models.JSONField(null=True, blank=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [
            models.Index(fields=['reservation', 'created_at']),
        ]

    def __str__(self):
        return (
            f"ReservationStatusLog<{self.reservation_id} "
            f"{self.from_status}->{self.to_status}>"
        )

class ReservationClockReceipt(models.Model):
    """Append-only tenant-DB evidence for one reservation deadline decision.

    A receipt is inserted as ``PENDING`` before the business write commits. Its
    terminal state is written exactly once by ``ReservationClockReceipt.finalize``;
    normal model saves and deletes are rejected. Terminal rows therefore remain
    immutable even when a later scanner performs forward compensation.
    """

    class State(models.TextChoices):
        PENDING = 'PENDING', '待取上界'
        BEFORE = 'BEFORE', '上界早于截止'
        AFTER = 'AFTER', '下界已到截止'
        REVIEW = 'REVIEW', '需人工核对'

    reservation = models.ForeignKey(
        Reservation, on_delete=models.CASCADE, related_name='clock_receipts',
    )
    seat_number = models.PositiveSmallIntegerField(null=True, blank=True)
    action = models.CharField(max_length=24)
    actor_account = models.ForeignKey(
        'club_accounts.ClubAccount', on_delete=models.PROTECT,
        related_name='+', null=True, blank=True,
    )
    decision_key = models.CharField(max_length=64, unique=True)
    deadline = models.DateTimeField()
    lower_at = models.DateTimeField()
    upper_at = models.DateTimeField(null=True, blank=True)
    precision_us = models.PositiveIntegerField()
    database_identity = models.CharField(max_length=64)
    connection_id = models.PositiveIntegerField()
    process_id = models.PositiveIntegerField()
    monotonic_before_ns = models.BigIntegerField()
    monotonic_after_ns = models.BigIntegerField()
    upper_database_identity = models.CharField(max_length=64, blank=True, default='')
    upper_connection_id = models.PositiveIntegerField(null=True, blank=True)
    upper_process_id = models.PositiveIntegerField(null=True, blank=True)
    upper_monotonic_before_ns = models.BigIntegerField(null=True, blank=True)
    upper_monotonic_after_ns = models.BigIntegerField(null=True, blank=True)
    state = models.CharField(max_length=8, choices=State.choices, default=State.PENDING)
    review_reason = models.CharField(max_length=40, blank=True, default='')
    state_before = models.CharField(max_length=20, blank=True, default='')
    state_after = models.CharField(max_length=20, blank=True, default='')
    before_snapshot = models.JSONField(default=dict, blank=True)
    request_fingerprint = models.CharField(max_length=64, blank=True, default='')
    fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['id']
        indexes = [
            models.Index(fields=['reservation', 'state'], name='reservation_clock_state_idx'),
            models.Index(fields=['state', 'created_at'], name='reservation_clock_scan_idx'),
        ]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(state__in=['PENDING', 'BEFORE', 'AFTER', 'REVIEW']),
                name='reservation_clock_state_valid',
            ),
            models.CheckConstraint(
                condition=(models.Q(state__in=['PENDING', 'REVIEW'], upper_at__isnull=True)
                           | models.Q(state='REVIEW', upper_at__isnull=False)
                           | models.Q(state__in=['BEFORE', 'AFTER'], upper_at__isnull=False)),
                name='reservation_clock_upper_required',
            ),
            models.CheckConstraint(
                condition=models.Q(monotonic_after_ns__gte=models.F('monotonic_before_ns')),
                name='reservation_clock_monotonic_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError('预约时钟回执创建后不可修改')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('预约时钟回执创建后不可删除')

    @classmethod
    def finalize(cls, *, pk, upper_at, upper_sample, state, review_reason='', state_after=''):
        """The only controlled update path; concurrent scanners finalize once."""
        updated = cls.objects.filter(pk=pk, state=cls.State.PENDING).update(
            upper_at=upper_at,
            upper_database_identity=upper_sample.evidence['database_identity'],
            upper_connection_id=upper_sample.evidence['connection_id'],
            upper_process_id=upper_sample.evidence['process_id'],
            upper_monotonic_before_ns=upper_sample.evidence['before_ns'],
            upper_monotonic_after_ns=upper_sample.evidence['after_ns'],
            state=state,
            review_reason=review_reason,
            state_after=state_after,
        )
        return cls.objects.filter(pk=pk).first() if updated else None


from .applications_models import OrderApplication  # noqa: E402,F401
from .staff_audition_models import (  # noqa: E402,F401
    StaffAudition, StaffAuditionCandidate, StaffAuditionConfirmation, StaffAuditionGroup,
)

from .traffic_models import OrderTrafficConfig  # noqa: E402,F401


class ExperienceUse(models.Model):
    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT)
    business_cycle = models.PositiveIntegerField()
    kind = models.CharField(max_length=16)
    platform = models.CharField(max_length=10, blank=True)
    period = models.CharField(max_length=10)
    order = models.OneToOneField(Order, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['account', 'business_cycle', 'kind', 'platform', 'period'], name='unique_experience_quota')]


class AfterSale(models.Model):
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name='aftersales')
    addon_payment = models.ForeignKey('orders.OrderAddonPayment', on_delete=models.PROTECT,
                                      null=True, blank=True, editable=False, related_name='+')
    account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT)
    reason = models.CharField(max_length=1000)
    status = models.CharField(max_length=24, default='OPEN', choices=[('OPEN', '处理中'), ('RESOLVED', '处理完成'), ('REFUNDED', '已退款'), ('PARTIALLY_REFUNDED', '部分退款')])
    resolution = models.CharField(max_length=1000, blank=True)
    operator = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    history = models.JSONField(default=list, blank=True)
    client_request_id = models.CharField(max_length=64, blank=True, default='')
    # NULL means whole-order/unknown historical scope.  Nonempty account IDs
    # are validated against this order under its lock when the case is opened.
    affected_provider_account_ids = models.JSONField(null=True, blank=True, default=None)
    affected_segment_ids = models.JSONField(null=True, blank=True, default=None)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['order'], name='one_aftersale_per_order')]


class AfterSaleWithdrawalHold(models.Model):
    case = models.ForeignKey(AfterSale, on_delete=models.PROTECT, related_name='withdrawal_holds')
    case_opened_at = models.DateTimeField()
    case_request_id = models.CharField(max_length=64, blank=True)
    provider_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    provider_business_cycle = models.PositiveIntegerField()
    operator = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    operator_business_cycle = models.PositiveIntegerField()
    reason = models.CharField(max_length=255)
    client_request_id = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['case', 'client_request_id'], name='aftersale_hold_request_once'),
            models.UniqueConstraint(fields=['case', 'case_opened_at', 'provider_account'], name='aftersale_hold_provider_episode'),
        ]


class AfterSaleIncomeAdjustment(models.Model):
    compensation_customer = models.ForeignKey('club_accounts.ClubAccount', null=True, editable=False,
                                               on_delete=models.PROTECT, related_name='+')
    compensation_credit = models.OneToOneField('wallet.Transaction', null=True, editable=False,
                                                on_delete=models.PROTECT, related_name='+')
    compensation_lot = models.OneToOneField('engagement.PointFundingLot', null=True, editable=False,
                                             on_delete=models.PROTECT, related_name='compensation_award')
    shop_reversal = models.OneToOneField('wallet.Transaction', null=True, editable=False,
                                         on_delete=models.PROTECT, related_name='+')
    refund_amount_hundredths = models.PositiveBigIntegerField(null=True, editable=False)
    refund_request_id = models.CharField(max_length=64, null=True, editable=False)

    class Status(models.TextChoices):
        PENDING = 'PENDING', '待审核'
        APPROVED = 'APPROVED', '已通过'
        REJECTED = 'REJECTED', '已驳回'

    case = models.ForeignKey(AfterSale, on_delete=models.PROTECT, related_name='income_adjustments')
    case_opened_at = models.DateTimeField()
    case_request_id = models.CharField(max_length=64, blank=True)
    provider_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    provider_business_cycle = models.PositiveIntegerField()
    original_income = models.ForeignKey('wallet.Transaction', on_delete=models.PROTECT, related_name='+')
    amount_hundredths = models.PositiveBigIntegerField()
    request_fingerprint = models.CharField(max_length=64)
    offline_reference = models.CharField(max_length=160)
    reason = models.CharField(max_length=255)
    requested_by = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+')
    requester_business_cycle = models.PositiveIntegerField()
    client_request_id = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.PENDING)
    platform_reviewer_id = models.UUIDField(null=True, editable=False)
    decision_request_id = models.CharField(max_length=64, null=True, editable=False)
    decision_reason = models.CharField(max_length=255, blank=True)
    decided_at = models.DateTimeField(null=True, editable=False)
    adjustment = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, null=True, editable=False,
                                      related_name='+')

    class Meta:
        constraints = [
            models.CheckConstraint(condition=(
                models.Q(compensation_customer__isnull=True, compensation_credit__isnull=True, compensation_lot__isnull=True)
                | (models.Q(compensation_customer__isnull=False, refund_request_id__isnull=True,
                            refund_amount_hundredths__isnull=True, shop_reversal__isnull=True)
                   & (models.Q(status='APPROVED', compensation_credit__isnull=False, compensation_lot__isnull=False)
                      | models.Q(status__in=['PENDING', 'REJECTED'], compensation_credit__isnull=True,
                                 compensation_lot__isnull=True)))), name='aftersale_compensation_pair'),
            models.UniqueConstraint(fields=['case', 'client_request_id'], name='aftersale_adjust_request_once'),
            models.UniqueConstraint(fields=['platform_reviewer_id', 'decision_request_id'], name='aftersale_adjust_review_once'),
            models.CheckConstraint(condition=models.Q(amount_hundredths__gt=0), name='aftersale_adjust_amount_positive'),
            models.CheckConstraint(condition=(models.Q(status='PENDING', platform_reviewer_id__isnull=True,
                decided_at__isnull=True, decision_request_id__isnull=True, adjustment__isnull=True)
                | models.Q(status='REJECTED', platform_reviewer_id__isnull=False, decided_at__isnull=False,
                           decision_request_id__isnull=False, adjustment__isnull=True)
                | models.Q(status='APPROVED', platform_reviewer_id__isnull=False, decided_at__isnull=False,
                           decision_request_id__isnull=False, adjustment__isnull=False)), name='aftersale_adjust_status_shape'),
        ]


class OrderRefund(models.Model):
    approved_recovery = models.OneToOneField(AfterSaleIncomeAdjustment, on_delete=models.PROTECT,
        null=True, editable=False, related_name='+')
    order = models.ForeignKey(Order, on_delete=models.PROTECT, related_name='refund_records')
    customer_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT,
        null=True, blank=True, related_name='ordinary_customer_refund')
    amount = models.PositiveIntegerField()
    recovered_amount = models.PositiveBigIntegerField(default=0)
    recovered_coin_units_per_coin = models.PositiveSmallIntegerField(default=10, editable=False)
    reason = models.CharField(max_length=1000)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name='+')
    operator_account = models.ForeignKey('club_accounts.ClubAccount', on_delete=models.PROTECT, null=True, related_name='+')
    plan_fingerprint = models.CharField(max_length=64, blank=True)
    client_request_id = models.CharField(max_length=64, null=True, blank=True)
    request_fingerprint = models.CharField(max_length=64, blank=True)
    negotiated_allocation = models.JSONField(default=list, blank=True)
    benefit_effects = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['order','client_request_id'],name='unique_order_refund_request'),
            models.CheckConstraint(condition=models.Q(recovered_coin_units_per_coin__in=[10, 100]),
                                   name='order_refund_recovery_unit_valid'),
        ]


class OrderFinancialLock(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)


class RefundRecoveryLine(models.Model):
    refund = models.ForeignKey(OrderRefund, on_delete=models.PROTECT, related_name='recovery_lines')
    original_transaction = models.ForeignKey('wallet.Transaction', on_delete=models.PROTECT, related_name='refund_recoveries')
    reversal_transaction = models.OneToOneField('wallet.Transaction', on_delete=models.PROTECT, related_name='refund_reversal')
    wallet = models.ForeignKey('wallet.Wallet', on_delete=models.PROTECT)
    source = models.CharField(max_length=24)
    amount = models.BigIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=['refund','original_transaction'],name='unique_refund_original_transaction')]



def refund_summary_prefetch_queryset():
    from django.db.models import Prefetch
    recoveries = RefundRecoveryLine.objects.select_related('wallet', 'reversal_transaction', 'original_transaction')
    return OrderRefund.objects.select_related('customer_transaction').prefetch_related(
        Prefetch('recovery_lines', queryset=recoveries),
        'negotiation_execution__proposal',
        'negotiation_execution__customer_transaction',
    )


from .direct_payment_models import DirectPaymentIntent  # noqa: E402,F401
from .direct_payment_quote_models import DirectPaymentQuote  # noqa: E402,F401
from .direct_payment_delivery_models import DirectPaymentInbox, DirectPaymentInboxConflict, DirectPaymentInboxObservation, DirectPaymentOutbox  # noqa: E402,F401
from .direct_refund_models import DirectPaymentRefund  # noqa: E402,F401
from .direct_refund_delivery_models import DirectRefundInbox, DirectRefundInboxConflict, DirectRefundInboxObservation  # noqa: E402,F401
from .direct_payment_session_models import DirectPaymentSession, DirectPaymentSessionObservation, DirectPaymentTestQuery, DirectPaymentTestClose  # noqa: E402,F401
from .direct_callback_models import DirectCallbackQuarantine, DirectCallbackQuarantineObservation, DirectCallbackEnvelope, DirectCallbackEnvelopeBody  # noqa: E402,F401
from .direct_clearing_models import DirectClearingBatch, DirectClearingLine  # noqa: E402,F401
from .payment_fee_policy_models import PaymentFeePolicy, PaymentFeePolicyHistory  # noqa: E402,F401
from .grab_clock_models import GrabClockDiagnosticState, GrabClockDiagnosticObservation  # noqa: E402,F401
from .grab_pool_models import (OrderGrabReviewCancellation, OrderGrabPoolOpeningIntent, OrderGrabPoolSnapshot, OrderGrabPoolPassSnapshot, OrderGrabRound, OrderGrabRoundOpeningEvidence, OrderGrabCutoffWatermark,  # noqa: E402,F401
    OrderGrabTeamDraft, OrderGrabTeamDraftMember, OrderGrabRoundSeat, OrderGrabReceiptProbe,  # noqa: E402,F401
    OrderGrabReceiptPassEvidence, OrderGrabSingleRoundState, OrderGrabSingleAdmission, OrderGrabTeamRoundState)  # noqa: E402,F401
from .applications_models import OrderApplicationVoice  # noqa: E402,F401
from .points_payment_models import (OrderPointsRedemption, OrderPointsBenefitSnapshot, OrderPointsRefund, OrderPointsFundingAllocation,  # noqa: E402,F401
                                    OrderPointsFundingAction, OrderPointsFundingRelease, OrderPointsFundingReleaseEvidence,  # noqa: E402,F401
                                    OrderPointsSettlement, OrderPointsSettlementFunding,  # noqa: E402,F401
                                    OrderPointsSettlementPerson, PointsFirstRefundPaidPersonEvidence)  # noqa: E402,F401
from .points_transfer_revision_models import OrderPointsTransferFundingRevision, OrderPointsTransferFundingRelease  # noqa: E402,F401
from .reservation_cancel_funding_models import ReservationPointsCancelFundingEvidence, ReservationPointsCancelFundingRelease  # noqa: E402,F401
from .points_prestart_cancel_models import PointsPrestartCancelFundingEvidence, PointsPrestartCancelFundingRelease  # noqa: E402,F401
from .addon_config_models import ServiceAddonConfiguration, ServiceAddonPriceOption  # noqa: E402,F401
from .addon_intent_models import OrderAddonIntent  # noqa: E402,F401
from .addon_payment_models import OrderAddonPayment, OrderAddonFundingAllocation  # noqa: E402,F401
from .addon_refund_models import (OrderAddonRefundProposal, OrderAddonRefundDecision, OrderAddonRefundParticipant, OrderAddonRefund,  # noqa: E402,F401
                                  OrderAddonRefundEarningDeduction, OrderAddonRefundShareAllocation)  # noqa: E402,F401
from .addon_main_segment_models import OrderAddonRefundMainSegmentDeduction  # noqa: E402,F401
from .addon_refund_wallet_evidence_models import AddonRefundZeroWalletEvidence, AddonRefundParticipantZeroWalletEvidence  # noqa: E402,F401
from .addon_handover_models import OrderAddonHandover, OrderAddonHandoverShare, OrderAddonHandoverDecision  # noqa: E402,F401
from .addon_completion_models import OrderAddonCompletion  # noqa: E402,F401
from .addon_funding_models import (OrderAddonFundingReleaseRun, OrderAddonFundingRelease, OrderAddonSettlement,  # noqa: E402,F401
                                  OrderSegmentAddonSettlement, OrderSegmentAddonSettlementRevision,  # noqa: E402,F401
                                  OrderAddonConsumption, OrderOrdinaryRefundAddonSettlementEvidence,  # noqa: E402,F401
                                  OrdinaryPaidAddonRefundEvidence)  # noqa: E402,F401
from .room_models import (OrderRoom, OrderRoomObjection, OrderRoomCompletionRequest, OrderRoomConfirmation, OrderRoomMessage, OrderRoomMessageImage,  # noqa: E402,F401
                          OrderRoomImageUploadIntent)  # noqa: E402,F401
from .legacy_room_models import LegacyRoomCompletion  # noqa: E402,F401
from .legacy_clock_models import LegacyClockCutover  # noqa: E402,F401
from .subsidy_agreement_models import SubsidyAgreementExecution, SubsidyTransferAgreementTerms  # noqa: E402,F401
from .transfer_limit_models import OrderTransferSeat, OrderTransferSeatEvent  # noqa: E402,F401
from .work_stint_models import OrderWorkStint  # noqa: E402,F401
from .work_original_models import OrderWorkOriginalShare, OrderWorkOriginalTransfer  # noqa: E402,F401
from .negotiation_models import (NegotiationProposal, NegotiationDecision, PointsNegotiationTerms,  # noqa: E402,F401
                                 PointsNegotiationPosting, PointsNegotiationPostingShare, NegotiationExecution,  # noqa: E402,F401
                                 NegotiationExecutionShare, NegotiationFollowupLink)  # noqa: E402,F401
from .points_zero_followup_models import PointsZeroFollowupTermination  # noqa: E402,F401
from .points_third_addon_models import PointsThirdAddonFundingRevision  # noqa: E402,F401
from .points_third_transfer_models import PointsThirdTransferRevision, PointsThirdTransferRelease  # noqa: E402,F401
from .points_third_target_invalidation_models import PointsThirdHandoverTargetInvalidation  # noqa: E402,F401
from .points_transfer_zero_settlement_models import PointsTransferZeroSettlementRevision  # noqa: E402,F401
from .points_handover_invalidation_models import PointsHandoverRefundInvalidation  # noqa: E402,F401
from .referral_cycle_models import OrderReferralCycleSnapshot  # noqa: E402,F401
from .negotiation_transfer_models import OrderTransferNegotiationEvidence  # noqa: E402,F401
from .ordinary_transfer_addon_agreement_models import OrdinaryTransferAddonAgreement  # noqa: E402,F401
from .ordinary_transfer_followup_models import OrdinaryTransferFollowupRound  # noqa: E402,F401
from .ordinary_transfer_followup_revision_models import OrdinaryTransferFollowupSettlementRevision  # noqa: E402,F401
from .ordinary_post_refund_transfer_models import OrdinaryPostRefundTransferRevision  # noqa: E402,F401
from .referral_funding_models import ReferralRefundFunding, ReferralRefundFundingAction, ReferralRefundFundingRelease  # noqa: E402,F401
from .points_post_refund_transfer_models import (PointsPostRefundTransferRevision, PointsPostRefundTransferRelease,  # noqa: E402,F401
                                                 PointsFollowupTransferRevision, PointsFollowupTransferRelease,  # noqa: E402,F401
                                                 PointsTransferAddonLiabilityRevision)  # noqa: E402,F401
from .points_refunded_settlement_models import (OrderPointsRefundSettlement, OrderPointsRefundSettlementFunding,  # noqa: E402,F401
                                               OrderPointsRefundSettlementPerson,  # noqa: E402,F401
                                               OrderPointsFollowupFundingRevision,  # noqa: E402,F401
                                               OrderPointsFollowupFundingReleaseEvidence,  # noqa: E402,F401
                                               OrderPointsTransferFollowupFundingRevision)  # noqa: E402,F401
from .continuation_models import OrderContinuation, OrderContinuationReward  # noqa: E402,F401
from .points_voluntary_paid_models import (PointsVoluntaryPaidRefundEvidence, PointsVoluntaryPaidPaymentEvidence,  # noqa: E402,F401
                                          PointsVoluntaryPaidPaymentSettlementRevision)  # noqa: E402,F401
from .points_followup_paid_handover_models import (PointsPaidHandoverEvidence,  # noqa: E402,F401
    PointsPaidHandoverSettlementRevision, PointsPaidCompletionSettlementRevision)  # noqa: E402,F401
from .points_refund_round_models import PointsRefundRoundEvidence  # noqa: E402,F401
from .ordinary_addon_paid_models import OrdinaryAddonPaidRefundEvidence, OrdinaryRefundedAddonPaidRevision  # noqa: E402,F401
from .early_completion_models import (  # noqa: E402,F401
    DualHourlyAgreement, DualHourlyConfirmation, EarlyCompletionHours, EarlyCompletionHoursConfirmation,
    EarlyCompletionRoundsConfirmation,
    TransferredHourlyAgreement, TransferredHourlyConfirmation,
)
from .platform_service_fee_models import PlatformServiceFeeAccrual, PlatformServiceFeeReversal  # noqa: E402,F401
from .precise_settlement_models import OrderPreciseFundingRelease, OrderPreciseSettlement, OrderPreciseSettlementShare  # noqa: E402,F401

from .fund_ledger import OrderFundEntry  # noqa: E402,F401
from .gift_liability_models import OrderGiftLiability, OrderGiftLiabilityEvent  # noqa: E402,F401
