"""后台会话、消息与试音的序列化器。

从 console/serializers.py 按领域切出（第 13 轮）；import 路径由 console/serializers.py 保持不变。
"""

from audition.models import AuditionLink, AuditionSignup
from chat.models import ChatMessage, ChatSession
from common.media import build_media_url
from identifiers.serializers import EntityNumberModelSerializer
from rest_framework import serializers
from site_messages.models import Message
from urllib.parse import urlsplit

class AdminChatReadSerializer(serializers.Serializer):
    through_id = serializers.IntegerField(min_value=0, required=False)
    message_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), max_length=200, required=False)

    def validate(self, attrs):
        if 'through_id' in attrs and 'message_ids' in attrs:
            raise serializers.ValidationError('请选择一种已读范围')
        if 'through_id' not in attrs and 'message_ids' not in attrs:
            raise serializers.ValidationError('请选择已查看的消息范围')
        return attrs


class AdminChatReplySerializer(serializers.Serializer):
    content = serializers.CharField(max_length=1000, required=False, allow_blank=True, default='')
    image = serializers.ImageField(required=False)
    read_through_id = serializers.IntegerField(min_value=0, required=False)
    client_message_id = serializers.RegexField(regex=r'^[a-zA-Z0-9_-]{8,64}$', required=False)

    def validate_image(self, value):
        from chat.images import chat_image_error
        error = chat_image_error(value)
        if error:
            raise serializers.ValidationError(error)
        return value

    def validate(self, attrs):
        if not attrs.get('content') and not attrs.get('image'):
            raise serializers.ValidationError('回复内容不能为空')
        return attrs


class AdminChatMessageSerializer(EntityNumberModelSerializer):
    content_type_display = serializers.CharField(source='get_content_type_display', read_only=True)
    image_url = serializers.SerializerMethodField()
    order_card = serializers.SerializerMethodField()
    sender_name = serializers.SerializerMethodField()

    class Meta:
        model = ChatMessage
        fields = [
            'id', 'session', 'sender', 'sender_account', 'sender_name', 'is_from_support', 'content_type',
            'content_type_display', 'content', 'image_url', 'is_read', 'created_at', 'client_message_id', 'order_card',
        ]

    def get_image_url(self, obj):
        return build_media_url(self.context.get('request'), obj.image)

    def get_order_card(self, obj):
        from chat.order_context import serialized_order_card
        return serialized_order_card(self.context.get('request'), obj, self.context)

    def get_sender_name(self, obj):
        from chat.serializers import chat_sender_name
        return chat_sender_name(obj, staff_view=True)


class AdminChatSessionSerializer(EntityNumberModelSerializer):
    user_name = serializers.SerializerMethodField()
    user_avatar = serializers.SerializerMethodField()
    user_role_display = serializers.SerializerMethodField()
    last_message = serializers.SerializerMethodField()
    can_read = serializers.SerializerMethodField()
    claimed_by_name = serializers.SerializerMethodField()

    class Meta:
        model = ChatSession
        fields = [
            'id', 'user', 'user_name', 'user_avatar', 'user_role_display',
            'last_message', 'last_message_at', 'unread_support', 'created_at',
            'claimed_by', 'claimed_by_name', 'claim_version', 'claimed_at', 'can_read',
        ]

    def get_can_read(self, obj):
        from chat.authorization import can_read_session
        return can_read_session(getattr(self.context.get('request'), 'account', None), obj)

    def get_last_message(self, obj):
        return obj.last_message if self.get_can_read(obj) else ''

    def get_claimed_by_name(self, obj):
        return (obj.claimed_by.nickname or obj.claimed_by.username) if obj.claimed_by_id else ''

    def get_user_name(self, obj):
        if obj.account_id:
            return obj.account.nickname or obj.account.username
        if not obj.user_id:
            return ''
        return obj.user.nickname or obj.user.username

    def get_user_avatar(self, obj):
        return (obj.account.avatar_url or '') if obj.account_id else (obj.user.avatar_url or '' if obj.user_id else '')

    def get_user_role_display(self, obj):
        return obj.account.get_account_type_display() if obj.account_id else (obj.user.get_role_display() if obj.user_id else '')


