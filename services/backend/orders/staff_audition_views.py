"""Store APIs for SA05. Each write is scoped to the authenticated role."""
from hashlib import sha256

from django.db import DatabaseError, InterfaceError
from django.db.models import Q
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError

from chat.models import ChatSession
from club_accounts.authentication import ClubAccountAuthentication, ClubAccountAuthenticationUnavailable
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from club_accounts.tokens import account_for_claims
from console.permissions import get_account_permissions
from stores.db import transaction
from wallet.services import DERIVED_KEY_PREFIX

from common.api_envelope import error_response
from .models import Order, ServiceItem, StaffAudition, StaffAuditionCandidate, StaffAuditionConfirmation, StaffAuditionGroup
from .staff_audition_checkout import (ConfirmedAuditionPayment, confirmed_quote, quote_units, read_quote, signed_quote, terms,
                                      verify_original_confirmation, verify_service)
from .staff_auditions import (
    ACTIVE, WAITING, AuditionConflict, check_boss, check_staff, candidate_recipients, creation_deadline,
    eligibility, end, expire_if_due, locked_audition, locked_session, members, notice, notify_ended_candidates,
    notify_messages_after_commit, own_recording, recording_is_current, require_new_dispatch, staff_allowed,
    store_now, verify_candidate,
)


class AuditionInput(serializers.Serializer):
    def to_internal_value(self, data):
        if hasattr(data, 'keys') and set(data.keys()) - self.fields.keys():
            raise serializers.ValidationError('包含此操作不接受的字段')
        return super().to_internal_value(data)


class RequestInput(AuditionInput):
    client_request_id = serializers.CharField(max_length=64)

    def validate_client_request_id(self, value):
        if value.startswith(DERIVED_KEY_PREFIX):
            raise serializers.ValidationError('请求号无效')
        return value


class CreateInput(RequestInput):
    session_id = serializers.IntegerField(min_value=1)
    service_id = serializers.IntegerField(min_value=1)
    game_rounds = serializers.IntegerField(min_value=1, max_value=999, default=1)
    game_region = serializers.CharField(max_length=50, allow_blank=True, default='')
    game_nickname = serializers.CharField(max_length=50, allow_blank=True, default='')
    game_uid = serializers.CharField(max_length=50, allow_blank=True, default='')
    remark = serializers.CharField(max_length=255, allow_blank=True, default='')
    provider_gender = serializers.ChoiceField(choices=Order.ProviderGender.values, default='ANY')


class GroupInput(AuditionInput):
    name = serializers.CharField(max_length=80)
    member_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), min_length=1, max_length=50)


class OpenInput(AuditionInput):
    group_id = serializers.IntegerField(min_value=1)


class RecordingInput(AuditionInput):
    recording_id = serializers.IntegerField(min_value=1)


class CandidateInput(RecordingInput):
    partner_id = serializers.IntegerField(min_value=1, allow_null=True, default=None)


class QuoteInput(AuditionInput):
    candidate_id = serializers.IntegerField(min_value=1)
    payment_method = serializers.ChoiceField(choices=['WALLET'])
    user_coupon_id = serializers.IntegerField(min_value=1, required=False)
    discount_selection_token = serializers.CharField(max_length=8192, required=False)
    gift_balance_amount = serializers.IntegerField(min_value=0, max_value=2147483647, default=0)
    compensation_balance_amount = serializers.IntegerField(min_value=0, max_value=2147483647, default=0)


class ConfirmationInput(RequestInput):
    quote_token = serializers.CharField(max_length=16384)


class ExecutionInput(RequestInput):
    confirmation_id = serializers.IntegerField(min_value=1)


def parse(serializer, request):
    fields = serializer(data=request.data)
    fields.is_valid(raise_exception=True)
    return fields.validated_data


def ok(data):
    return Response({'code': 0, 'data': data})


def expired():
    return error_response(409, 'STAFF_AUDITION_EXPIRED', '委托已超时')


