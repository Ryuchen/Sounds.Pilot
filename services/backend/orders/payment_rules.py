"""Store-owned versions. Only the isolated writer consumes a newly published version."""
from dataclasses import asdict, replace
from uuid import UUID

from club_accounts.models import ClubAccount
from console.permissions import get_account_permissions, is_console_account
from django.db import IntegrityError
from rest_framework.exceptions import PermissionDenied
from stores.context import current_store
from stores.db import transaction

from .models import PaymentRuleVersion
from .payment_calculation import Fee, Policy, RECOVERY_ORDER, SOURCE_ORDER, Share, integer, seat_refunds
from .platform_service_fee import RATE_BPS

PERMISSION = 'order:payment_rules'
DEFAULT = Policy('default', (Fee('platform', 'PLATFORM', 'BEFORE', 1, RATE_BPS, 0, 0, None, 'EXACT', 'REPRICE'),),
                 0, 'FLOOR', RECOVERY_ORDER, SOURCE_ORDER)


def current():
    return PaymentRuleVersion.objects.order_by('-pk').first()


def public(row):
    policy = Policy.parse(row.policy) if row else DEFAULT
    return dict(revision=row.pk if row else 0, version=policy.version,
                refund_compensation_bps=policy.refund_compensation_bps, referral_bps=policy.referral_bps,
                referral_rounding=policy.referral_rounding, fee_phase=policy.fees[0].phase,
                platform_bps=RATE_BPS, updated_at=row.created_at if row else None)


def parse(data, version):
    if data['fee_phase'] not in ('BEFORE', 'AFTER'):
        raise ValueError('请选择服务费计提顺序')
    return replace(DEFAULT, version=version, fees=(replace(DEFAULT.fees[0], phase=data['fee_phase']),),
                   refund_compensation_bps=integer(data['refund_compensation_bps'], 10000),
                   referral_bps=integer(data['referral_bps'], 10000), referral_rounding=data['referral_rounding'])


class ConfigChanged(Exception):
    pass


@transaction.atomic
def publish(actor, data):
    from .payment_policy import sandbox_enabled
    if not sandbox_enabled():
        raise PermissionDenied('当前环境尚未开放资金规则发布')
    store = current_store()
    if not store or not store.is_active or store.database_alias != actor._state.db:
        raise PermissionDenied('经办人须属于本店')
    expected = integer(data['expected_revision'])
    request_id = UUID(str(data['request_id']))
    policy = asdict(parse(data, str(request_id)))
    previous = PaymentRuleVersion.objects.select_for_update().filter(request_id=request_id).first()
    latest = PaymentRuleVersion.objects.select_for_update().order_by('-pk').first()
    account = ClubAccount.objects.select_for_update().filter(
        pk=actor.pk, business_cycle=actor.business_cycle, license_membership_active=True).first()
    if not account or not is_console_account(account) or PERMISSION not in get_account_permissions(account):
        raise PermissionDenied('无权管理资金规则')
    if previous:
        if (previous.actor_id != actor.pk or previous.actor_cycle != actor.business_cycle or previous.previous != expected
                or Policy.parse(previous.policy) != Policy.parse(policy)):
            raise ConfigChanged
        return previous
    if (latest.pk if latest else 0) != expected:
        raise ConfigChanged
    try:
        with transaction.atomic():
            return PaymentRuleVersion.objects.create(previous=expected, policy=policy, actor_id=actor.pk,
                actor_cycle=actor.business_cycle, request_id=request_id)
    except IntegrityError as exc:
        raise ConfigChanged from exc


def preview(data):
    policy = parse(data, 'preview')
    seats = data['seats']
    if not isinstance(seats, list) or not 1 <= len(seats) <= 2:
        raise ValueError('请选择单陪或双陪')
    shares = []
    selected = []
    for i, seat in enumerate(seats, 1):
        share = Share(i, integer(seat['original'], 10**10), seat['kind'], integer(seat['cut'], 10**10))
        if share.kind == 'FIXED' and share.cut > share.original or type(seat['liable']) is not bool:
            raise ValueError('固定抽成或责任席位无效')
        share.income()
        shares.append(share)
        if seat['liable']:
            selected.append(i)
    paid = integer(data['paid'], sum(s.original for s in shares))
    refund = integer(data['refund'], paid)
    if not refund:
        raise ValueError('试退金额须大于零')
    rows, = seat_refunds(shares, paid, policy.refund_compensation_bps, [(refund, selected)])
    return dict(seats=rows, coin_units_per_coin=100)
