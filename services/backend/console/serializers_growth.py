"""后台券、公告、横幅、成就与签到的序列化器。

从 console/serializers.py 按领域切出（第 13 轮）；import 路径由 console/serializers.py 保持不变。
"""

from announcements.models import Announcement, announcement_compliance_fields, check_announcement_field
from banners.models import BANNER_IMAGE_HEIGHT, BANNER_IMAGE_WIDTH, Banner
from collections.abc import Mapping
from common.media import build_media_url
from coupons.models import Coupon, UserCoupon
from coupons.serializers import EditableCouponAmountsMixin
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.utils import timezone
from identifiers.serializers import EntityNumberListSerializer, EntityNumberModelSerializer
from orders.models import ServiceItem
from rest_framework import serializers
from users.models import Achievement, CheckinGift, CheckinMonthProgress, CheckinRuleConfig
from wallet.config_amounts import canonical_config_amounts, project_config_amounts
from wallet.money import LEGACY_COIN_UNITS

class AdminCouponSerializer(EditableCouponAmountsMixin, EntityNumberModelSerializer):
    discount_type_display = serializers.CharField(source='get_discount_type_display', read_only=True)
    is_claimable = serializers.BooleanField(read_only=True)
    amount = serializers.IntegerField(required=False, min_value=0)

    class Meta:
        model = Coupon
        fields = ['id', 'name', 'discount_type', 'discount_type_display', 'threshold',
                  'discount_rate', 'scope', 'scope_variant', 'limit_units', 'is_public', 'service_ids', 'max_discount', 'experience_kind', 'platform',
                  'amount', 'valid_to', 'total_qty', 'claimed_qty', 'is_active',
                  'is_claimable', 'sort_order', 'created_at']
        read_only_fields = ['claimed_qty', 'created_at']

    def validate_service_ids(self, value):
        if value is None:
            return value
        if (not isinstance(value, list) or any(type(pk) is not int or pk <= 0 for pk in value)
                or len(set(value)) != len(value)):
            raise serializers.ValidationError('套餐编号须为不重复的正整数列表')
        from orders.catalog import visible_service_q
        services = ServiceItem.objects.filter(visible_service_q(), pk__in=value, is_addon=False, purchase_mode='DIRECT').exclude(service_category__is_gift=True)
        if set(services.values_list('pk', flat=True)) != set(value):
            raise serializers.ValidationError('套餐不存在、已停用或不能直接购买')
        return value

    def validate(self, attrs):
        amount = attrs.get('amount', getattr(self.instance, 'amount', 0))
        threshold = attrs.get('threshold', getattr(self.instance, 'threshold', 0))
        total = attrs.get('total_qty', getattr(self.instance, 'total_qty', 0))
        kind = attrs.get('discount_type', getattr(self.instance, 'discount_type', 'THRESHOLD'))
        if kind == Coupon.DiscountType.QUALIFICATION:
            ids = attrs.get('service_ids', getattr(self.instance, 'service_ids', None))
            if not ids:
                raise serializers.ValidationError({'service_ids': '资格券必须绑定可购买的套餐'})
            attrs.update(amount=0, threshold=0, discount_rate=100, limit_units=1)
        elif kind == Coupon.DiscountType.RATE:
            if not self.instance and 'amount' not in attrs:
                attrs['amount'] = 0
        elif amount <= 0:
            raise serializers.ValidationError({'amount': '优惠券面额必须大于 0'})
        activity = attrs.get('experience_kind', getattr(self.instance, 'experience_kind', ''))
        platform = attrs.get('platform', getattr(self.instance, 'platform', ''))
        if activity:
            if kind != 'QUALIFICATION' or (activity == 'DAILY_VALUE' and platform not in ('PC','MOBILE')):
                raise serializers.ValidationError('超值券须为资格券，每日超值券须分别配置端游或手游')
            ids = attrs.get('service_ids', getattr(self.instance, 'service_ids', [])) or []
            services = ServiceItem.objects.filter(pk__in=ids)
            if any(row.experience_kind != activity or (platform and row.platform != platform) for row in services):
                raise serializers.ValidationError('绑定套餐的体验类型和平台须与资格券一致')
            attrs['valid_to'] = None  # daily expiration is frozen separately at claim
        if self.instance and self.instance.claimed_qty:
            for field in ('discount_type','experience_kind','platform'):
                if field in attrs and attrs[field] != getattr(self.instance, field):
                    raise serializers.ValidationError('已发放的优惠券不能变更资格身份，请新建券模板')
        if threshold < 0:
            raise serializers.ValidationError({'threshold': '使用门槛不能为负数'})
        if kind == Coupon.DiscountType.DIRECT and threshold and (
            not self.instance or self.instance.discount_type != kind or self.instance.threshold != threshold
        ):
            raise serializers.ValidationError({'threshold': '无门槛券不能设置使用门槛'})
        if total and total < getattr(self.instance, 'claimed_qty', 0):
            raise serializers.ValidationError({'total_qty': '发放总量不能小于已领取数量'})
        return attrs