def latest(audition):
    return audition.confirmations.order_by('-pk').first()


def confirmation_data(confirmation, *, check_posting=False):
    data = {'id': confirmation.pk, 'candidate_id': confirmation.candidate_id, 'confirmed_at': confirmation.confirmed_at}
    try:
        return {**data, 'quote': confirmed_quote(confirmation, check_posting=check_posting)}
    except AuditionConflict:
        return {**data, 'quote': None, 'quote_status': 'REVIEW'}


def summary(audition):
    return {'id': audition.pk, 'status': audition.status, 'group_id': audition.group_id,
            'service_id': audition.service_id, 'service': audition.terms, 'expires_at': audition.expires_at,
            'order_id': audition.order_id}


def candidate_data(request, candidate, *, playback=False):
    from common.private_media import private_media_url

    entries = []
    for account, cycle, recording in members(candidate):
        available = not candidate.withdrawn_at and recording_is_current(account, cycle, recording)
        url = private_media_url(request, recording.audio, audition_candidate=candidate.pk) if playback and available else ''
        nickname = ''
        if account.business_cycle == cycle:
            nickname = (account.nickname or '').strip()
            if not nickname:
                profile = getattr(account, 'escort_profile', None)
                nickname = (profile.display_name or '').strip() if profile else ''
        entries.append({'account_id': account.pk, 'nickname': nickname, 'recording_submitted': bool(available),
                        'recording': {'id': recording.pk, 'title': recording.title, 'audio_url': url,
                                      'duration_ms': recording.duration_ms} if url else None})
    return {'id': candidate.pk, 'members': entries, 'withdrawn': candidate.withdrawn_at is not None,
            'ready': all(member['recording_submitted'] for member in entries)}


def detail(request, audition, *, staff=False):
    body = summary(audition)
    candidates = audition.candidates.select_related(
        'lead', 'partner', 'lead_recording', 'partner_recording', 'lead__escort_profile', 'partner__escort_profile')
    boss = request.account.account_type == ClubAccount.AccountType.BOSS
    if not (boss or staff):
        candidates = candidates.filter(Q(lead=request.account, lead_cycle=request.account.business_cycle)
                                       | Q(partner=request.account, partner_cycle=request.account.business_cycle))
    body['candidates'] = [candidate_data(request, candidate, playback=boss) for candidate in candidates.order_by('pk')]
    if boss or staff:
        confirmation = latest(audition)
        confirmed = (confirmation_data(confirmation, check_posting=audition.status == StaffAudition.Status.EXECUTED)
                     if confirmation else None)
        body.update(session_id=audition.session_id, boss_id=audition.boss_id, details=audition.details,
                    confirmation=confirmed,
                    opened_by_id=audition.opened_by_id, executed_by_id=audition.executed_by_id,
                    ended_at=audition.ended_at)
    return body


class StoreAuditionView(APIView):
    permission_classes = [IsClubAccountAuthenticated]
    throttle_scope = 'order_write'


