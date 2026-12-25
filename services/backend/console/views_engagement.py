"""后台试音、消息与会话。

从 console/views.py 按领域切出（第 12 轮）；import 路径由 console/views.py 保持不变。
"""

import hashlib, uuid
from audition.models import AuditionLink, AuditionSignup, _gen_token
from audition.notices import prepare, recovery_enabled, schedule
from chat.authorization import can_read_session
from chat.models import ChatAssignmentEvent, ChatMessage, ChatSession
from chat.notifier import schedule_chat_message, schedule_chat_session_update, stage_chat_session_update
from chat.read_state import mark_read_through, validate_read_through
from chat.sessions import lock_owner_snapshot
from chat.transfer_notices import record as record_transfer_notice
from chat.views import CLIENT_MESSAGE_ID, MESSAGE_PAGE_SIZE
from club_accounts.models import ClubAccount, LegacyAccountMap
from common.params import truthy
from console.permissions import get_account_permissions, is_console_account
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Case, CharField, Count, Q, Value, When
from django.shortcuts import get_object_or_404
from django.utils import timezone
from .mixins import EnvelopeViewSetMixin
from rest_framework import serializers as rest_serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet
from .serializers import (
    AdminAuditionLinkSerializer,
    AdminAuditionSignupSerializer,
    AdminChatMessageSerializer,
    AdminChatReadSerializer,
    AdminChatReplySerializer,
    AdminChatSessionSerializer,
    AdminMessageSerializer,
)
from site_messages.manual_push import campaign_result, existing_campaign, fingerprint, process_campaign, stage_campaign
from site_messages.models import ManualMessageCampaign, ManualMessageRecipient, Message
from stores.db import transaction
from common.api_envelope import error_from_status, error_response


User = get_user_model()


class ChatSessionViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    """客服工作台：会话列表 / 会话内消息 / 回复 / 标记已读（共享会话池）。"""

    serializer_class = AdminChatSessionSerializer
    default_perm = "chat:view"
    required_perms = {
        "reply": "chat:reply",
        "read": "chat:reply",
        "message_status": "chat:reply",
        "claim": "chat:reply",
        "release": "chat:view",
        "transfer": "chat:view",
        "receivers": "chat:view",
        "assignment_history": "chat:view",
    }

    def get_queryset(self):
        qs = ChatSession.objects.select_related("account", "user", "claimed_by").order_by(
            "-last_message_at", "-created_at"
        )
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                Q(account__username__icontains=keyword)
                | Q(account__nickname__icontains=keyword)
                | Q(account__account_no__icontains=keyword)
                | Q(user__username__icontains=keyword)
                | Q(user__nickname__icontains=keyword)
            )
        only_unread = self.request.query_params.get("only_unread")
        if truthy(only_unread):
            qs = qs.filter(unread_support__gt=0)
        return qs

    @staticmethod
    def _require_content(request, session):
        if not can_read_session(request.account, session):
            raise PermissionDenied("请先领取会话，或联系主管分配")

    @action(detail=False, methods=["get"])
    def receivers(self, request):
        accounts = (
            ClubAccount.objects.filter(
                account_type=ClubAccount.AccountType.STAFF,
                is_active=True,
                can_login=True,
                admin_membership__is_active=True,
            )
            .select_related("admin_membership")
            .prefetch_related("admin_membership__roles")
        )
        data = [
            {"id": item.pk, "name": item.nickname or item.username}
            for item in accounts
            if is_console_account(item) and {"chat:view", "chat:reply"} <= get_account_permissions(item)
        ]
        return Response({"code": 0, "data": data})

    def _change_assignment(self, request, pk, action_name):
        permissions = get_account_permissions(request.account)
        if "chat:view" not in permissions:
            raise PermissionDenied("缺少查看会话权限")
        expected = request.data.get("expected_version")
        if type(expected) is not int or expected < 0:
            return error_from_status(400, "请刷新会话后重试")
        reason = request.data.get("reason", "")
        if not isinstance(reason, str) or len(reason.strip()) > 500:
            return error_from_status(400, "接待调整原因不能超过 500 字")
        reason = reason.strip()
        with transaction.atomic():
            owner_snapshot = lock_owner_snapshot(pk)
            session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
            if owner_snapshot is not None and session.account_id != owner_snapshot[0]:
                return error_from_status(409, "会话归属已变化，请刷新后重试")
            if session.claim_version != expected:
                return error_from_status(409, "会话接待状态已变化，请刷新后重试")
            supervisor = "chat:supervise" in permissions
            previous_id = session.claimed_by_id
            # PRD 15: a supervisor changing another agent's active reception
            # records the reason together with the before/after assignees.
            if (
                supervisor
                and previous_id is not None
                and previous_id != request.account.pk
                and action_name in ("release", "transfer")
                and not reason
            ):
                return error_from_status(400, "请填写主管调整接待的原因")
            if action_name == "claim":
                if previous_id is not None:
                    return error_from_status(409, "会话已被领取")
                target = request.account
            else:
                if not supervisor and (previous_id != request.account.pk or "chat:reply" not in permissions):
                    raise PermissionDenied("只有接待客服或主管可以调整")
                if action_name == "release":
                    if previous_id is None:
                        return error_from_status(409, "会话已在共享池中")
                    target = None
                else:
                    target_id = request.data.get("account_id")
                    if type(target_id) is not int or target_id <= 0:
                        return error_from_status(400, "请选择接待客服")
                    target = ClubAccount.objects.filter(pk=target_id).first()
                    if (
                        not target
                        or not is_console_account(target)
                        or not {"chat:view", "chat:reply"} <= get_account_permissions(target)
                    ):
                        return error_from_status(400, "所选客服当前不可接待")
                    if target.pk == previous_id:
                        return error_from_status(409, "该客服已在接待")
            session.claimed_by = target
            session.claimed_at = timezone.now() if target else None
            session.claim_version += 1
            intent_key = stage_chat_session_update(session, owner_snapshot=owner_snapshot)
            fields = ["claimed_by", "claimed_at", "claim_version", "updated_at"]
            if intent_key:
                fields.append("refresh_notification_intents")
            session.save(update_fields=fields)
            assignment_event = ChatAssignmentEvent.objects.create(
                session=session,
                actor=request.account,
                previous_id=previous_id,
                current=target,
                action=action_name.upper(),
                version=session.claim_version,
                reason=reason,
                acting_as_supervisor=supervisor and action_name != "claim" and previous_id != request.account.pk,
            )
            if action_name == "transfer":
                record_transfer_notice(assignment_event)
            schedule_chat_session_update(session, owner_snapshot=owner_snapshot, intent_key=intent_key)
        return Response({"code": 0, "data": self.get_serializer(session).data})

    @action(detail=True, methods=["post"])
    def claim(self, request, pk=None):
        return self._change_assignment(request, pk, "claim")

    @action(detail=True, methods=["post"])
    def release(self, request, pk=None):
        return self._change_assignment(request, pk, "release")

    @action(detail=True, methods=["post"])
    def transfer(self, request, pk=None):
        return self._change_assignment(request, pk, "transfer")

    @action(detail=True, methods=["get"], url_path="assignment-history")
    def assignment_history(self, request, pk=None):
        if "chat:supervise" not in get_account_permissions(request.account):
            raise PermissionDenied("只有主管可以查看接待流转记录")
        session = get_object_or_404(ChatSession, pk=pk)
        before = request.query_params.get("before_version")
        events = (
            ChatAssignmentEvent.objects.filter(session=session)
            .select_related("actor", "previous", "current")
            .order_by("-version")
        )
        if before is not None:
            if not before.isascii() or not before.isdigit() or len(before) > 19 or int(before) < 1:
                return error_from_status(400, "接待记录位置无效")
            events = events.filter(version__lt=int(before))
        rows = list(events[:51])

        def account_data(account):
            return {"id": account.pk, "name": account.nickname or account.username} if account else None

        return Response(
            {
                "code": 0,
                "data": {
                    "list": [
                        {
                            "version": event.version,
                            "action": event.action,
                            "actor": account_data(event.actor),
                            "previous": account_data(event.previous),
                            "current": account_data(event.current),
                            "reason": event.reason,
                            "acting_as_supervisor": event.acting_as_supervisor,
                            "created_at": event.created_at,
                        }
                        for event in rows[:50]
                    ],
                    "has_more": len(rows) > 50,
                    "next_before_version": rows[49].version if len(rows) > 50 else None,
                },
            }
        )

    @action(detail=True, methods=["get"])
    @transaction.atomic
    def messages(self, request, pk=None):
        session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
        self._require_content(request, session)
        messages = session.messages.select_related("sender", "sender_account")
        if request.query_params.get("cursor") == "1":
            total = messages.count()
            before = request.query_params.get("before_id")
            if before is not None:
                if not before.isascii() or not before.isdigit() or len(before) > 18 or int(before) < 1:
                    return error_from_status(400, "聊天记录位置无效")
                anchor = session.messages.filter(pk=int(before)).only("id", "created_at").first()
                if anchor is None:
                    return error_from_status(400, "聊天记录位置已变化，请重新加载")
                messages = messages.filter(
                    Q(created_at__lt=anchor.created_at) | Q(created_at=anchor.created_at, pk__lt=anchor.pk)
                )
            rows = list(messages.order_by("-created_at", "-id")[: MESSAGE_PAGE_SIZE + 1])
            has_more = len(rows) > MESSAGE_PAGE_SIZE
            rows = list(reversed(rows[:MESSAGE_PAGE_SIZE]))
            data = AdminChatMessageSerializer(rows, many=True, context={"request": request}).data
            return Response(
                {
                    "code": 0,
                    "data": {
                        "list": data,
                        "total": total,
                        "has_more": has_more,
                        "next_before_id": rows[0].pk if has_more else None,
                    },
                }
            )
        messages = messages.order_by("created_at", "id")
        data = AdminChatMessageSerializer(messages, many=True, context={"request": request}).data
        return Response({"code": 0, "data": {"list": data, "total": len(data)}})

    @action(detail=True, methods=["post"])
    def reply(self, request, pk=None):
        serializer = AdminChatReplySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        content = serializer.validated_data["content"]
        image = serializer.validated_data.get("image")
        read_through_id = serializer.validated_data.get("read_through_id")
        client_id = serializer.validated_data.get("client_message_id")

        content_type = ChatMessage.ContentType.IMAGE if image else ChatMessage.ContentType.TEXT
        fingerprint = ""
        if client_id:
            digest = hashlib.sha256()
            digest.update(content_type.encode("utf-8") + b"\x00" + content.encode("utf-8") + b"\x00")
            if image:
                for chunk in image.chunks():
                    digest.update(chunk)
                image.seek(0)
            fingerprint = digest.hexdigest()
        with transaction.atomic():
            owner_snapshot = lock_owner_snapshot(pk)
            session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
            if owner_snapshot is not None and session.account_id != owner_snapshot[0]:
                return error_from_status(409, "会话归属已变化，请刷新后重试")
            self._require_content(request, session)
            if read_through_id is not None:
                validate_read_through(session, read_through_id)
            if client_id:
                existing = session.messages.filter(sender_account=request.account, client_message_id=client_id).first()
                if existing:
                    if not existing.is_from_support or existing.message_fingerprint != fingerprint:
                        return error_from_status(409, "消息内容已变化，请重新发送")
                    return Response(
                        {
                            "code": 0,
                            "data": AdminChatMessageSerializer(existing, context={"request": request}).data,
                            "msg": "已发送",
                        }
                    )
            from common.compliance import (
                CHAT_MESSAGE_TEXT, ComplianceUnavailable, ComplianceViolation,
                check_content, record_content_receipt,
            )
            compliance_result = None
            try:
                if content:
                    compliance_result = check_content(CHAT_MESSAGE_TEXT, content)
            except ComplianceViolation as exc:
                return error_response(400, 'CONTENT_COMPLIANCE_VIOLATION', exc.message)
            except ComplianceUnavailable as exc:
                return error_response(503, 'COMPLIANCE_RULES_UNAVAILABLE', str(exc.detail))
            message = ChatMessage.objects.create(
                session=session,
                sender=request.legacy_user,
                sender_account=request.account,
                is_from_support=True,
                content_type=content_type,
                content=content,
                image=image,
                client_message_id=client_id,
                message_fingerprint=fingerprint,
                notification_intent=getattr(settings, "CHAT_NOTIFICATION_OUTBOX_ENABLED", False),
                notification_recipient_id=owner_snapshot[0] if owner_snapshot else None,
                notification_recipient_cycle=owner_snapshot[1] if owner_snapshot else None,
            )
            if compliance_result is not None:
                record_content_receipt(
                    'chat_message', message.pk, CHAT_MESSAGE_TEXT, compliance_result,
                    actor_account=request.account,
                )
            session.last_message = message.preview
            session.last_message_at = message.created_at
            session.unread_user += 1
            if read_through_id is not None:
                session.unread_support = mark_read_through(session, from_support=False, through_id=read_through_id)
            session.save(
                update_fields=[
                    "last_message",
                    "last_message_at",
                    "unread_user",
                    "unread_support",
                    "updated_at",
                ]
            )
            schedule_chat_message(session, message, owner_snapshot=owner_snapshot)
        return Response(
            {
                "code": 0,
                "data": AdminChatMessageSerializer(message, context={"request": request}).data,
                "msg": "已发送",
            }
        )

    @action(detail=True, methods=["get"], url_path="message-status")
    @transaction.atomic
    def message_status(self, request, pk=None):
        client_id = request.query_params.get("client_message_id")
        if not isinstance(client_id, str) or not CLIENT_MESSAGE_ID.fullmatch(client_id):
            return error_from_status(400, "消息编号无效")
        session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
        self._require_content(request, session)
        message = session.messages.filter(
            sender_account=request.account, is_from_support=True, client_message_id=client_id
        ).first()
        return Response(
            {
                "code": 0,
                "data": {
                    "status": "FOUND" if message else "UNKNOWN",
                    "message": AdminChatMessageSerializer(message, context={"request": request}).data
                    if message
                    else None,
                },
            }
        )

    @action(detail=True, methods=["post"])
    def read(self, request, pk=None):
        data = AdminChatReadSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        with transaction.atomic():
            owner_snapshot = lock_owner_snapshot(pk)
            session = get_object_or_404(ChatSession.objects.select_for_update(), pk=pk)
            if owner_snapshot is not None and session.account_id != owner_snapshot[0]:
                return error_from_status(409, "会话归属已变化，请刷新后重试")
            self._require_content(request, session)
            if "message_ids" in data.validated_data:
                unread = session.messages.filter(is_from_support=False, is_read=False)
                unread.filter(pk__in=data.validated_data["message_ids"]).update(is_read=True)
                session.unread_support = unread.count()
            else:
                session.unread_support = mark_read_through(
                    session, from_support=False, through_id=data.validated_data.get("through_id")
                )
            intent_key = stage_chat_session_update(session, owner_snapshot=owner_snapshot)
            fields = ["unread_support", "updated_at"]
            if intent_key:
                fields.append("refresh_notification_intents")
            session.save(update_fields=fields)
            schedule_chat_session_update(session, owner_snapshot=owner_snapshot, intent_key=intent_key)
        return Response({"code": 0, "data": {"unread_support": session.unread_support}})