class AdminUserCouponSerializer(EntityNumberModelSerializer):
    coupon_name = serializers.CharField(source='coupon.name', read_only=True)
    username = serializers.SerializerMethodField()
    user_name = serializers.SerializerMethodField()
    order_no = serializers.CharField(source='order.order_no', read_only=True, default='')
    status = serializers.SerializerMethodField()
    status_display = serializers.SerializerMethodField()
    effective_valid_to = serializers.DateTimeField(source='valid_to', read_only=True)

    class Meta:
        model = UserCoupon
        fields = ['id', 'user', 'username', 'user_name', 'coupon', 'coupon_name', 'status',
                  'status_display', 'order', 'order_no', 'claimed_at', 'used_at', 'effective_valid_to']

    def get_user_name(self, obj):
        account = obj.account or obj.user
        return (account.nickname or account.username) if account else ''

    def get_username(self, obj):
        return (obj.account or obj.user).username

    def get_status(self, obj):
        if hasattr(obj, 'admin_status'):
            return obj.admin_status
        if obj.status == UserCoupon.Status.UNUSED:
            deadline = obj.expires_at or obj.coupon.valid_to
            if deadline is not None and deadline <= timezone.now():
                return 'EXPIRED'
            if not obj.coupon.is_active:
                return 'DISABLED'
            if obj.account_id and obj.business_cycle != obj.account.business_cycle:
                return 'PREVIOUS_CYCLE'
        return obj.status

    def get_status_display(self, obj):
        return {'UNUSED': '未使用', 'USED': '已使用', 'EXPIRED': '已过期',
                'DISABLED': '模板停用', 'PREVIOUS_CYCLE': '非当前周期'}.get(self.get_status(obj), '状态待核对')


class AdminAnnouncementSerializer(EntityNumberModelSerializer):
    def validate_title(self, value):
        return self._check_announcement_content('title', value)

    def validate_content(self, value):
        from engagement.serializers import rich_text
        return self._check_announcement_content('content', rich_text(value))

    def _check_announcement_content(self, name, value):
        if self.instance is not None and value == getattr(self.instance, name):
            return value
        from common.compliance import ComplianceViolation
        try:
            result = check_announcement_field(name, value)
        except ComplianceViolation as exc:
            raise serializers.ValidationError({name: exc.message}) from exc
        if result is not None:
            if not hasattr(self, '_compliance_results'):
                self._compliance_results = {}
            self._compliance_results[announcement_compliance_fields()[name]] = result
        return value

    class Meta:
        model = Announcement
        fields = ['id', 'title', 'content', 'is_pinned', 'is_active', 'sort_order',
                  'created_at', 'updated_at']


class AdminBannerListSerializer(EntityNumberListSerializer):
    def to_representation(self, data):
        from banners.availability import prepare_banner_availability
        return super().to_representation(prepare_banner_availability(data.all() if hasattr(data, 'all') else data))