class AuditionListView(StoreAuditionView):
    def get(self, request):
        account = request.account
        if account.account_type == ClubAccount.AccountType.BOSS:
            rows = StaffAudition.objects.filter(boss=account, boss_cycle=account.business_cycle).order_by('-pk')[:50]
            return ok([summary(row) for row in rows])
        if account.account_type != ClubAccount.AccountType.PROVIDER:
            raise PermissionDenied('请从客服工作台查看')
        now = store_now()
        rows = StaffAudition.objects.filter(status='OPEN', expires_at__gt=now).select_related('service').order_by('-pk')[:50]
        available = []
        for row in rows:
            try:
                verify_service(row, row.service)
                eligibility(row.service, row.details['provider_gender'], account)
            except AuditionConflict:
                continue
            available.append(summary(row))
        return ok(available)

    def post(self, request):
        account = request.account
        if account.account_type != ClubAccount.AccountType.BOSS:
            raise PermissionDenied('仅老板可委托客服代派试音')
        data = parse(CreateInput, request)
        session_id = data.pop('session_id')
        service_id = data.pop('service_id')
        request_id = data.pop('client_request_id')
        with transaction.atomic():
            session = ChatSession.objects.select_for_update().filter(pk=session_id, account=account).first()
            if not session:
                raise NotFound('咨询会话不存在')
            previous = StaffAudition.objects.filter(boss=account, client_request_id=request_id).first()
            if previous:
                check_boss(previous, account)
                if (previous.session_id, previous.service_id, previous.details) != (session_id, service_id, data):
                    raise AuditionConflict('原委托请求号已用于其他内容')
                return ok(summary(previous))
            require_new_dispatch()
            service = ServiceItem.objects.filter(pk=service_id, is_active=True).select_related('service_category').first()
            if (not service or service.is_addon or service.fulfillment_provider_count not in (1, 2)
                    or (service.service_category and service.service_category.is_gift)):
                raise serializers.ValidationError('此服务暂不可发起代派试音')
            if data['provider_gender'] != 'ANY' and service.service_type != 'COMPANION':
                raise serializers.ValidationError('仅陪玩服务可选性别')
            from .account_fields import validate as validate_fields
            from .gameplay import validate_service_gameplay
            validate_service_gameplay(service, data['game_rounds'], companion_assignment=service.fulfillment_provider_count == 2)
            validate_fields(service, data)
            now = store_now()
            audition = StaffAudition.objects.create(session=session, boss=account, boss_cycle=account.business_cycle,
                service=service, terms=terms(service), details=data, client_request_id=request_id, created_at=now,
                expires_at=creation_deadline(now))
            if session.claimed_by_id:
                notice(audition, session.claimed_by_id, '收到老板的代派试音委托')
            return ok(summary(audition))


class AuditionDetailView(StoreAuditionView):
    def get(self, request, audition_id):
        audition = StaffAudition.objects.filter(pk=audition_id).select_related('service').first()
        if not audition:
            raise NotFound('委托不存在')
        account = request.account
        if account.account_type == ClubAccount.AccountType.BOSS:
            check_boss(audition, account)
        elif account.account_type == ClubAccount.AccountType.PROVIDER:
            if audition.status == 'OPEN' and store_now(audition) < audition.expires_at:
                eligibility(audition.service, audition.details['provider_gender'], account)
            elif not audition.candidates.filter(Q(lead=account, lead_cycle=account.business_cycle)
                                               | Q(partner=account, partner_cycle=account.business_cycle)).exists():
                raise NotFound('委托不存在')
        else:
            raise NotFound('委托不存在')
        return ok(detail(request, audition))


class AuditionTeammateView(StoreAuditionView):
    def get(self, request, audition_id):
        from users.models import EscortProfile

        account = request.account
        if account.account_type != ClubAccount.AccountType.PROVIDER:
            raise PermissionDenied('仅陪玩可选择队友')
        audition = StaffAudition.objects.filter(pk=audition_id, status='OPEN').select_related('service').first()
        if not audition or audition.terms['fulfillment_provider_count'] != 2 or store_now(audition) >= audition.expires_at:
            raise NotFound('当前委托不可组队')
        verify_service(audition, audition.service)
        gender = audition.details['provider_gender']
        eligibility(audition.service, gender, account)
        after = serializers.IntegerField(min_value=0).run_validation(request.query_params.get('after', 0))
        search = serializers.CharField(max_length=50, allow_blank=True).run_validation(request.query_params.get('q', ''))
        profiles = EscortProfile.objects.filter(pk__gt=after, account__account_type='PROVIDER',
            account__is_active=True, account__can_login=True, account__license_membership_active=True,
            is_verified=True, display_name__icontains=search).exclude(account=account).select_related(
            'account', 'user', 'level').order_by('pk')
        page = list(profiles[:51])
        rows = []
        for profile in page[:50]:
            try:
                eligibility(audition.service, gender, profile.account, profile=profile)
            except AuditionConflict:
                continue
            rows.append({'account_id': profile.account_id, 'nickname': profile.display_name})
        return ok({'items': rows, 'next_after': page[49].pk if len(page) > 50 else None})


