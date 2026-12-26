from collections.abc import Mapping

from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.models import ClubAccount
from console.models import AdminAuditLog
from console.permissions import HasConsolePerm, get_account_permissions, is_console_account
from stores.context import current_store
from stores.db import transaction
from stores.license_benefits import LicenseDecisionUnavailable, check_new_benefits
from wallet.models import IdempotencyKey, Transaction
from wallet.money import COIN_HUNDREDTHS, coin_amount_limit
from wallet.receipts import fingerprint_for
from wallet.services import DERIVED_KEY_PREFIX, claim_idempotency_key
from wallet.store_card_payment import StoreCardOrderPayment

from .db_conflict import api_lock_conflict
from .invite_reward import (
    CARD_PAYMENT_CUTOFF, PAYMENT_CUTOFF, RULE_SCOPE as SCOPE, InviteRewardConflict, _published_cutoffs, rule_data,
)
from .models import ClubOperationConfig, InviteRewardRuleVersion
from .services import config


class InviteRewardRuleInput(serializers.Serializer):
    client_request_id = serializers.CharField(max_length=64)
    expected_version = serializers.IntegerField(min_value=0, max_value=2**63 - 1)
    minimum_net_coin_hundredths = serializers.IntegerField(min_value=0, max_value=coin_amount_limit(COIN_HUNDREDTHS))
    reward_point_hundredths = serializers.IntegerField(min_value=1, max_value=9_000_000_000_000_000)

    def validate_client_request_id(self, value):
        if not value.isprintable() or value.lower().startswith(DERIVED_KEY_PREFIX):
            raise serializers.ValidationError('请填写有效的操作编号')
        return value


def _current_version():
    return InviteRewardRuleVersion.objects.order_by('-effective_at', '-pk').first()


class InviteRewardRuleView(APIView):
    permission_classes = [HasConsolePerm]
    default_perm = 'engagement:view'
    required_perms = {'put': 'engagement:edit'}

    def get_permissions(self):
        self.default_perm = 'engagement:edit' if self.request.method == 'PUT' else 'engagement:view'
        return super().get_permissions()

    def _actor(self, request):
        store = current_store()
        actor = request.account
        if store is None or actor._state.db != store.database_alias:
            raise PermissionDenied('请从本店入口核对邀请奖励配置')
        return actor

    def get(self, request):
        self._actor(request)
        return Response({'code': 0, 'data': rule_data(_current_version())})

    @api_lock_conflict
    @transaction.atomic
    def put(self, request):
        actor = self._actor(request)
        form = InviteRewardRuleInput(data=request.data)
        if not isinstance(request.data, Mapping) or set(request.data) != set(form.fields):
            raise serializers.ValidationError('请提交最低净实付、奖励积分、配置版本和操作编号')
        form.is_valid(raise_exception=True)
        requested = dict(form.validated_data)
        key = requested.pop('client_request_id')

        config()
        ClubOperationConfig.objects.select_for_update().get(pk=1)
        current_actor = ClubAccount.objects.filter(pk=actor.pk, business_cycle=actor.business_cycle,
                                                   account_type=ClubAccount.AccountType.STAFF).first()
        if not is_console_account(current_actor) or 'engagement:edit' not in get_account_permissions(current_actor):
            raise PermissionDenied('本店邀请奖励配置权限已变化，请重新登录核对')

        fingerprint = fingerprint_for(request.path, {**requested, 'actor_cycle': current_actor.business_cycle})
        requests = IdempotencyKey.objects.filter(account=current_actor, request_id=key)
        previous = requests.select_for_update().first()
        if previous is not None:
            rule = InviteRewardRuleVersion.objects.select_related('request').filter(request=previous).first()
            if (previous.scope != SCOPE or previous.request_fingerprint != fingerprint
                    or rule is None or _published_cutoffs(rule) is None):
                raise InviteRewardConflict('操作编号已使用或原配置回执待核对')
            data = rule_data(rule)
            request._request._business_audit_recorded = True
            return Response({'code': 0, 'data': {**data, 'client_request_id': key, 'replayed': True}})

        current = _current_version()
        if requested.pop('expected_version') != (current.pk if current else 0):
            raise InviteRewardConflict('邀请奖励配置已变化，请查看当前版本')
        admission, _ = check_new_benefits()
        if admission == 'UNKNOWN':
            raise LicenseDecisionUnavailable()
        if admission != 'ALLOW':
            raise PermissionDenied('当前门店授权暂不支持发布邀请奖励规则')
        now = timezone.now()
        if current and now <= current.effective_at:
            raise InviteRewardConflict('门店配置生效时间待核对，请稍后按原号重试')
        if not claim_idempotency_key(account=current_actor, request_id=key, scope=SCOPE):
            raise InviteRewardConflict('操作编号已使用，请核对后重试')
        receipt = requests.get()
        rule = InviteRewardRuleVersion.objects.create(request=receipt, effective_at=now, **requested)
        data = rule_data(rule)
        # Both payment channels hold the operation-config lock through their original debit.
        cutoffs = {
            PAYMENT_CUTOFF: Transaction.objects.order_by('-pk').values_list('pk', flat=True).first() or 0,
            CARD_PAYMENT_CUTOFF: StoreCardOrderPayment.objects.order_by('-pk').values_list('pk', flat=True).first() or 0,
        }
        receipt.request_fingerprint = fingerprint
        receipt.response = {**data, **cutoffs}
        receipt.save(update_fields=['request_fingerprint', 'response'])
        AdminAuditLog.objects.create(
            operator=request.legacy_user, operator_account=current_actor,
            operator_name=(current_actor.nickname or current_actor.username)[:150],
            method='PUT', path=request.path, resource='invite-reward-rule', object_id=str(rule.pk), status_code=200,
            request_body={'client_request_id': key, 'before': rule_data(current), 'after': data, **cutoffs},
        )
        request._request._business_audit_recorded = True
        return Response({'code': 0, 'data': {**data, 'client_request_id': key, 'replayed': False}})