class AdminAuditionLinkSerializer(EntityNumberModelSerializer):
    operator_name = serializers.SerializerMethodField()
    boss_user_name = serializers.SerializerMethodField()
    provider_user_name = serializers.SerializerMethodField()
    boss_url = serializers.SerializerMethodField()
    boss_token = serializers.SerializerMethodField()
    provider_url = serializers.SerializerMethodField()
    provider_token = serializers.SerializerMethodField()
    boss_binding = serializers.SerializerMethodField()
    provider_binding = serializers.SerializerMethodField()
    entry_status = serializers.CharField(read_only=True)
    boss_url_placeholder = serializers.SerializerMethodField()
    provider_url_placeholder = serializers.SerializerMethodField()

    class Meta:
        model = AuditionLink
        fields = ['id', 'title', 'remark', 'expire_at', 'is_active',
                  'operator', 'operator_name', 'boss_token', 'provider_token',
                  'boss_user', 'boss_user_name', 'provider_user', 'provider_user_name',
                  'boss_binding', 'provider_binding', 'entry_status', 'boss_url_placeholder', 'provider_url_placeholder',
                  'boss_url', 'provider_url', 'created_at', 'updated_at']
        read_only_fields = ['operator', 'boss_token', 'provider_token',
                            'created_at', 'updated_at']

    def validate(self, attrs):
        if 'boss_user' in self.initial_data:
            raise serializers.ValidationError({'boss_user': '请使用老板账号绑定操作，旧入口不可直接修改'})
        if 'provider_user' in self.initial_data:
            raise serializers.ValidationError({'provider_user': '请使用陪玩账号绑定操作，旧入口不可直接修改'})
        return attrs

    def get_boss_binding(self, obj):
        if obj.boss_account_id:
            account = obj.boss_account
            return {'kind': 'account', 'id': account.id, 'name': account.nickname or account.username,
                    'username': account.username, 'account_no': account.account_no,
                    'available': account.is_active and account.can_login and account.account_type == 'BOSS'}
        if obj.boss_user_id:
            return {'kind': 'legacy', 'id': None, 'name': obj.boss_user.nickname or obj.boss_user.username,
                    'username': obj.boss_user.username, 'account_no': '', 'available': None}
        return {'kind': 'unbound', 'id': None, 'name': '', 'username': '', 'account_no': '', 'available': False}

    def get_provider_binding(self, obj):
        if obj.provider_account_id:
            from club_accounts.otp import otp_required
            account = obj.provider_account
            return {'kind': 'account', 'id': account.id, 'name': account.nickname or account.username,
                    'username': account.username, 'account_no': account.account_no,
                    'available': account.is_active and account.can_login and account.account_type == 'PROVIDER',
                    'otp_required': otp_required(account)}
        if obj.provider_user_id:
            return {'kind': 'legacy', 'id': None, 'name': obj.provider_user.nickname or obj.provider_user.username,
                    'username': obj.provider_user.username, 'account_no': '', 'available': None, 'otp_required': None}
        return {'kind': 'unbound', 'id': None, 'name': '', 'username': '', 'account_no': '', 'available': None, 'otp_required': None}

    def _placeholder(self, setting):
        role = 'boss' if setting == 'AUDITION_BOSS_LINK_BASE_URL' else 'provider'
        host = (urlsplit(self._audition_base(role)).hostname or '').lower()
        return not host or host == 'example.com' or host.endswith('.example.com') or host.endswith('.example')

    def get_boss_url_placeholder(self, obj):
        return self._placeholder('AUDITION_BOSS_LINK_BASE_URL')

    def get_provider_url_placeholder(self, obj):
        return self._placeholder('AUDITION_PROVIDER_LINK_BASE_URL')

    def get_operator_name(self, obj):
        if not obj.operator_id:
            return ''
        return obj.operator.nickname or obj.operator.username

    def get_boss_user_name(self, obj):
        if not obj.boss_user_id:
            return ''
        return obj.boss_user.nickname or obj.boss_user.username

    def get_provider_user_name(self, obj):
        if not obj.provider_user_id:
            return ''
        return obj.provider_user.nickname or obj.provider_user.username

    def _audition_base(self, role):
        from stores.conf import settings
        base_setting = (
            'AUDITION_BOSS_LINK_BASE_URL'
            if role == 'boss'
            else 'AUDITION_PROVIDER_LINK_BASE_URL'
        )
        base = getattr(settings, base_setting).rstrip('/')
        from stores.context import current_store
        store = current_store()
        if store is not None:
            entry = store.boss_url if role == 'boss' else store.provider_url
            if entry:
                # Current React entry points use hash routes.
                from urllib.parse import urlsplit, urlunsplit
                parts = urlsplit(entry)
                base = urlunsplit(parts._replace(fragment='/audition'))
        return base

    def _build_url(self, token, role):
        from stores.links import audition_url
        return audition_url(self._audition_base(role), token, role)

    def get_boss_url(self, obj):
        return self._build_url(obj.boss_token, 'boss') if self._can_manage_boss_link() else None

    def get_boss_token(self, obj):
        return obj.boss_token if self._can_manage_boss_link() else None

    def _can_manage_boss_link(self):
        if not hasattr(self, '_boss_link_allowed'):
            from .permissions import get_account_permissions
            request = self.context.get('request')
            self._boss_link_allowed = bool(request and 'audition:bind_boss' in get_account_permissions(getattr(request, 'account', None)))
        return self._boss_link_allowed

    def get_provider_url(self, obj):
        return self._build_url(obj.provider_token, 'provider') if self._can_access_provider_link(obj) else None

    def get_provider_token(self, obj):
        return obj.provider_token if self._can_access_provider_link(obj) else None

    def _can_access_provider_link(self, obj):
        if not obj.provider_account_id and not obj.provider_user_id:
            return True
        if not hasattr(self, '_provider_link_allowed'):
            from .permissions import get_account_permissions
            request = self.context.get('request')
            self._provider_link_allowed = bool(request and 'audition:bind_provider' in get_account_permissions(getattr(request, 'account', None)))
        return self._provider_link_allowed


