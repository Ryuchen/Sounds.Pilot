from common.api_envelope import error_response, error_from_status
from .db_conflict import api_lock_conflict
from stores.db import transaction
from django.db.models import Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from orders.models import Order
from users.models import Achievement
from wallet.models import RechargeRecord
from .models import (Broadcast, LotteryCampaign, LotteryDraw, MemberProfile,
    MemberTag, PointLedger, RewardClaim, RewardItem, VipTier)
from .serializers import (CampaignSerializer, ClaimDetailsSerializer, ClaimSerializer, ContentSerializer,
    MemberEditSerializer, RewardSerializer, TierSerializer, lottery_daily_remaining, with_claim_return_status)
from .services import (ClaimReceiptReview, LotteryReceiptReview, LotteryRequestConflict, completed_consumption, draw_batch,
                       locked_profile, lottery_batch_draws, lottery_claim_original_cycle, lottery_rarity,
                       lottery_ten_guarantee, redeem)
from .provider_entitlement_lifecycle import provider_entitlement_edit
from .public_content import PUBLIC_CONTENT_LIMIT, current_content, published_content


class IsBoss(IsClubAccountAuthenticated):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.account.account_type == 'BOSS' and request.account.can_view


class IsPointsMember(IsClubAccountAuthenticated):
    def has_permission(self, request, view):
        from .kook_points import allowed_account
        return super().has_permission(request, view) and allowed_account(request.account)


def available_tags(account):
    tags = [{'key': f'tag:{tag.pk}', 'title': tag.title, 'priority': tag.priority,
        'highlighted': tag.highlighted, 'expires_at': tag.expires_at}
        for tag in MemberTag.objects.filter(account=account, is_active=True)
        .filter(~Q(event_key__startswith='claim:') | Q(reviewed_at__isnull=False, suspended_at__isnull=True))
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))]
    from .models import EarnedAchievement
    earned = EarnedAchievement.objects.filter(account=account, business_cycle=account.business_cycle)
    for item in Achievement.objects.filter(pk__in=earned.values('achievement_id')):
        tags.append({'key': f'achievement:{item.pk}', 'title': item.title,
            'priority': item.target if item.metric == 'amount' else 0,
            'highlighted': False, 'expires_at': None})
    return sorted(tags, key=lambda tag: (-tag['priority'], tag['key']))


def member_data(account):
    from orders.analytics import with_net_amount
    from wallet.models import Wallet
    from wallet.money import LEGACY_COIN_UNITS, convert_coin_units
    from wallet.recharge_receipts import recharges_with_posted_principal
    profile, _ = MemberProfile.objects.get_or_create(account=account)
    tags = available_tags(account)
    valid_keys = {tag['key'] for tag in tags}
    selected = [key for key in profile.selected_tags if key in valid_keys]
    preferred = [tag for key in selected for tag in tags if tag['key'] == key]
    units = (Wallet.objects.filter(account=account).values_list('coin_units_per_coin', flat=True)
             .first() or LEGACY_COIN_UNITS)
    recharges = RechargeRecord.objects.filter(account=account)
    posted = recharges_with_posted_principal().filter(account=account).order_by()
    if recharges.exclude(pk__in=posted.values('pk')).exists():
        recharge = None
    else:
        recharge = sum(convert_coin_units(row['total'], row['recharge_tx__coin_units_per_coin'], units)
                       for row in posted.values('recharge_tx__coin_units_per_coin').annotate(total=Sum('amount')))
    consumption = completed_consumption(account)
    tiers = VipTier.objects.select_related('boss_type').filter(active=True, boss_type__is_active=True).order_by('level')
    current = next((tier for tier in tiers if tier.boss_type_id == account.boss_type_id), None)
    upcoming = next((tier for tier in tiers if tier.level > (current.level if current else 0) and tier.recharge_threshold > consumption), None)
    boss_type = account.boss_type
    return {'points': profile.points_balance / 100, 'birthday': profile.birthday,
        'birthday_public': profile.birthday_public, 'selected_tags': selected,
        'tags': tags, 'display_tags': preferred or tags[:3], 'recharge_amount': recharge,
        'recharge_coin_units_per_coin': units,
        'consumption_amount': consumption, 'consumption_currency_unit': 'CNY_FEN', 'upgrade_basis':'CONFIRMED_CONSUMPTION',
        'business_cycle': account.business_cycle,
        'pending_consumption_amount': with_net_amount(Order.objects.filter(customer_account=account,business_cycle=account.business_cycle,
            status='COMPLETED',payment_status__in=Order.PAID_STATES,is_gift_snapshot=False,
            consumption_confirmed_at__isnull=True)).aggregate(value=Sum('_net_paid_amount'))['value'] or 0,
        'boss_type': {'id':boss_type.pk, 'name':boss_type.name, 'discount_rate':boss_type.discount_rate} if boss_type else None,
        'vip': TierSerializer(current).data if current else None,
        'next_vip': TierSerializer(upcoming).data if upcoming else None,
        'tiers': TierSerializer(tiers, many=True).data}