class AuditionLinkViewSet(EnvelopeViewSetMixin, ModelViewSet):
    serializer_class = AdminAuditionLinkSerializer
    default_perm = "audition:view"
    required_perms = {
        "create": "audition:edit",
        "update": "audition:edit",
        "partial_update": "audition:edit",
        "destroy": "audition:delete",
        "bind_boss": "audition:bind_boss",
        "bind_provider": "audition:bind_provider",
    }

    def get_queryset(self):
        now = timezone.now()
        qs = (
            AuditionLink.objects.select_related(
                "operator", "boss_user", "boss_account", "provider_user", "provider_account"
            )
            .annotate(
                entry_status=Case(
                    When(is_active=False, then=Value("DISABLED")),
                    When(expire_at__lt=now, then=Value("EXPIRED")),
                    default=Value("ACTIVE"),
                    output_field=CharField(),
                ),
            )
            .order_by("-created_at", "-id")
        )
        is_active = self.request.query_params.get("is_active")
        if is_active is not None and is_active != "":
            qs = qs.filter(is_active=truthy(is_active))
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(Q(title__icontains=keyword) | Q(remark__icontains=keyword))
        return qs

    def perform_create(self, serializer):
        serializer.save(
            operator=self.request.legacy_user,
            operator_account=self.request.account,
        )

    def perform_destroy(self, instance):
        if instance.signups.exists():
            raise ValidationError("已有试音报名，请停用链接，保留报名与审核记录")
        instance.delete()

    @action(detail=True, methods=["post"], url_path="bind-boss")
    def bind_boss(self, request, pk=None):
        expected_raw = request.data.get("expected_updated_at")
        try:
            expected = rest_serializers.DateTimeField().run_validation(expected_raw)
        except rest_serializers.ValidationError:
            return error_from_status(400, "请重新读取链接后再操作")
        if "account_id" not in request.data:
            return error_from_status(400, "请选择老板账号或明确解除绑定")
        raw = request.data["account_id"]
        if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0):
            return error_from_status(400, "老板账号标识无效")
        with transaction.atomic():
            link = get_object_or_404(AuditionLink.objects.select_for_update(), pk=pk)
            if link.updated_at != expected:
                return error_from_status(409, "链接已变化，请重新读取后核对")
            account = None
            if raw is not None:
                account = ClubAccount.objects.filter(
                    pk=raw, account_type=ClubAccount.AccountType.BOSS, is_active=True, can_login=True
                ).first()
                if not account:
                    return error_from_status(400, "老板账号不存在或已不可用，请重新选择")
            if link.boss_account_id != raw or link.boss_user_id is not None:
                link.boss_account = account
                link.boss_user = None
                link.boss_token = _gen_token()
                link.save(update_fields=["boss_account", "boss_user", "boss_token", "updated_at"])
        return Response({"code": 0, "data": self.get_serializer(link).data, "msg": "老板入口绑定已更新"})

    @action(detail=True, methods=["post"], url_path="bind-provider")
    def bind_provider(self, request, pk=None):
        try:
            expected = rest_serializers.DateTimeField().run_validation(request.data.get("expected_updated_at"))
        except rest_serializers.ValidationError:
            return error_from_status(400, "请重新读取链接后再操作")
        if "account_id" not in request.data:
            return error_from_status(400, "请选择陪玩账号或明确解除绑定")
        raw = request.data["account_id"]
        if raw is not None and (isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0):
            return error_from_status(400, "陪玩账号标识无效")
        with transaction.atomic():
            link = get_object_or_404(AuditionLink.objects.select_for_update(), pk=pk)
            if link.updated_at != expected:
                return error_from_status(409, "链接已变化，请重新读取后核对")
            account = None
            if raw is not None:
                account = ClubAccount.objects.filter(
                    pk=raw, account_type=ClubAccount.AccountType.PROVIDER, is_active=True, can_login=True
                ).first()
                if not account:
                    return error_from_status(400, "陪玩账号不存在或已不可用，请重新选择")
            if link.provider_account_id != raw or link.provider_user_id is not None:
                link.provider_account = account
                link.provider_user = None
                link.provider_token = _gen_token()
                link.save(update_fields=["provider_account", "provider_user", "provider_token", "updated_at"])
        return Response({"code": 0, "data": self.get_serializer(link).data, "msg": "陪玩入口绑定已更新"})


class AuditionSignupViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminAuditionSignupSerializer
    default_perm = "audition:signup_view"
    required_perms = {
        "approve": "audition:signup_audit",
        "reject": "audition:signup_audit",
    }

    def get_queryset(self):
        qs = AuditionSignup.objects.select_related(
            "link", "applicant", "applicant_account", "auditor", "auditor_account"
        ).order_by("-created_at", "-id")
        status_filter = self.request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter.upper())
        link_id = self.request.query_params.get("link")
        if link_id:
            qs = qs.filter(link_id=link_id)
        keyword = self.request.query_params.get("keyword")
        if keyword:
            qs = qs.filter(
                Q(game__icontains=keyword)
                | Q(contact__icontains=keyword)
                | Q(applicant__username__icontains=keyword)
                | Q(applicant__nickname__icontains=keyword)
                | Q(applicant_account__username__icontains=keyword)
                | Q(applicant_account__nickname__icontains=keyword)
                | Q(applicant_account__account_no__icontains=keyword)
            )
        return qs

    @action(detail=True, methods=["post"])
    def approve(self, request, pk=None):
        with transaction.atomic():
            signup = get_object_or_404(AuditionSignup.objects.select_for_update(), pk=pk)
            if signup.status != AuditionSignup.Status.PENDING:
                return error_from_status(409, "该报名已审核，请刷新后核对")
            signup.status = AuditionSignup.Status.APPROVED
            signup.auditor = request.legacy_user
            signup.auditor_account = request.account
            signup.audited_at = timezone.now()
            notice = prepare(signup)
            if recovery_enabled():
                signup.audit_notice_intent = notice
            signup.save(
                update_fields=[
                    "status",
                    "auditor",
                    "auditor_account",
                    "audited_at",
                    "audit_notice_intent",
                ]
            )
            schedule(signup.pk, notice)
        return Response({"code": 0, "data": self.get_serializer(signup).data, "msg": "已通过"})

    @action(detail=True, methods=["post"])
    def reject(self, request, pk=None):
        audit_remark = (request.data.get("audit_remark") or "").strip()[:255]
        if not audit_remark:
            return error_from_status(400, "请填写驳回原因")
        with transaction.atomic():
            signup = get_object_or_404(AuditionSignup.objects.select_for_update(), pk=pk)
            if signup.status != AuditionSignup.Status.PENDING:
                return error_from_status(409, "该报名已审核，请刷新后核对")
            signup.status = AuditionSignup.Status.REJECTED
            signup.audit_remark = audit_remark
            signup.auditor = request.legacy_user
            signup.auditor_account = request.account
            signup.audited_at = timezone.now()
            notice = prepare(signup)
            if recovery_enabled():
                signup.audit_notice_intent = notice
            signup.save(
                update_fields=[
                    "status",
                    "audit_remark",
                    "auditor",
                    "auditor_account",
                    "audited_at",
                    "audit_notice_intent",
                ]
            )
            schedule(signup.pk, notice)
        return Response({"code": 0, "data": self.get_serializer(signup).data, "msg": "已驳回"})