class AdminAuditionSignupSerializer(EntityNumberModelSerializer):
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    applicant_name = serializers.SerializerMethodField()
    applicant_username = serializers.SerializerMethodField()
    applicant_no = serializers.CharField(source='applicant_account.account_no', read_only=True, default='')
    link_title = serializers.SerializerMethodField()
    auditor_name = serializers.SerializerMethodField()

    class Meta:
        model = AuditionSignup
        fields = ['id', 'link', 'link_title', 'applicant', 'applicant_name', 'applicant_username', 'applicant_no',
                  'contact', 'game', 'remark', 'status', 'status_display',
                  'auditor', 'auditor_name', 'audit_remark', 'audited_at',
                  'created_at', 'updated_at']

    def get_applicant_name(self, obj):
        if obj.applicant_account_id:
            return obj.applicant_account.nickname or obj.applicant_account.username
        if not obj.applicant_id:
            return ''
        return obj.applicant.nickname or obj.applicant.username

    def get_applicant_username(self, obj):
        return obj.applicant_account.username if obj.applicant_account_id else (obj.applicant.username if obj.applicant_id else '')

    def get_link_title(self, obj):
        return obj.link.title if obj.link_id else ''

    def get_auditor_name(self, obj):
        if obj.auditor_account_id:
            return obj.auditor_account.nickname or obj.auditor_account.username
        if not obj.auditor_id:
            return ''
        return obj.auditor.nickname or obj.auditor.username


class AdminMessageSerializer(EntityNumberModelSerializer):
    type_display = serializers.CharField(source='get_type_display', read_only=True)
    recipient_name = serializers.SerializerMethodField()
    recipient_username = serializers.SerializerMethodField()
    recipient_no = serializers.CharField(source='recipient_account.account_no', read_only=True, default='')

    class Meta:
        model = Message
        fields = ['id', 'recipient', 'recipient_account', 'recipient_name', 'recipient_username', 'recipient_no', 'type', 'type_display', 'title',
                  'preview', 'detail', 'action_url', 'is_read', 'related_order_id',
                  'created_at']

    def get_recipient_name(self, obj):
        if obj.recipient_account_id:
            return obj.recipient_account.nickname or obj.recipient_account.username
        return obj.recipient.nickname or obj.recipient.username if obj.recipient_id else ''

    def get_recipient_username(self, obj):
        return obj.recipient_account.username if obj.recipient_account_id else (obj.recipient.username if obj.recipient_id else '')