class MemberView(APIView):
    permission_classes = [IsBoss]
    def get(self, request):
        return Response({'code': 0, 'data': member_data(request.account)})
    @transaction.atomic
    def patch(self, request):
        serializer = MemberEditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile = locked_profile(request.account)
        data = serializer.validated_data
        if 'birthday' in data and profile.birthday and data['birthday'] != profile.birthday:
            raise serializers.ValidationError('生日已登记，修改请联系客服核对')
        if 'selected_tags' in data:
            allowed = {tag['key'] for tag in available_tags(request.account)}
            if any(key not in allowed for key in data['selected_tags']):
                raise serializers.ValidationError('只能展示自己已获得且未到期的标签')
        for key, value in data.items():
            setattr(profile, key, value)
        profile.save()
        if data.get('birthday_public') is False:
            Broadcast.objects.filter(account=request.account, kind='BIRTHDAY').update(is_visible=False)
        return Response({'code': 0, 'data': member_data(request.account)})


class HomeFeedView(APIView):
    permission_classes = [IsBoss]
    def get(self, request):
        now = timezone.now()
        qs = Broadcast.objects.filter(is_visible=True, published_at__isnull=False, starts_at__lte=now, expires_at__gt=now).order_by('-id')
        kind = request.query_params.get('kind', '')
        if kind:
            if kind == 'LOTTERY':
                qs = qs.filter(kind__startswith='LOTTERY')
            else:
                qs = qs.filter(kind=kind)
        page = serializers.IntegerField(min_value=1, max_value=10000).run_validation(request.query_params.get('page', 1))
        # Cursor pagination keeps realtime inserts from shifting older pages.
        before = request.query_params.get('before')
        if before:
            qs = qs.filter(pk__lt=serializers.IntegerField(min_value=1).run_validation(before))
        rows = list(qs[:31] if before else qs[(page - 1) * 30:page * 30 + 1])
        items = [{'id': row.pk, 'kind': row.kind, 'content': row.content, 'created_at': row.created_at} for row in rows[:30]]
        if 'page' in request.query_params or before:
            return Response({'code': 0, 'data': {'items': items, 'has_more': len(rows) > 30, 'next': rows[29].pk if len(rows) > 30 else None}})
        return Response({'code': 0, 'data': items})


class ContentView(APIView):
    permission_classes = [AllowAny]
    def get(self, request, pk=None):
        now = timezone.now()
        if pk:
            # 已发布活动到期后仍能从活动记录查看，未发布及下架内容不公开。
            qs = published_content(now).filter(Q(kind='HOT') | Q(ends_at__isnull=True) | Q(ends_at__gt=now))
            return Response({'code': 0, 'data': ContentSerializer(get_object_or_404(qs, pk=pk), context={"display_images": True}).data})
        if request.query_params.get('kind') == 'HOT':
            available = published_content(now) if request.query_params.get('archive') == '1' else current_content(now)
            qs = available.filter(kind='HOT').annotate(published_at=Coalesce('starts_at', 'created_at')).order_by('-published_at', '-id')
            page = serializers.IntegerField(min_value=1, max_value=10000).run_validation(request.query_params.get('page', 1))
            return Response({'code': 0, 'data': ContentSerializer(qs[(page - 1) * 30:page * 30], many=True, context={"display_images": True}).data})
        rows = current_content(now)[:PUBLIC_CONTENT_LIMIT]
        return Response({'code': 0, 'data': ContentSerializer(rows, many=True, context={"display_images": True}).data})