class AuditionCandidateView(StoreAuditionView):
    def post(self, request, audition_id):
        data = parse(CandidateInput, request)
        lead = request.account
        if lead.account_type != ClubAccount.AccountType.PROVIDER:
            raise PermissionDenied('仅陪玩可报名试音')
        with transaction.atomic():
            audition, _ = locked_audition(audition_id)
            now = store_now(audition)
            if expire_if_due(audition, now):
                return expired()
            prior = audition.candidates.filter(lead=lead, lead_cycle=lead.business_cycle).first()
            if prior:
                if (prior.lead_recording_id, prior.partner_id) != (data['recording_id'], data['partner_id']):
                    raise AuditionConflict('已提交其他报名，请核对原报名')
                return ok(candidate_data(request, prior))
            if audition.status != 'OPEN':
                raise AuditionConflict('当前委托未开放试音报名')
            require_new_dispatch()
            verify_service(audition, audition.service)
            eligibility(audition.service, audition.details['provider_gender'], lead)
            partner_id = data['partner_id']
            if bool(partner_id) != (audition.terms['fulfillment_provider_count'] == 2) or partner_id == lead.pk:
                raise serializers.ValidationError('请选择与委托人数相符的队伍')
            partner = None
            if partner_id:
                partner = ClubAccount.objects.filter(pk=partner_id, account_type='PROVIDER').first()
                if not partner:
                    raise NotFound('队友不存在')
                eligibility(audition.service, audition.details['provider_gender'], partner)
            row = StaffAuditionCandidate.objects.create(audition=audition, lead=lead, lead_cycle=lead.business_cycle,
                lead_recording=own_recording(lead, data['recording_id']), partner=partner,
                partner_cycle=partner.business_cycle if partner else None, created_at=now)
            if partner:
                notice(audition, partner.pk, '收到客服代派试音的组队邀请', cycle=partner.business_cycle)
            else:
                notice(audition, audition.boss_id, '客服代派试音已有录音可试听', cycle=audition.boss_cycle)
            return ok(candidate_data(request, row))


class AuditionCandidateActionView(StoreAuditionView):
    def post(self, request, audition_id, candidate_id, action):
        account = request.account
        if account.account_type != ClubAccount.AccountType.PROVIDER:
            raise PermissionDenied('仅报名成员可处理试音报名')
        data = parse(RecordingInput if action == 'confirm' else AuditionInput, request)
        with transaction.atomic():
            audition, _ = locked_audition(audition_id)
            now = store_now(audition)
            if expire_if_due(audition, now):
                return expired()
            candidate = audition.candidates.filter(pk=candidate_id).filter(
                Q(lead=account, lead_cycle=account.business_cycle)
                | Q(partner=account, partner_cycle=account.business_cycle)).first()
            if not candidate or (action == 'confirm' and candidate.partner_id != account.pk):
                raise NotFound('试音报名不存在')
            if action == 'confirm' and candidate.partner_recording_id == data['recording_id']:
                return ok(candidate_data(request, candidate))
            if action == 'withdraw' and candidate.withdrawn_at:
                return ok(candidate_data(request, candidate))
            if audition.status != 'OPEN' or candidate.withdrawn_at:
                raise AuditionConflict('当前报名不可变更')
            if action == 'confirm':
                if candidate.partner_recording_id:
                    raise AuditionConflict('已提交其他录音，请核对原报名')
                require_new_dispatch()
                verify_service(audition, audition.service)
                eligibility(audition.service, audition.details['provider_gender'], account)
                candidate.partner_recording = own_recording(account, data['recording_id'])
                candidate.partner_confirmed_at = now
                candidate.save(update_fields=['partner_recording', 'partner_confirmed_at'])
                notice(audition, audition.boss_id, '客服代派双陪录音已齐，可试听', cycle=audition.boss_cycle)
            elif action == 'withdraw':
                candidate.withdrawn_at = now
                candidate.save(update_fields=['withdrawn_at'])
            else:
                raise NotFound('试音报名操作不存在')
            return ok(candidate_data(request, candidate))


