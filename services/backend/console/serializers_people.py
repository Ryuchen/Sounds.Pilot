"""后台账号、陪玩、角色、会员与封禁的序列化器。

从 console/serializers.py 按领域切出（第 13 轮）；import 路径由 console/serializers.py 保持不变。
"""

from club_accounts.models import ClubAccount
from collections.abc import Mapping
from common.compliance import USER_NICKNAME
from common.media import build_media_url
from identifiers.serializers import EntityNumberModelSerializer
from .models import AccountBan, AdminAuditLog, AdminMembership, AdminRole
from orders.models import Evaluation, GameCategory, ServiceItem
from rest_framework import serializers
from rest_framework.utils import html
from stores.db import transaction
from users.models import EscortLevel, EscortProfile
from users.qualification_serializers import QualificationsField, save_qualifications
from users.qualifications import project_profile_prices
from wallet.config_amounts import canonical_config_amounts, config_coin_units, require_config_coin_units
from wallet.money import COIN_HUNDREDTHS, legacy_coin_units_to_hundredths
from orders.catalog import skill_service_q
from .serializer_content import _check_content_field, _official_name_allowed, _record_content_field
from django.contrib.auth import get_user_model

User = get_user_model()

class AdminUserSerializer(EntityNumberModelSerializer):
    role = serializers.CharField(source='account_type', read_only=True)
    role_display = serializers.CharField(source='get_account_type_display', read_only=True)
    boss_no = serializers.CharField(source='account_no', required=False)
    date_joined = serializers.DateTimeField(source='created_at', read_only=True)
    inviter_name = serializers.SerializerMethodField()
    boss_type_name = serializers.CharField(source='boss_type.name', read_only=True)
    wallet_balance = serializers.IntegerField(source='wallet.balance', read_only=True, default=None)
    coin_units_per_coin = serializers.IntegerField(source='wallet.coin_units_per_coin', read_only=True, default=None)

    class Meta:
        model = ClubAccount
        fields = [
            'id', 'username', 'nickname', 'real_name', 'role', 'role_display',
            'phone', 'avatar_url', 'openid', 'is_phone_verified', 'is_openid_bound',
            'is_active', 'inviter', 'inviter_name', 'inviter_commission_rate',
            'boss_type', 'boss_type_name', 'boss_no', 'can_login', 'can_view',
            'wallet_balance', 'coin_units_per_coin',
            'last_active_at', 'date_joined', 'created_at',
        ]
        read_only_fields = ['username', 'openid', 'date_joined', 'created_at']

    def get_inviter_name(self, obj):
        if not obj.inviter_id:
            return ''
        return obj.inviter.nickname or obj.inviter.username

    # 封禁流程真正翻转的开关，与 console.ban_utils.BAN_LOCKED_FIELDS 同源。
    # 两处必须一致：一边锁 A 一边拦 B，报错文案就会开始说谎。
    BAN_MANAGED_FIELDS = ('is_active', 'can_login')

    # 拦截但**不由封禁流程管理**的开关。can_view 目前全仓没有鉴权消费点（死开关），
    # 封禁刻意不动它；但也不能从「编辑用户」放开——一旦将来它被接成访问闸门，
    # 裸 PATCH 就是一条现成的无审计后门。拦住成本为零，放开的代价要等出事才知道。
    LOCKED_SWITCH_REASONS = {
        'is_active': '该开关由封禁流程管理，请使用封禁/解封接口',
        'can_login': '该开关由封禁流程管理，请使用封禁/解封接口',
        'can_view': '该开关不开放在用户编辑中修改，如需调整请提工单',
    }

    def validate_nickname(self, value):
        if self.instance is not None and value == self.instance.nickname:
            return value
        return _check_content_field(self, USER_NICKNAME, value)

    def validate(self, attrs):
        """拦截绕过封禁流程的裸 PATCH。

        这几个开关一旦能被普通「编辑用户」接口改写，封禁就有了一条没有原因、
        没有操作人、没有到期时间、不落 AccountBan 的后门通道——审计表会显示
        「该账户从未被封禁」，而人确实进不来。

        只在**值真的发生变化**时拒绝：后台表单是整体提交的，每次保存都会带上
        这些字段的当前值，若一律拒绝会导致改个昵称都保存失败。
        """
        instance = self.instance
        if instance is None:
            return attrs

        if 'boss_type' in attrs and attrs['boss_type'] != instance.boss_type:
            from engagement.models import VipTier
            if VipTier.objects.filter(boss_type_id__in=[instance.boss_type_id, getattr(attrs['boss_type'], 'pk', None)]).exists():
                raise serializers.ValidationError({'boss_type':'VIP由确认实销自动升级；重置请使用退店清空'})
        attempted = [
            field for field in self.LOCKED_SWITCH_REASONS
            if field in attrs and bool(attrs[field]) != bool(getattr(instance, field))
        ]
        if attempted:
            raise serializers.ValidationError({
                field: self.LOCKED_SWITCH_REASONS[field] for field in attempted
            })
        return attrs

    @transaction.atomic
    def update(self, instance, validated_data):
        instance = super().update(instance, validated_data)
        mapping = getattr(instance, 'legacy_mapping', None)
        if mapping is not None:
            legacy_user = User.objects.filter(pk=mapping.legacy_user_id).first()
            if legacy_user is not None:
                legacy_user.nickname = instance.nickname
                legacy_user.real_name = instance.real_name
                legacy_user.phone = instance.phone
                legacy_user.inviter_commission_rate = instance.inviter_commission_rate
                legacy_user.boss_type_id = instance.boss_type_id
                legacy_user.boss_no = instance.account_no
                legacy_user.can_login = instance.can_login
                legacy_user.can_view = instance.can_view
                if instance.inviter_id:
                    inviter_mapping = getattr(instance.inviter, 'legacy_mapping', None)
                    legacy_user.inviter_id = (
                        inviter_mapping.legacy_user_id if inviter_mapping else None
                    )
                else:
                    legacy_user.inviter_id = None
                legacy_user.save(update_fields=[
                    'nickname', 'real_name', 'phone',
                    'inviter', 'inviter_commission_rate', 'boss_type',
                    'boss_no', 'can_login', 'can_view',
                ])
        _record_content_field(self, 'club_account', instance, USER_NICKNAME)
        return instance