class PointsView(APIView):
    permission_classes = [IsPointsMember]
    def get(self, request):
        profile, _ = MemberProfile.objects.get_or_create(account=request.account)
        qs = PointLedger.objects.filter(account=request.account)
        before = request.query_params.get('before')
        if before:
            before = serializers.IntegerField(min_value=1).run_validation(before)
            qs = qs.filter(id__lt=before)
        rows = list(qs[:30])
        return Response({'code': 0, 'data': {'points': profile.points_balance / 100,
            'list': [{'id': row.pk, 'kind': row.kind, 'amount': row.amount / 100,
                'balance_after': row.balance_after / 100, 'remark': row.remark, 'created_at': row.created_at} for row in rows],
            'next': rows[-1].pk if len(rows) == 30 else None}})


class RewardsView(APIView):
    permission_classes = [IsPointsMember]
    def get(self, request):
        rows = RewardItem.objects.filter(is_active=True, in_shop=True,
            audience__in=['ALL',request.account.account_type]).exclude(kind=RewardItem.Kind.BALANCE)
        return Response({'code': 0, 'data': RewardSerializer(rows, many=True, context={'display_images':True}).data})


class RedeemView(APIView):
    permission_classes = [IsPointsMember]
    @api_lock_conflict
    def post(self, request):
        reward_id = serializers.IntegerField(min_value=1).run_validation(request.data.get('reward_id'))
        details = ClaimDetailsSerializer(data=request.data.get('details', {}))
        details.is_valid(raise_exception=True)
        expected = request.data.get('expected_point_cost')
        if expected is not None:
            expected = serializers.IntegerField(min_value=1).run_validation(expected)
        terms = request.data.get('expected_terms')
        if terms is not None:
            class TermsSerializer(serializers.Serializer):
                name = serializers.CharField(max_length=100)
                kind = serializers.ChoiceField(choices=RewardItem.Kind.choices)
                description = serializers.CharField(allow_blank=True, trim_whitespace=False)
                balance_amount = serializers.IntegerField(min_value=0)
                point_value = serializers.IntegerField(min_value=0)
                duration_days = serializers.IntegerField(min_value=0)
                duration_months = serializers.IntegerField(min_value=0)
                highlighted = serializers.BooleanField()
                service_id = serializers.IntegerField(min_value=1, allow_null=True)
            validated = TermsSerializer(data=terms); validated.is_valid(raise_exception=True); terms = dict(validated.validated_data)
        from .services import RewardPriceChanged, RewardTermsChanged, RewardUnavailable
        try:
            claim = redeem(request.account, reward_id, request.data.get('client_request_id'), details.validated_data, expected, terms)
        except RewardPriceChanged:
            return error_response(409, 'REWARD_PRICE_CHANGED', '兑换积分已变化，请核对最新价格后重新兑换')
        except RewardTermsChanged:
            return error_response(409, 'REWARD_TERMS_CHANGED', '兑换权益内容已变化，请核对最新内容后重新兑换')
        except RewardUnavailable as error:
            return error_response(400, 'REWARD_UNAVAILABLE', error.message_text)
        return Response({'code': 0, 'data': ClaimSerializer(claim).data})