class MessageViewSet(EnvelopeViewSetMixin, ReadOnlyModelViewSet):
    serializer_class = AdminMessageSerializer
    default_perm = "message:view"
    required_perms = {
        "push": "message:push",
        "push_status": "message:view",
        "push_campaigns": "message:view",
        "push_retry": "message:push",
    }

    def get_queryset(self):
        qs = Message.objects.select_related("recipient", "recipient_account").order_by("-created_at", "-id")
        msg_type = self.request.query_params.get("type")
        if msg_type:
            qs = qs.filter(type=msg_type.upper())
        recipient = self.request.query_params.get("recipient")
        if recipient:
            qs = qs.filter(recipient_id=recipient)
        recipient_account = self.request.query_params.get("recipient_account")
        if recipient_account:
            if not recipient_account.isascii() or not recipient_account.isdigit() or int(recipient_account) < 1:
                raise rest_serializers.ValidationError({"recipient_account": "接收账号标识无效"})
            qs = qs.filter(recipient_account_id=int(recipient_account))
        return qs

    @action(detail=False, methods=["post"])
    def push(self, request):
        title = request.data.get("title") or ""
        preview = request.data.get("preview") or ""
        detail = request.data.get("detail") or ""
        if not all(isinstance(value, str) for value in (title, preview, detail)):
            return error_from_status(400, "消息标题、摘要和内容必须为文字")
        title = title.strip()
        if not title:
            return error_from_status(400, "请填写标题")
        preview = preview.strip()
        raw_type = request.data.get("type") or "SYSTEM"
        if not isinstance(raw_type, str):
            return error_from_status(400, "消息类型无效")
        msg_type = raw_type.upper()
        if msg_type not in Message.Type.values:
            return error_from_status(400, "消息类型无效")
        if len(title) > 100 or len(preview) > 255:
            return error_from_status(400, "标题最多 100 字，摘要最多 255 字")
        broadcast = truthy(request.data.get("broadcast", False))
        raw_audience = request.data.get("audience") or ""
        if not isinstance(raw_audience, str):
            return error_from_status(400, "接收角色无效")
        audience = raw_audience.upper()

        def recipient_list(field):
            if hasattr(request.data, "getlist"):
                return request.data.getlist(field)
            value = request.data.get(field) or []
            return value if isinstance(value, list) else [value]

        recipient_ids = recipient_list("recipient_ids")
        recipient_account_ids = recipient_list("recipient_account_ids")

        role_map = {
            User.Role.CUSTOMER: ClubAccount.AccountType.BOSS,
            ClubAccount.AccountType.BOSS: ClubAccount.AccountType.BOSS,
            User.Role.PROVIDER: ClubAccount.AccountType.PROVIDER,
            ClubAccount.AccountType.STAFF: ClubAccount.AccountType.STAFF,
        }
        if not broadcast and audience and audience not in role_map:
            return error_from_status(400, "接收角色无效")
        try:
            recipient_ids = sorted({int(value) for value in recipient_ids})
            recipient_account_ids = sorted({int(value) for value in recipient_account_ids})
        except (ValueError, TypeError, OverflowError):
            return error_from_status(400, "接收账号标识无效")
        if any(value < 1 for value in recipient_ids + recipient_account_ids):
            return error_from_status(400, "接收账号标识无效")
        supplied_request = request.data.get("client_request_id")
        request_id = supplied_request if supplied_request is not None else uuid.uuid4().hex
        if (
            not isinstance(request_id, str)
            or not request_id
            or len(request_id) > 64
            or request_id != request_id.strip()
        ):
            return error_from_status(400, "请填写有效的消息请求编号")
        selector = (
            {"broadcast": True}
            if broadcast
            else {"audience": role_map[audience]}
            if audience in role_map
            else {"accounts": recipient_account_ids, "users": recipient_ids}
        )
        digest = fingerprint(
            {"title": title, "preview": preview, "detail": detail, "type": msg_type, "selector": selector}
        )
        campaign = existing_campaign(request.account, request_id, digest)
        if campaign:
            process_campaign(campaign)
            result = campaign_result(campaign)
            result["request_replayed"] = True
            return Response({"code": 0, "msg": "已读取原群发请求", "data": result})
        if broadcast or audience in role_map:
            accounts = ClubAccount.objects.filter(is_active=True, license_membership_active=True)
            if not broadcast:
                accounts = accounts.filter(account_type=role_map[audience])
            # Business accounts are the recipient identity. A legacy user is
            # optional and must not determine who receives the message.
            account_cycles = {
                pk: (cycle, kind)
                for pk, cycle, kind in accounts.order_by("pk").values_list("pk", "business_cycle", "account_type")
            }
        else:
            if not recipient_ids and not recipient_account_ids:
                return error_from_status(400, "请选择接收人或勾选全员广播")
            # Business account IDs and legacy user IDs are distinct namespaces.
            # The account is authoritative; a legacy recipient is optional.
            account_cycles = {}
            for rid in recipient_account_ids:
                account_id = rid
                account = ClubAccount.objects.filter(
                    pk=account_id,
                    is_active=True,
                    can_login=True,
                    license_membership_active=True,
                    account_type__in=[ClubAccount.AccountType.BOSS, ClubAccount.AccountType.PROVIDER],
                ).first()
                if not account:
                    return error_from_status(400, "接收账号已不可用，请重新选择")
                account_cycles[account.pk] = (account.business_cycle, account.account_type)
            for rid in recipient_ids:
                lid = rid
                if not User.objects.filter(pk=lid).exists():
                    return error_from_status(400, "接收人不存在")
                mapped_id = (
                    LegacyAccountMap.objects.filter(legacy_user_id=lid).values_list("account_id", flat=True).first()
                )
                account = (
                    ClubAccount.objects.filter(
                        pk=mapped_id, is_active=True, license_membership_active=True, can_login=True
                    ).first()
                    if mapped_id
                    else None
                )
                if not account:
                    return error_from_status(400, "接收人未关联有效门店账号")
                identity = (account.business_cycle, account.account_type)
                if account.pk in account_cycles and account_cycles[account.pk] != identity:
                    return error_from_status(409, "接收账号状态已变化，请重新选择")
                account_cycles[account.pk] = identity

        campaign, created = stage_campaign(
            creator=request.account,
            request_id=request_id,
            digest=digest,
            title=title,
            preview=preview,
            detail=detail,
            message_type=msg_type,
            selector=selector,
            account_cycles=account_cycles,
        )
        process_campaign(campaign)
        result = campaign_result(campaign)
        result["request_replayed"] = not created
        return Response({"code": 0, "msg": f"已创建 {result['count']} 条站内消息", "data": result})

    @action(detail=False, methods=["get"], url_path="push-campaigns")
    def push_campaigns(self, request):
        """List this store's durable operator requests, including incomplete work."""
        rows = ManualMessageCampaign.objects.annotate(
            total=Count("recipients"),
            created_count=Count("recipients", filter=Q(recipients__status=ManualMessageRecipient.Status.CREATED)),
            pending_count=Count("recipients", filter=Q(recipients__status=ManualMessageRecipient.Status.PENDING)),
            failed_count=Count(
                "recipients",
                filter=Q(recipients__status=ManualMessageRecipient.Status.PENDING) & ~Q(recipients__last_error=""),
            ),
            skipped_count=Count("recipients", filter=Q(recipients__status=ManualMessageRecipient.Status.SKIPPED)),
        ).order_by("-created_at", "-pk")
        creator_id = request.query_params.get("creator_id", "")
        if creator_id:
            if not creator_id.isascii() or not creator_id.isdigit() or int(creator_id) < 1:
                return error_from_status(400, "操作人标识无效")
            rows = rows.filter(creator_id=int(creator_id))
        request_id = request.query_params.get("client_request_id", "")
        if request_id:
            if len(request_id) > 64 or request_id != request_id.strip():
                return error_from_status(400, "消息请求编号无效")
            rows = rows.filter(request_id=request_id)
        state = request.query_params.get("status", "")
        if state == "PENDING":
            rows = rows.filter(pending_count__gt=0)
        elif state == "FAILED":
            rows = rows.filter(failed_count__gt=0)
        elif state == "SKIPPED":
            rows = rows.filter(skipped_count__gt=0)
        elif state == "COMPLETED":
            rows = rows.filter(pending_count=0)
        elif state:
            return error_from_status(400, "群发状态无效")
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(rows, request)
        return paginator.get_paginated_response(
            [
                {
                    "campaign_id": row.pk,
                    "client_request_id": row.request_id,
                    "creator_id": row.creator_id,
                    "created_at": row.created_at,
                    "title": row.title,
                    "message_type": row.message_type,
                    "selector": row.selector,
                    "total": row.total,
                    "count": row.created_count,
                    "pending_count": row.pending_count,
                    "failed_count": row.failed_count,
                    "skipped_count": row.skipped_count,
                }
                for row in page
            ]
        )

    @action(detail=False, methods=["get"], url_path="push-status")
    def push_status(self, request):
        raw_id = request.query_params.get("campaign_id", "")
        if not raw_id.isascii() or not raw_id.isdigit() or int(raw_id) < 1:
            return error_from_status(400, "群发记录编号无效")
        campaign = ManualMessageCampaign.objects.filter(pk=int(raw_id)).first()
        if not campaign:
            return error_from_status(404, "群发记录不存在")
        rows = campaign.recipients.select_related("account").order_by("pk")
        state = request.query_params.get("status", "")
        if state:
            if state == "FAILED":
                rows = rows.filter(status=ManualMessageRecipient.Status.PENDING).exclude(last_error="")
            elif state not in ManualMessageRecipient.Status.values:
                return error_from_status(400, "接收状态无效")
            else:
                rows = rows.filter(status=state)
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(rows, request)
        result = [
            {
                "id": row.pk,
                "account_id": row.account_id,
                "account_no": row.account.account_no,
                "status": row.status,
                "attempts": row.attempts,
                "last_error": row.last_error,
                "message_id": row.message_id,
                "next_attempt_at": row.next_attempt_at if row.status == "PENDING" else None,
            }
            for row in page
        ]
        response = paginator.get_paginated_response(result)
        response.data["data"]["campaign"] = campaign_result(campaign)
        response.data["data"]["campaign"].update(preview=campaign.preview, detail=campaign.detail)
        return response

    @action(detail=False, methods=["post"], url_path="push-retry")
    def push_retry(self, request):
        raw_id, selected = request.data.get("campaign_id"), request.data.get("recipient_ids")
        if (
            type(raw_id) is not int
            or raw_id < 1
            or not isinstance(selected, list)
            or not selected
            or len(selected) > 200
            or any(type(item) is not int or item < 1 for item in selected)
        ):
            return error_from_status(400, "请选择群发记录及最多 200 个接收人")
        campaign = ManualMessageCampaign.objects.filter(pk=raw_id).first()
        if not campaign:
            return error_from_status(404, "群发记录不存在")
        selected = set(selected)
        if campaign.recipients.filter(pk__in=selected).count() != len(selected):
            return error_from_status(400, "所选接收人不属于该群发记录")
        process_campaign(campaign, target_ids=selected)
        return Response({"code": 0, "msg": "已处理所选接收人", "data": campaign_result(campaign)})