class BossAuditionActionView(StoreAuditionView):
    def post(self, request, audition_id, action):
        input_type = {'quote': QuoteInput, 'confirm': ConfirmationInput, 'cancel': AuditionInput}.get(action)
        if not input_type:
            raise NotFound('委托操作不存在')
        data = parse(input_type, request)
        with transaction.atomic():
            audition, _ = locked_audition(audition_id)
            check_boss(audition, request.account)
            if action == 'confirm':
                digest = sha256(data['quote_token'].encode()).hexdigest()
                prior = audition.confirmations.filter(client_request_id=data['client_request_id']).first()
                if prior:
                    if prior.token_digest != digest:
                        raise AuditionConflict('原确认请求号已用于其他报价')
                    verify_original_confirmation(prior, data['quote_token'])
                    return ok({**summary(audition), 'confirmation': confirmation_data(prior)})
            now = store_now(audition)
            if expire_if_due(audition, now):
                return expired()
            if action == 'cancel':
                if audition.status == 'CANCELLED':
                    return ok(summary(audition))
                if audition.status not in WAITING:
                    raise AuditionConflict('当前委托不可撤回')
                end(audition, StaffAudition.Status.CANCELLED, now, request.account)
                return ok(summary(audition))
            if audition.status not in ACTIVE:
                raise AuditionConflict('当前委托不可确认')
            require_new_dispatch()
            if action == 'quote':
                candidate = audition.candidates.filter(pk=data.pop('candidate_id')).first()
                if not candidate:
                    raise NotFound('报名不存在')
                quote, token = signed_quote(audition, candidate, data)
                if expire_if_due(audition, store_now(audition)):
                    return expired()
                return ok({**quote, 'quote_token': token, 'expires_at': audition.expires_at})
            session = locked_session(audition)
            candidate, quote = read_quote(audition, data['quote_token'])
            now = store_now(audition)
            if expire_if_due(audition, now):
                return expired()
            confirmation = StaffAuditionConfirmation.objects.create(audition=audition, candidate=candidate,
                client_request_id=data['client_request_id'], token_digest=digest, quote=quote,
                quote_coin_units_per_coin=quote_units(quote['quote']), confirmed_at=now)
            audition.status = StaffAudition.Status.CONFIRMED
            audition.save(update_fields=['status'])
            if session.claimed_by_id:
                notice(audition, session.claimed_by_id, '老板已确认代派试音人选与付款方式')
            for account_id, cycle in candidate_recipients(audition):
                notify_messages_after_commit(account_id, business_cycle=cycle)
            return ok({**summary(audition), 'confirmation': confirmation_data(confirmation)})


class StaffAuditionGroupView(StoreAuditionView):
    def get(self, request):
        if not staff_allowed(request.account):
            raise PermissionDenied('需要客服派单和咨询权限')
        groups = StaffAuditionGroup.objects.order_by('pk')
        if 'chat:supervise' not in get_account_permissions(request.account):
            groups = groups.filter(members=request.account)
        return ok(list(groups.values('id', 'name')))

    def post(self, request):
        if not staff_allowed(request.account) or 'chat:supervise' not in get_account_permissions(request.account):
            raise PermissionDenied('需要客服主管权限')
        data = parse(GroupInput, request)
        ids = set(data['member_ids'])
        accounts = list(ClubAccount.objects.filter(pk__in=ids, is_active=True, can_login=True))
        if len(accounts) != len(ids) or not all(staff_allowed(account) for account in accounts):
            raise serializers.ValidationError('派单组成员须为本店获授权的客服')
        with transaction.atomic():
            group, _ = StaffAuditionGroup.objects.get_or_create(name=data['name'])
            group = StaffAuditionGroup.objects.select_for_update().get(pk=group.pk)
            if StaffAudition.objects.filter(active_group=group).exists():
                if set(group.members.values_list('pk', flat=True)) != ids:
                    raise AuditionConflict('本组有正在处理的试音，完成后可调整人员')
            else:
                group.members.set(accounts)
        return ok({'id': group.pk, 'name': group.name})