class ClaimsView(APIView):
    permission_classes = [IsPointsMember]
    def get(self, request, pk=None):
        if pk:
            claim = get_object_or_404(with_claim_return_status(RewardClaim.objects.all()), pk=pk, account=request.account)
            return Response({'code': 0, 'data': ClaimSerializer(claim).data})
        rows = with_claim_return_status(RewardClaim.objects.filter(account=request.account).select_related('account')).order_by('-id')
        if 'page_size' not in request.query_params:
            return Response({'code': 0, 'data': ClaimSerializer(rows[:100], many=True).data})
        try:
            size = max(1, min(100, int(request.query_params['page_size'])))
            before = request.query_params.get('before')
            if before:
                before = int(before)
                if before < 1:
                    raise ValueError
                rows = rows.filter(id__lt=before)
        except (TypeError, ValueError):
            return error_from_status(400, '权益记录页码无效')
        window = list(rows[:size + 1])
        page = window[:size]
        return Response({'code': 0, 'data': {'items': ClaimSerializer(page, many=True).data,
                                             'next': page[-1].pk if len(window) > size else None}})
    @api_lock_conflict
    @provider_entitlement_edit
    @transaction.atomic
    def patch(self, request, pk):
        account = request.account
        if account.account_type == ClubAccount.AccountType.BOSS:
            # Follow retirement's account-before-claim lock order.
            account = ClubAccount.objects.select_for_update().get(pk=account.pk)
        claim = get_object_or_404(RewardClaim.objects.select_for_update(), pk=pk, account=account)
        physical = claim.kind_snapshot == RewardItem.Kind.PHYSICAL
        if (physical and claim.source == 'LOTTERY') or (
                (physical or claim.status == RewardClaim.Status.PENDING)
                and LotteryDraw.objects.filter(claim=claim).exists()):
            if (account.account_type != ClubAccount.AccountType.BOSS or not account.is_active or not account.can_login
                    or account.boss_session_generation != request.account.boss_session_generation):
                raise AuthenticationFailed('登录已失效，请重新登录')
            if not account.can_view:
                raise PermissionDenied('当前账号无权查看或修改中奖权益')
            try:
                original_cycle = lottery_claim_original_cycle(claim)
            except ClaimReceiptReview as error:
                return error_response(409, error.default_code, str(error.detail))
            if (not account.license_membership_active or account.business_cycle != request.account.business_cycle
                    or original_cycle != account.business_cycle):
                return error_response(409, 'CLAIM_CYCLE_CHANGED', '中奖权益不属于当前业务周期，请联系客服核对')
        suspended_tag = None
        if claim.status == 'COMPLETED' and claim.kind_snapshot == 'TAG':
            suspended_tag = MemberTag.objects.select_for_update().filter(account=claim.account,
                event_key=f'claim:{claim.pk}:tag', is_active=True, suspended_at__isnull=False).first()
            if suspended_tag and suspended_tag.expires_at and suspended_tag.expires_at <= timezone.now():
                suspended_tag = None
        if claim.status != 'PENDING' and not suspended_tag:
            return error_response(409, 'CLAIM_NOT_EDITABLE', '权益状态已变化或标签已到期，资料未保存，请联系客服')
        expected = request.data.get('expected_details')
        if expected is not None and not isinstance(expected, dict):
            raise serializers.ValidationError('交付资料格式无效')
        details = ClaimDetailsSerializer(data=request.data.get('details', {}))
        details.is_valid(raise_exception=True)
        if suspended_tag:
            title = details.validated_data.get('tag', '').strip()
            if not title:
                raise serializers.ValidationError('请填写需要重新审核的 TAG')
            # 保留已发放内容和到期时间；新内容仅在客服审核通过后应用。
            desired = {**claim.details, 'tag': title}
        else:
            desired = details.validated_data
        # A lost response can be retried even though the previously observed
        # version is stale, provided the stored result already matches exactly.
        if claim.details == desired:
            return Response({'code':0,'data':ClaimSerializer(claim).data})
        if expected is not None and claim.details != expected:
            return error_response(409, 'CLAIM_DETAILS_CHANGED', '交付资料已在其他位置更新，请核对最新资料')
        old_tag = str(claim.details.get('tag', '')).strip()
        claim.details = desired
        if not suspended_tag and claim.kind_snapshot == 'TAG' and str(claim.details.get('tag', '')).strip() != old_tag:
            claim.tag_revision_required = False
        claim.save(update_fields=['details', 'tag_revision_required'])
        from .notifier import notify_claims_after_commit, notify_member_points_after_commit
        notify_claims_after_commit()
        notify_member_points_after_commit(claim.account_id)
        return Response({'code': 0, 'data': ClaimSerializer(claim).data})