class EscortRelationsInputMixin:
    def to_internal_value(self, data):
        if hasattr(data, 'getlist'):
            data = data.copy()
            for field in ('game_categories', 'service_items'):
                if data.getlist(field) == ['[]']:
                    data.setlist(field, [])
        return super().to_internal_value(data)


class EscortProfilePricesInputMixin:
    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            units = config_coin_units(self.context)
            if 'qualifications' in data:
                require_config_coin_units(data, units)
            if 'price_per_hour' in self.fields and 'price_per_hour' in data:
                if html.is_html_input(data) and data.get('price_per_hour') == '':
                    data = data.copy()
                    data['price_per_hour'] = None
                data = canonical_config_amounts(data, ('price_per_hour',), units, allow_null=True)
        return super().to_internal_value(data)


class AdminEscortSerializer(EscortProfilePricesInputMixin, EscortRelationsInputMixin, EntityNumberModelSerializer):
    qualifications = QualificationsField(required=False)
    user = serializers.PrimaryKeyRelatedField(source='account', read_only=True)
    username = serializers.CharField(source='account.username', read_only=True, allow_null=True)
    phone = serializers.CharField(source='account.phone', read_only=True, allow_null=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    gender_display = serializers.CharField(source='get_gender_display', read_only=True)
    level_name = serializers.CharField(source='level.name', read_only=True)
    avatar = serializers.ImageField(write_only=True, required=False, allow_null=True)
    intro_video = serializers.FileField(write_only=True, required=False, allow_null=True)
    cheat_proof = serializers.ImageField(write_only=True, required=False, allow_null=True)
    avatar_url = serializers.SerializerMethodField()
    intro_video_url = serializers.SerializerMethodField()
    cheat_proof_url = serializers.SerializerMethodField()
    active_pass_tier = serializers.CharField(read_only=True)
    pass_tier_display = serializers.SerializerMethodField()
    game_category_names = serializers.SerializerMethodField()
    service_item_names = serializers.SerializerMethodField()
    has_paid_deposit = serializers.SerializerMethodField()

    def get_has_paid_deposit(self, obj):
        return obj.deposit_paid_hundredths > 0

    def to_representation(self, instance):
        data = super().to_representation(instance)
        wallet = getattr(instance.account, 'wallet', None) or getattr(instance.user, 'wallet', None)
        if (instance.total_reward_tail_hundredths or instance.total_penalty_tail_hundredths
                or (wallet and wallet.coin_units_per_coin == COIN_HUNDREDTHS)):
            data.update(
                total_reward=legacy_coin_units_to_hundredths(instance.total_reward) + instance.total_reward_tail_hundredths,
                total_penalty=legacy_coin_units_to_hundredths(instance.total_penalty) + instance.total_penalty_tail_hundredths,
                dispose_coin_units_per_coin=COIN_HUNDREDTHS,
            )
        return project_profile_prices(data, config_coin_units(self.context))

    class Meta:
        model = EscortProfile
        fields = [
            'id', 'user', 'username', 'phone',
            'avatar', 'intro_video', 'cheat_proof',
            'avatar_url', 'avatar_source', 'intro_video_url', 'cheat_proof_url',
            'display_name', 'bio',
            'gender', 'gender_display', 'recommendation_slot',
            'city', 'service_area', 'price_per_hour', 'rank_tier', 'win_rate',
            'level', 'level_name', 'qualifications',
            'game_categories', 'game_category_names',
            'service_items', 'service_item_names',
            'status', 'status_display', 'is_verified', 'escort_no',
            'deposit_required', 'deposit_paid', 'has_paid_deposit', 'deposit_mode', 'effective_deposit_required', 'total_reward', 'total_penalty',
            'rating_avg', 'rating_count',
            'completed_order_count', 'created_at',
            'active_pass_tier', 'pass_tier_display', 'pass_expires_at',
        ]
        read_only_fields = ['user', 'total_reward', 'total_penalty',
                            'rating_avg', 'rating_count', 'completed_order_count', 'created_at']

    # 只能由资金流程写入的账务字段 -> 拒绝理由。
    #
    # 为什么不直接塞进 read_only_fields：前端「编辑陪玩」表单是整体提交的
    # （apps/admin-web/src/views/escort/index.vue 每次保存都无条件回传
    # deposit_paid 的当前值）。设成 read_only 后 DRF 会**静默丢弃**这个键，
    # 客服改完押金按保存、页面提示成功、值却没变——现场只会归因成「系统抽风」，
    # 排查成本远高于直接报错。因此这里走 validate() 显式拒绝，让失败可见。
    FUND_MANAGED_FIELDS = {
        'deposit_paid': '已缴押金不可直接编辑，请走缴纳/退还流程',
        'deposit_required': '押金目标由门店统一配置，请在押金规则中修改',
    }

    def validate_display_name(self, value):
        return _check_content_field(self, 'PROVIDER_DISPLAY_NAME', value,
                                    allow_reserved=_official_name_allowed(self))

    def validate(self, attrs):
        """拦截绕过押金流程直改 ``deposit_paid`` 的后台 PATCH/PUT。

        ``deposit_paid`` 是资金字段：唯一合法写入点是 ``wallet.views.DepositView``
        （扣陪玩钱包 + 累加已缴 + 落 DEPOSIT 流水，三件事在同一事务里）。
        从「编辑陪玩」表单直接改它，会造成「已缴押金变了，但没有任何一笔流水
        对得上」——对账时这笔差额无法归因，也无法追责到操作人。

        与 :class:`AdminUserSerializer` 同款：**只在值真的发生变化时拒绝**。
        表单整体提交会带上当前值，一律拒绝会导致改个昵称都保存失败。

        ``deposit_required`` 是历史档案值；实际目标由门店配置统一决定。
        """
        attrs = normalize_escort_skills(attrs, self.instance)
        instance = self.instance
        if instance is None:
            # 创建走 AdminCreateEscortSerializer（EscortViewSet.create 已覆写），
            # 那个序列化器压根没有 deposit_paid 字段，到不了这里。
            return attrs

        attempted = [
            field for field in self.FUND_MANAGED_FIELDS
            if field in attrs and attrs[field] != getattr(instance, field)
        ]
        if attempted:
            raise serializers.ValidationError({
                field: self.FUND_MANAGED_FIELDS[field] for field in attempted
            })
        from wallet.club_rules import deposit_target
        mode = attrs.get('deposit_mode', instance.deposit_mode)
        if mode != instance.deposit_mode and instance.deposit_paid_hundredths:
            raise serializers.ValidationError({'deposit_mode': '已有押金时请先走退还流程，再切换缴纳模式'})
        if mode != instance.deposit_mode:
            attrs['deposit_required'] = deposit_target(mode)
        return attrs

    def _abs_url(self, field):
        return build_media_url(self.context.get('request'), field)

    def get_game_category_names(self, obj):
        return [c.name for c in obj.game_categories.all()]

    def get_service_item_names(self, obj):
        return [s.name for s in obj.service_items.all()]

    def get_avatar_url(self, obj):
        return self._abs_url(obj.avatar)

    def get_intro_video_url(self, obj):
        return self._abs_url(obj.intro_video)

    def get_cheat_proof_url(self, obj):
        return self._abs_url(obj.cheat_proof)

    def get_pass_tier_display(self, obj):
        return dict(EscortProfile.PassTier.choices).get(obj.active_pass_tier, '无通行证')

    def update(self, instance, validated_data):
        if 'avatar' in validated_data:
            from orders.services import ensure_provider_dispatch_locks
            view = self.context.get('view')
            if hasattr(view, 'avatar_account_id'):
                if instance.account_id != view.avatar_account_id:
                    raise serializers.ValidationError('陪玩账号已变化，请刷新后重试')
            else:
                ensure_provider_dispatch_locks([instance.account_id], include_capacity=False)
        return self._update_locked(instance, validated_data)

    @transaction.atomic
    def _update_locked(self, instance, validated_data):
        # Skill edits must take catalog locks before the provider lock, the
        # same order as checkout and the provider's own skill editor.
        if 'service_items' in validated_data:
            from orders.models import ServiceItem
            list(ServiceItem.objects.select_for_update().filter(
                pk__in=[item.pk for item in validated_data['service_items']]).order_by('pk'))
        avatar_changed = 'avatar' in validated_data
        account_id = instance.account_id
        if avatar_changed and account_id:
            from orders.services import lock_provider_dispatch
            lock_provider_dispatch([account_id], include_capacity=False)
        instance = EscortProfile.objects.select_for_update().get(pk=instance.pk)
        if avatar_changed and instance.account_id != account_id:
            raise serializers.ValidationError('陪玩账号已变化，请刷新后重试')
        if avatar_changed and account_id:
            from club_accounts.models import ClubAccount
            ClubAccount.objects.select_for_update().get(pk=account_id)
        if validated_data.get('deposit_mode', instance.deposit_mode) != instance.deposit_mode and instance.deposit_paid_hundredths:
            raise serializers.ValidationError({'deposit_mode': '已有押金时请先走退还流程，再切换缴纳模式'})
        avatar = validated_data.get('avatar')
        if avatar_changed:
            validated_data['avatar_source'] = 'STAFF_UPLOAD' if avatar else 'UNKNOWN'
        qualifications = validated_data.pop('qualifications', None)
        display_name_changed = ('display_name' in validated_data
                                and validated_data['display_name'] != instance.display_name)
        instance = super().update(instance, validated_data)
        if display_name_changed:
            _record_content_field(self, 'escort_profile', instance, 'PROVIDER_DISPLAY_NAME')
        if qualifications is not None: save_qualifications(instance,qualifications)
        # 迁移期同步新旧账户头像，避免未切换的订单展示链路丢失头像。
        if avatar_changed:
            avatar_url = build_media_url(self.context.get('request'), instance.avatar) if instance.avatar else ''
            if instance.account_id:
                instance.account.avatar_url = avatar_url
                instance.account.save(update_fields=['avatar_url'])
            instance.user.avatar_url = avatar_url
            instance.user.save(update_fields=['avatar_url'])
        return instance


class AdminCreateEscortSerializer(EscortProfilePricesInputMixin, EscortRelationsInputMixin, serializers.Serializer):
    qualifications = QualificationsField(required=False)
    """客服后台开户：创建陪玩登录账号 + 陪玩档案。

    账号密码由此写入 CustomUser(role=PROVIDER)，陪玩用它在陪玩端登录；
    档案字段落 EscortProfile。钱包由 post_save 信号自动创建。
    """

    username = serializers.CharField(max_length=150)
    password = serializers.CharField(max_length=128)
    display_name = serializers.CharField(max_length=50)
    nickname = serializers.CharField(max_length=50, required=False, allow_blank=True, default='')
    phone = serializers.CharField(max_length=20, required=True, allow_blank=False)
    gender = serializers.ChoiceField(
        choices=EscortProfile.Gender.choices,
        required=False,
        default=EscortProfile.Gender.UNKNOWN,
    )
    city = serializers.CharField(max_length=50, required=False, allow_blank=True, default='')
    escort_no = serializers.CharField(max_length=32, required=False, allow_blank=True, default='')
    level = serializers.PrimaryKeyRelatedField(
        queryset=EscortLevel.objects.all(), required=False, allow_null=True,
    )
    game_categories = serializers.PrimaryKeyRelatedField(
        queryset=GameCategory.objects.all(), many=True, required=False,
    )
    service_items = serializers.PrimaryKeyRelatedField(
        queryset=ServiceItem.objects.all(), many=True, required=False,
    )
    deposit_required = serializers.IntegerField(min_value=0, required=False, default=0)
    deposit_mode = serializers.ChoiceField(choices=['CASH', 'EARNINGS'], required=False, default='CASH')
    avatar = serializers.ImageField(required=False, allow_null=True)
    intro_video = serializers.FileField(required=False, allow_null=True)
    cheat_proof = serializers.ImageField(required=False, allow_null=True)

    def validate_display_name(self, value):
        return _check_content_field(self, 'PROVIDER_DISPLAY_NAME', value,
                                    allow_reserved=_official_name_allowed(self))

    def validate(self, attrs):
        from wallet.club_rules import deposit_target
        attrs['deposit_required'] = deposit_target(attrs.get('deposit_mode', 'CASH'))
        return normalize_escort_skills(attrs)

    def validate_phone(self, value):
        value = value.strip()
        if not value.isascii() or not value.isdigit() or not 5 <= len(value) <= 20:
            raise serializers.ValidationError('请输入可接收短信的有效手机号')
        return value

    def validate_username(self, value):
        value = value.strip()
        if not value:
            raise serializers.ValidationError('请输入登录账号')
        if (
            ClubAccount.objects.filter(username=value).exists()
            or User.objects.filter(username=value).exists()
        ):
            raise serializers.ValidationError('登录账号已存在')
        return value


class AdminEvaluationSerializer(EntityNumberModelSerializer):
    customer_name = serializers.SerializerMethodField()
    customer_username = serializers.SerializerMethodField()
    customer_nickname = serializers.SerializerMethodField()
    provider_name = serializers.SerializerMethodField()
    provider_username = serializers.SerializerMethodField()
    provider_nickname = serializers.SerializerMethodField()
    service_name = serializers.SerializerMethodField()
    order_no = serializers.CharField(source='order.order_no', read_only=True)
    avg_score = serializers.FloatField(read_only=True)
    void_supported = serializers.SerializerMethodField()

    def get_void_supported(self, obj):
        return True

    class Meta:
        model = Evaluation
        fields = ['id', 'order', 'order_no', 'customer', 'customer_name', 'customer_username',
                  'customer_nickname', 'provider', 'provider_name', 'provider_username',
                  'provider_nickname', 'service_name', 'score',
                  'skill_score', 'attitude_score', 'communication_score', 'avg_score',
                  'content', 'is_anonymous', 'low_rating_aftersale_state', 'low_rating_aftersale',
                  'voided_at', 'void_reason', 'voided_by', 'void_supported',
                  'reply_content', 'reply_author', 'replied_at', 'reply_version', 'created_at']

    def get_customer_name(self, obj):
        anon = '（匿名）' if obj.is_anonymous else ''
        customer = obj.customer_account if obj.customer_account_id else obj.customer
        return f"{customer.nickname or customer.username}{anon}"

    def get_customer_username(self, obj):
        customer = obj.customer_account if obj.customer_account_id else obj.customer
        return customer.username

    def get_customer_nickname(self, obj):
        customer = obj.customer_account if obj.customer_account_id else obj.customer
        return customer.nickname

    def get_provider_name(self, obj):
        from orders.evaluation_targets import evaluation_provider_name
        return evaluation_provider_name(obj)

    def get_provider_username(self, obj):
        provider = obj.provider_account if obj.provider_account_id else obj.provider
        return provider.username if provider else ''

    def get_provider_nickname(self, obj):
        provider = obj.provider_account if obj.provider_account_id else obj.provider
        return provider.nickname if provider else ''

    def get_service_name(self, obj):
        return obj.order.service_name_snapshot


class AdminRoleSerializer(EntityNumberModelSerializer):
    member_count = serializers.SerializerMethodField()

    class Meta:
        model = AdminRole
        fields = ['id', 'name', 'code', 'description', 'permissions', 'is_active',
                  'sort_order', 'member_count', 'created_at']

    def get_member_count(self, obj):
        return obj.members.count()

    def validate_permissions(self, value):
        from .permissions import ALL_PERMISSION_SET
        if not isinstance(value, list) or any(not isinstance(p, str) for p in value):
            raise serializers.ValidationError('权限必须为权限标识列表')
        if any(p not in ALL_PERMISSION_SET for p in value):
            raise serializers.ValidationError('包含未注册的权限，请刷新权限列表后重试')
        return list(dict.fromkeys(value))

    def validate(self, attrs):
        from .store_roles import CARD_BANK_ROLES, ORDER_EXPORT_AUDIT_FINANCE, ORDER_EXPORT_AUDIT_VIEW, is_store_finance
        code = attrs.get('code', getattr(self.instance, 'code', ''))
        name = attrs.get('name', getattr(self.instance, 'name', ''))
        if is_store_finance(code, name):
            raise serializers.ValidationError('门店不设置财务角色；平台财务使用独立平台账号')
        permissions = attrs.get('permissions', getattr(self.instance, 'permissions', []))
        if code == ORDER_EXPORT_AUDIT_FINANCE and permissions != [ORDER_EXPORT_AUDIT_VIEW]:
            raise serializers.ValidationError({'permissions': '导出审计财务角色仅可查看本店订单导出审计'})
        if code not in ('super_admin', ORDER_EXPORT_AUDIT_FINANCE) and ORDER_EXPORT_AUDIT_VIEW in permissions:
            raise serializers.ValidationError({'permissions': '此权限仅可授予导出审计财务角色'})
        if code in CARD_BANK_ROLES and permissions != [CARD_BANK_ROLES[code]]:
            raise serializers.ValidationError({'permissions': '店存卡登记或核证角色须单独配置对应权限'})
        if code not in ('super_admin', *CARD_BANK_ROLES) and any(p in permissions for p in CARD_BANK_ROLES.values()):
            raise serializers.ValidationError({'permissions': '店存卡收款权限仅可授予对应专用角色'})
        if self.instance:
            if attrs.get('code', self.instance.code) != self.instance.code:
                raise serializers.ValidationError({'code': '已有角色的标识不可修改'})
            if self.instance.code == 'super_admin':
                if not attrs.get('is_active', self.instance.is_active):
                    raise serializers.ValidationError({'is_active': '内置超级管理员角色不可停用'})
                if set(attrs.get('permissions', self.instance.permissions)) != set(self.instance.permissions):
                    raise serializers.ValidationError({'permissions': '内置超级管理员权限受保护，请新建角色配置其他权限'})
        return attrs


class AdminMembershipSerializer(EntityNumberModelSerializer):
    user = serializers.PrimaryKeyRelatedField(source='account', read_only=True)
    username = serializers.CharField(source='account.username', read_only=True)
    nickname = serializers.CharField(source='account.nickname', read_only=True)
    phone = serializers.CharField(source='account.phone', read_only=True)
    role_ids = serializers.SerializerMethodField()
    role_names = serializers.SerializerMethodField()
    is_superuser = serializers.SerializerMethodField()
    today_dispatch_amount = serializers.SerializerMethodField()
    today_dispatch_review_count = serializers.SerializerMethodField()

    class Meta:
        model = AdminMembership
        fields = ['id', 'user', 'username', 'nickname', 'phone', 'role_ids', 'role_names',
                  'is_superuser', 'remark', 'today_dispatch_amount', 'today_dispatch_review_count',
                  'is_active', 'created_at']

    def get_role_ids(self, obj):
        return [r.id for r in obj.roles.all()]

    def get_role_names(self, obj):
        return [r.name for r in obj.roles.all()]

    def get_is_superuser(self, obj):
        return any(role.code == 'super_admin' for role in obj.roles.all())

    def _dispatch_metric(self, obj):
        view = self.context.get('view')
        if view is None or not hasattr(view, 'today_dispatch_metrics'):
            return {'amount': None, 'review_count': None}
        return view.today_dispatch_metrics().get(obj.account_id, {'amount': 0, 'review_count': 0})

    def get_today_dispatch_amount(self, obj):
        return self._dispatch_metric(obj)['amount']

    def get_today_dispatch_review_count(self, obj):
        return self._dispatch_metric(obj)['review_count']


class AdminCreateMembershipSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(min_length=6, max_length=128, trim_whitespace=False)
    nickname = serializers.CharField(max_length=50, required=False, allow_blank=True, default='')
    phone = serializers.CharField(max_length=20, required=True, allow_blank=False)
    remark = serializers.CharField(max_length=255, required=False, allow_blank=True, default='')
    roles = serializers.PrimaryKeyRelatedField(queryset=AdminRole.objects.all(), many=True)

    def validate_roles(self, roles):
        from .store_roles import is_store_finance
        if any(is_store_finance(role.code, role.name) for role in roles):
            raise serializers.ValidationError('不能分配门店财务角色；平台财务使用独立平台账号')
        return roles

    def validate_phone(self, value):
        value = value.strip()
        if not value.isascii() or not value.isdigit() or not 5 <= len(value) <= 20:
            raise serializers.ValidationError('请输入可接收短信的有效手机号')
        return value

    def validate_username(self, value):
        value = value.strip()
        if (
            ClubAccount.objects.filter(username=value).exists()
            or User.objects.filter(username=value).exists()
        ):
            raise serializers.ValidationError('用户名已存在')
        return value


class AdminUpdateMembershipSerializer(serializers.Serializer):
    nickname = serializers.CharField(max_length=50, required=False, allow_blank=True)
    phone = serializers.CharField(max_length=20, required=False, allow_blank=True)
    remark = serializers.CharField(max_length=255, required=False, allow_blank=True)
    roles = serializers.PrimaryKeyRelatedField(queryset=AdminRole.objects.all(), many=True, required=False)
    is_active = serializers.BooleanField(required=False)

    def validate_roles(self, roles):
        from .store_roles import is_store_finance
        if any(is_store_finance(role.code, role.name) for role in roles):
            raise serializers.ValidationError('不能分配门店财务角色；平台财务使用独立平台账号')
        return roles

    def validate_phone(self, value):
        value = value.strip()
        if not value.isascii() or not value.isdigit() or not 5 <= len(value) <= 20:
            raise serializers.ValidationError('请输入可接收短信的有效手机号')
        return value


class AdminAuditLogSerializer(EntityNumberModelSerializer):
    class Meta:
        model = AdminAuditLog
        fields = ['id', 'operator', 'operator_name', 'method', 'path', 'resource',
                  'object_id', 'request_body', 'status_code', 'ip', 'created_at']


class BanRecordSerializer(EntityNumberModelSerializer):
    """封禁记录只读序列化：供审计列表/详情查看。"""
    # 不要写 source='account_id'：DRF 在字段 bind 阶段硬断言「source 与字段名相同」
    # 属于冗余并直接抛 AssertionError。FK 的隐式 account_id 属性本来就能直接取。
    account_id = serializers.IntegerField(read_only=True)
    account_nickname = serializers.CharField(
        source='account.nickname', read_only=True, default='',
    )
    account_type = serializers.CharField(
        source='account.account_type', read_only=True, default='',
    )
    operator_name = serializers.CharField(
        source='operator_account.nickname', read_only=True, default='',
    )
    lifted_by_name = serializers.CharField(
        source='lifted_by_account.nickname', read_only=True, default='',
    )
    status_display = serializers.CharField(
        source='get_status_display', read_only=True,
    )
    scope_display = serializers.CharField(
        source='get_scope_display', read_only=True,
    )

    class Meta:
        model = AccountBan
        fields = [
            'id', 'account_id', 'account_nickname', 'account_type',
            'reason', 'scope', 'scope_display',
            'operator', 'operator_account', 'operator_name',
            'status', 'status_display',
            'expires_at', 'banned_at',
            'lifted_at', 'lifted_by', 'lifted_by_name', 'lift_reason',
        ]


class BanActionSerializer(serializers.Serializer):
    """封禁/解封入参：原因必填，可选到期时间。"""
    reason = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    expires_at = serializers.DateTimeField(required=False, allow_null=True)

    def validate_reason(self, value):
        # 封禁时原因必填；解封时可选。由调用方区分 required。
        return value


def normalize_escort_skills(attrs, instance=None):
    """Validate new links, retain retired links, and include each skill's game."""
    if not {'service_items', 'game_categories'}.intersection(attrs):
        return attrs
    items = attrs.get('service_items', list(instance.service_items.all()) if instance else [])
    previous = set(instance.service_items.values_list('id', flat=True)) if instance else set()
    new_ids = {item.pk for item in items} - previous
    if ServiceItem.objects.filter(skill_service_q(), pk__in=new_ids).count() != len(new_ids):
        raise serializers.ValidationError({'service_items': '请选择已启用游戏下的服务，礼物与附加费用不能作为技能'})
    games = attrs.get('game_categories', list(instance.game_categories.all()) if instance else [])
    old_games = set(instance.game_categories.values_list('id', flat=True)) if instance else set()
    if any(not game.is_active and game.pk not in old_games for game in games):
        raise serializers.ValidationError({'game_categories': '不能新增已停用的游戏类目'})
    game_ids = {game.pk for game in games} | {item.game_category_id for item in items if item.game_category_id}
    attrs['game_categories'] = list(GameCategory.objects.filter(pk__in=game_ids))
    return attrs