class StaffAuditionView(StoreAuditionView):
    def get(self, request, audition_id=None):
        account = request.account
        if not staff_allowed(account):
            raise PermissionDenied('需要客服派单和咨询权限')
        if audition_id is None:
            rows = StaffAudition.objects.order_by('-pk')
            if 'chat:supervise' not in get_account_permissions(account):
                rows = rows.filter(session__claimed_by=account).filter(Q(group__isnull=True) | Q(group__members=account))
            return ok([{**summary(row), 'session_id': row.session_id} for row in rows[:50]])
        audition = StaffAudition.objects.filter(pk=audition_id).select_related('session', 'group').first()
        if not audition:
            raise NotFound('委托不存在')
        check_staff(account, audition.session, audition.group)
        body = detail(request, audition, staff=True)
        if StaffAudition.objects.filter(pk=audition.pk, session__claimed_by=account, group__members=account).exists():
            body['execution_request_id'] = audition.execution_request_id or None
        return ok(body)


class StaffAuditionActionView(StoreAuditionView):
    def post(self, request, audition_id, action):
        from club_accounts.provider_lifecycle import ProviderLifecycleError
        from wallet.book_write_gate import WalletBookWritePaused, admit_wallet_write

        account = request.account
        if not staff_allowed(account):
            raise PermissionDenied('需要客服派单和咨询权限')
        input_type = {'open': OpenInput, 'execute': ExecutionInput}.get(action)
        if not input_type:
            raise NotFound('委托操作不存在')
        data = parse(input_type, request)
        referral = None
        prepared_confirmation_id = None
        if action == 'execute':
            from .services import ensure_provider_dispatch_locks
            target = StaffAuditionConfirmation.objects.filter(audition_id=audition_id, pk=data['confirmation_id'])
            # Create mutexes outside the business transaction, after the staff can view this audition.
            preliminary = StaffAudition.objects.filter(pk=audition_id).select_related('session', 'group').first()
            if not preliminary:
                raise NotFound('委托不存在')
            check_staff(account, preliminary.session, preliminary.group, for_write=True)
            confirmation = target.select_related('candidate').first()
            if confirmation and preliminary.status != 'EXECUTED':
                ensure_provider_dispatch_locks(confirmation.candidate.provider_ids)
                prepared_confirmation_id = confirmation.pk
                try:
                    referral = ConfirmedAuditionPayment(preliminary, confirmation).referral_snapshot()
                except (ProviderLifecycleError, ValueError) as exc:
                    raise AuditionConflict(str(exc)) from exc
        with transaction.atomic():
            paused = None
            if action == 'execute' and preliminary.status != 'EXECUTED':
                try:
                    admit_wallet_write()
                except WalletBookWritePaused as exc:
                    paused = exc
            audition, group = locked_audition(audition_id, group_id=data.get('group_id'))
            session = locked_session(audition)
            replaying = action == 'execute' and audition.status == StaffAudition.Status.EXECUTED
            if replaying:
                # The session or staff membership can change while this request waits for the group lock.
                try:
                    if isinstance(request.successful_authenticator, ClubAccountAuthentication):
                        current = account_for_claims(request.auth)
                    else:
                        current = ClubAccount.objects.filter(pk=account.pk).first()
                except TokenError as exc:
                    raise PermissionDenied('账号状态已变化，请重新登录') from exc
                except (DatabaseError, InterfaceError) as exc:
                    raise ClubAccountAuthenticationUnavailable() from exc
                if (not current or current.pk != account.pk or current.business_cycle != account.business_cycle
                        or not current.license_membership_active):
                    raise PermissionDenied('账号状态已变化，请重新登录')
                account = current
            check_staff(account, session, group, for_write=True)
            if replaying:
                confirmation = latest(audition)
                if confirmation is None or (audition.execution_request_id, confirmation.pk) != (
                        data['client_request_id'], data['confirmation_id']):
                    raise AuditionConflict('委托已执行，请核对原订单')
                posting = ConfirmedAuditionPayment(audition, confirmation).original_posting(request)
                return ok({**summary(audition), **({'payment': posting} if posting else {})})
            if paused is not None:
                raise paused
            now = store_now(audition)
            if expire_if_due(audition, now):
                return expired()
            require_new_dispatch()
            if action == 'open':
                return self.open(request, audition, group, data['group_id'], now)
            if prepared_confirmation_id is None:
                raise AuditionConflict('请使用老板本人最新确认的人选和付款方式')
            return self.execute(request, audition, data, referral)

    @staticmethod
    def open(request, audition, group, group_id, now):
        if audition.status in ACTIVE and audition.group_id == group_id:
            return ok(summary(audition))
        if audition.status != 'REQUESTED':
            raise AuditionConflict('当前委托不可重新开放试音')
        occupied = StaffAudition.objects.select_for_update().filter(active_group=group).first()
        if occupied and not expire_if_due(occupied, now):
            raise AuditionConflict('本组已有待处理的试音委托')
        verify_service(audition, audition.service)
        check_boss(audition, audition.boss)
        audition.group = audition.active_group = group
        audition.opened_by = request.account
        audition.opened_at = now
        audition.status = StaffAudition.Status.OPEN
        audition.save(update_fields=['group', 'active_group', 'opened_by', 'opened_at', 'status'])
        notice(audition, audition.boss_id, '客服已开始征集试音', cycle=audition.boss_cycle)
        return ok(summary(audition))

    @staticmethod
    def execute(request, audition, data, referral):
        from club_accounts.provider_lifecycle import ProviderLifecycleError
        from console.views import OrderViewSet
        from .referral_cycle import lock

        confirmation = latest(audition)
        if audition.status != 'CONFIRMED' or not confirmation or confirmation.pk != data['confirmation_id']:
            raise AuditionConflict('请使用老板本人最新确认的人选和付款方式')
        verify_service(audition, audition.service)
        verify_candidate(audition, confirmation.candidate)
        payment = ConfirmedAuditionPayment(audition, confirmation)
        checkout = payment.request(request, data['client_request_id'])
        try:
            if referral is not None:
                lock(referral)
                checkout._dispatch_referral_lifecycle = (audition.boss_id, referral)
        except (ProviderLifecycleError, ValueError) as exc:
            raise AuditionConflict(str(exc)) from exc
        result = OrderViewSet()._quick_dispatch(checkout, audition_payment=payment)
        if result.data['code'] != 0:
            return Response(result.data, status=max(400, result.status_code))
        audition.order_id = result.data['data']['id']
        audition.executed_by = request.account
        audition.execution_request_id = data['client_request_id']
        audition.ended_at = store_now(audition)
        audition.active_group_id = None
        audition.status = StaffAudition.Status.EXECUTED
        audition.save(update_fields=['order', 'executed_by', 'execution_request_id', 'ended_at', 'active_group', 'status'])
        notify_ended_candidates(audition, excluding=confirmation.candidate.provider_ids)
        posting = result.data['data'].get('payment')
        return ok({**summary(audition), **({'payment': posting} if posting else {})})
