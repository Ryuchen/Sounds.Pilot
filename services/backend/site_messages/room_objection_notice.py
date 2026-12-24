"""Project store-scoped notices from actual room objection events."""
from django.conf import settings

from .delivery import DeliveryDecision, account_matches_cycle, deliver_order_event, record_intent


def enabled():
    return (getattr(settings, 'ROOM_OBJECTION_NOTICE_RECOVERY_ENABLED', False)
            and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False))


def record(objection, *, account_id, kind, cycle, title, preview):
    from .models import RoomObjectionNotice
    if not account_id:
        return
    record_intent(
        RoomObjectionNotice,
        lookup={'objection': objection, 'account_id': account_id, 'kind': kind},
        defaults={'business_cycle': cycle, 'title': title[:100], 'preview': preview[:255]},
        mismatch_error='房间异议通知来源不一致',
        schedule=lambda pk: deliver(pk),
    )


def record_open(objection):
    from club_accounts.models import ClubAccount
    from console.models import AdminMembership
    from orders.reservation_permissions import staff_can
    memberships = AdminMembership.objects.filter(is_active=True, account__is_active=True,
        account__can_login=True, account__account_type=ClubAccount.AccountType.STAFF).select_related('account')
    for membership in memberships:
        account = membership.account
        if staff_can(account, 'order:view') and staff_can(account, 'support:edit'):
            record(objection, account_id=account.pk, kind='OPEN', cycle=account.business_cycle,
                title='房间异议待处理', preview='本店有订单房间异议，请在后台查看处理。')


def deliver(intent_id):
    from console.models import AdminMembership
    from orders.reservation_permissions import staff_can
    from .models import RoomObjectionNotice

    def evaluate(intent, ctx):
        account, order, objection = ctx
        cycle = intent.business_cycle
        valid = bool(
            account_matches_cycle(account, cycle) and order and objection
            and objection.customer_id == order.customer_account_id
        )
        if valid and intent.kind == 'OPEN':
            valid = bool(
                objection.status == 'OPEN' and account.account_type == 'STAFF'
                and account.is_active and account.can_login
                and AdminMembership.objects.filter(account=account, is_active=True).exists()
                and staff_can(account, 'order:view') and staff_can(account, 'support:edit')
            )
        elif valid and intent.kind == 'RESOLVED':
            valid = bool(
                objection.status == 'RESOLVED' and objection.resolved_at and objection.resolved_by_id
                and objection.resolution and objection.resolution_request_id and account.account_type == 'BOSS'
                and account.pk == objection.customer_id and order.business_cycle == cycle
            )
        else:
            valid = False
        if not valid:
            return DeliveryDecision.skip('异议来源、处理权限或收件账号周期已变化')
        return DeliveryDecision.send(
            account=account,
            business_cycle=cycle,
            msg_type='SUPPORT' if intent.kind == 'OPEN' else 'ORDER',
            title=intent.title,
            preview=intent.preview,
            related_order_id=order.pk if intent.kind == 'RESOLVED' else None,
        )

    deliver_order_event(intent_id, RoomObjectionNotice, 'objection', evaluate, order_path='room__order')