class LotteryView(APIView):
    permission_classes = [IsBoss]
    def get(self, request):
        selected = request.query_params.get('campaign_id')
        if selected is None:
            campaign = _open_lottery_campaigns().order_by('-id').first()
        else:
            campaign_id = serializers.IntegerField(min_value=1).run_validation(selected)
            campaign = get_object_or_404(_open_lottery_campaigns(), pk=campaign_id)
        return Response({'code': 0, 'data': CampaignSerializer(campaign, context={'display_images':True, 'account':request.account}).data if campaign else None})
    @api_lock_conflict
    def post(self, request):
        campaign_id = serializers.IntegerField(min_value=1).run_validation(request.data.get('campaign_id'))
        version = serializers.IntegerField(min_value=1).run_validation(request.data.get('version'))
        campaign = get_object_or_404(LotteryCampaign, pk=campaign_id)
        count = request.data.get('count', 1)
        if type(count) is not int or count not in (1, 10):
            raise serializers.ValidationError('抽奖次数仅支持 1 次或 10 次')
        try:
            batch = draw_batch(request.account, campaign_id, request.data.get('client_request_id'), version, count=count)
        except (LotteryReceiptReview, LotteryRequestConflict) as error:
            return error_response(409, error.default_code, str(error.detail))
        draws = [{'id': row.pk, 'prize_id': row.prize_id, 'point_cost': row.point_cost,
            'claim': ClaimSerializer(row.claim).data, 'rarity': row.rarity or lottery_rarity(row.prize.reward),
            'is_pity': row.is_pity, 'pity_before': row.pity_before, 'pity_after': row.pity_after,
            'is_ten_guarantee': row.is_ten_guarantee}
            for row in lottery_batch_draws(batch)]
        # 抽奖与幂等重放均返回当前可用次数；积分和保底仍取原批次快照。
        campaign.refresh_from_db()
        data = {'batch_id': batch.pk, 'count': batch.count, 'total_point_cost': batch.total_point_cost,
            'points_balance': batch.points_balance / 100, 'pity': batch.pity_snapshot, 'draws': draws,
            'daily_remaining': lottery_daily_remaining(request.account, campaign),
            'ten_guarantee': lottery_ten_guarantee(campaign)}
        if count == 1:
            data.update({key: draws[0][key] for key in ['id', 'prize_id', 'point_cost', 'claim']})
        return Response({'code': 0, 'data': data})


def _open_lottery_campaigns():
    from django.db.models import Q
    now = timezone.now()
    return (LotteryCampaign.objects.filter(enabled=True)
            .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
            .filter(Q(ends_at__isnull=True) | Q(ends_at__gt=now)))


class OpenLotteryCampaignsView(APIView):
    """List only this store's currently open campaigns for the signed-in boss."""
    permission_classes = [IsBoss]

    def get(self, request):
        try:
            size = int(request.query_params.get('page_size', 20))
            before = request.query_params.get('before')
            before = int(before) if before is not None else None
            if not 1 <= size <= 100 or (before is not None and before < 1):
                raise ValueError
        except (TypeError, ValueError):
            return error_from_status(400, '活动列表页码无效')
        campaigns = _open_lottery_campaigns().order_by('-id')
        if before is not None:
            campaigns = campaigns.filter(id__lt=before)
        window = list(campaigns[:size + 1])
        items = window[:size]
        return Response({'code': 0, 'data': {
            'items': CampaignSerializer(items, many=True, context={'display_images': True, 'account': request.account}).data,
            'next': items[-1].pk if len(window) > size else None,
        }})