class AdminBannerSerializer(EntityNumberModelSerializer):
    image_url = serializers.SerializerMethodField()
    link_available = serializers.SerializerMethodField()
    link_type_display = serializers.CharField(source='get_link_type_display', read_only=True)

    class Meta:
        model = Banner
        list_serializer_class = AdminBannerListSerializer
        fields = ['id', 'image', 'image_url', 'title', 'link_type', 'link_type_display',
                  'link_value', 'link_available', 'sort_order', 'is_active', 'created_at']
        extra_kwargs = {'image': {'write_only': True, 'required': False}}

    def get_image_url(self, obj):
        return build_media_url(self.context.get('request'), obj.image)

    def get_link_available(self, obj):
        if not hasattr(obj, 'link_available'):
            from banners.availability import prepare_banner_availability
            prepare_banner_availability([obj])
        return obj.link_available

    def validate(self, attrs):
        if self.instance is None and not attrs.get('image'):
            raise serializers.ValidationError({'image': '请上传轮播图片'})
        # Hiding an existing banner must remain possible if its former link
        # target has since been removed.
        if self.instance is not None and set(attrs) == {'is_active'} and attrs['is_active'] is False:
            return attrs
        link_type = attrs.get('link_type', getattr(self.instance, 'link_type', Banner.LinkType.NONE))
        target = attrs.get('link_value', getattr(self.instance, 'link_value', '')).strip()
        if link_type == Banner.LinkType.NONE:
            attrs['link_value'] = ''
        elif link_type in (Banner.LinkType.PRODUCT, Banner.LinkType.ANNOUNCEMENT):
            model = ServiceItem if link_type == Banner.LinkType.PRODUCT else Announcement
            if not target.isdigit() or not model.objects.filter(pk=int(target)).exists():
                raise serializers.ValidationError({'link_value': '跳转目标不存在，请填写有效的商品或公告编号'})
        elif link_type == Banner.LinkType.URL:
            try:
                URLValidator(schemes=['https'])(target)
            except DjangoValidationError:
                raise serializers.ValidationError({'link_value': '请填写完整的 HTTPS 链接'})
        elif link_type in (Banner.LinkType.GAMEPLAY, Banner.LinkType.CONTENT):
            from orders.models import Gameplay
            from engagement.models import ClubContent
            model = Gameplay if link_type == Banner.LinkType.GAMEPLAY else ClubContent
            if not target.isascii() or not target.isdigit() or not 0 < int(target) < 2 ** 63 or not model.objects.filter(pk=int(target), is_active=True).exists():
                raise serializers.ValidationError({'link_value': '请选择已启用的玩法或运营内容'})
        elif link_type == Banner.LinkType.PAGE:
            if target not in {'catalog', 'companions', 'gifts', 'coupons', 'checkin', 'points', 'membership', 'support'}:
                raise serializers.ValidationError({'link_value': '请选择支持的网页业务入口'})
        if link_type != Banner.LinkType.NONE:
            attrs['link_value'] = target
        return attrs

    def validate_image(self, image):
        # DRF ImageField 已用 Pillow 解析，校验过的文件带 .image(PIL) 属性
        pil = getattr(image, 'image', None)
        width = getattr(pil, 'width', None)
        height = getattr(pil, 'height', None)
        if width != BANNER_IMAGE_WIDTH or height != BANNER_IMAGE_HEIGHT:
            raise serializers.ValidationError(
                f'图片尺寸必须为 {BANNER_IMAGE_WIDTH}×{BANNER_IMAGE_HEIGHT} 像素，当前为 {width}×{height}。'
            )
        return image


class AdminAchievementSerializer(EntityNumberModelSerializer):
    metric_display = serializers.SerializerMethodField()

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            original = getattr(self.instance, 'metric', Achievement.Metric.ORDERS)
            metric = data.get('metric', original)
            if self.instance and metric in Achievement.Metric.values and metric != original and 'target' not in data:
                raise serializers.ValidationError({'target': '变更成就口径时须填写新的目标值'})
            if metric == Achievement.Metric.AMOUNT:
                data = canonical_config_amounts(data, ('target',), self.context['coin_units_per_coin'])
        return super().to_internal_value(data)

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.metric == Achievement.Metric.AMOUNT:
            project_config_amounts(data, ('target',), self.context['coin_units_per_coin'])
        return data

    class Meta:
        model = Achievement
        fields = ['id', 'code', 'title', 'desc', 'icon', 'metric', 'metric_display',
                  'target', 'sort_order', 'is_active', 'created_at']

    def get_metric_display(self, obj):
        if obj.metric == Achievement.Metric.AMOUNT:
            from stores.context import current_currency_name
            return f'累计消费（{current_currency_name()}）'
        return obj.get_metric_display()


class AdminCheckinCoinAmountsMixin:
    def to_internal_value(self, data):
        units = self.context.get('coin_units_per_coin', LEGACY_COIN_UNITS)
        return super().to_internal_value(canonical_config_amounts(data, self.coin_fields, units))

    def to_representation(self, instance):
        data = super().to_representation(instance)
        units = self.context.get('coin_units_per_coin', LEGACY_COIN_UNITS)
        return project_config_amounts(data, self.coin_fields, units)


class AdminCheckinRuleSerializer(AdminCheckinCoinAmountsMixin, EntityNumberModelSerializer):
    coin_fields = ('daily_spend_required', 'makeup_card_spend_required')

    class Meta:
        model = CheckinRuleConfig
        fields = [
            'id', 'daily_spend_required', 'makeup_card_spend_required',
            'max_makeup_cards', 'full_attendance_reward_name',
            'full_attendance_reward_desc', 'full_attendance_tag_code', 'updated_at',
        ]
        read_only_fields = ['id', 'updated_at']

    def validate(self, attrs):
        daily = attrs.get('daily_spend_required', getattr(self.instance, 'daily_spend_required', 0))
        card = attrs.get(
            'makeup_card_spend_required',
            getattr(self.instance, 'makeup_card_spend_required', 0),
        )
        if daily <= 0 or card <= 0:
            raise serializers.ValidationError('消费门槛必须大于 0')
        if card < daily:
            raise serializers.ValidationError('补签卡消费门槛不能低于签到门槛')
        return attrs


class AdminCheckinGiftSerializer(AdminCheckinCoinAmountsMixin, EntityNumberModelSerializer):
    coin_fields = ('reward_amount',)

    class Meta:
        model = CheckinGift
        fields = [
            'id', 'checkin_day', 'name', 'description', 'icon',
            'reward_amount', 'is_active', 'updated_at',
        ]
        read_only_fields = ['updated_at']

    def validate_checkin_day(self, value):
        if value < 1 or value > 31:
            raise serializers.ValidationError('签到天数必须在 1-31 之间')
        return value


class AdminCheckinProgressSerializer(EntityNumberModelSerializer):
    username = serializers.SerializerMethodField()
    nickname = serializers.SerializerMethodField()
    checked_count = serializers.SerializerMethodField()

    class Meta:
        model = CheckinMonthProgress
        fields = [
            'id', 'user', 'username', 'nickname', 'year', 'month', 'checked_count',
            'makeup_cards', 'full_attendance_awarded', 'full_attendance_reward_name',
            'full_attendance_tag_code', 'full_attendance_awarded_at', 'updated_at',
        ]

    def get_checked_count(self, obj):
        from users.models import CheckinRecord
        owner = {'account_id': obj.account_id} if obj.account_id else {'user_id': obj.user_id}
        return CheckinRecord.objects.filter(**owner).filter(
            checkin_date__year=obj.year, checkin_date__month=obj.month,
        ).count()

    def get_username(self, obj):
        return obj.account.username if obj.account_id else obj.user.username

    def get_nickname(self, obj):
        return obj.account.nickname if obj.account_id else obj.user.nickname
