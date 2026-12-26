"""测试专用桥接：把历史 Django User 夹具映射为业务账户与真实角色权限。

仅由 `config.test_runner.StoreContextRunner` 在测试环境挂载到 DRF `check_permissions` 前，
生产代码与 `config.settings` 不引用本模块，也不保留任何测试专用权限开关。
"""
from club_accounts.services import get_or_create_account_for_legacy_user, link_legacy_relations
from club_accounts.models import ClubAccount, LegacyAccountMap


def _ensure_full_access_role(legacy_user, account):
    from console.models import AdminMembership, AdminRole
    from console.permissions import ALL_PERMISSIONS

    membership = AdminMembership.objects.filter(user=legacy_user).first() or AdminMembership.objects.filter(account=account).first()
    if membership is not None and membership.roles.exists():
        return
    if (account.account_type != ClubAccount.AccountType.STAFF or not account.is_active or not account.can_login):
        from django.utils import timezone
        ClubAccount.objects.filter(pk=account.pk).update(
            account_type=ClubAccount.AccountType.STAFF, is_active=True, can_login=True, updated_at=timezone.now())
        account.account_type = ClubAccount.AccountType.STAFF
        account.is_active = True
        account.can_login = True
    role, _ = AdminRole.objects.update_or_create(
        code='test-legacy-full-access',
        defaults={'name': '测试全权限角色', 'permissions': sorted(ALL_PERMISSIONS), 'is_active': True},
    )
    if membership is None:
        membership = AdminMembership.objects.create(user=legacy_user, account=account, is_active=True)
    elif not membership.is_active:
        membership.is_active = True
        membership.save(update_fields=['is_active', 'updated_at'])
    membership.roles.add(role)


def bridge_legacy_user(legacy_user):
    account = get_or_create_account_for_legacy_user(legacy_user)
    if account is None:
        return None
    link_legacy_relations(legacy_user, account)
    if getattr(legacy_user, 'is_superuser', False):
        _ensure_full_access_role(legacy_user, account)
    return account


def migrate_test_fixtures():
    from django.contrib.auth import get_user_model

    mapped_ids = LegacyAccountMap.objects.values_list('legacy_user_id', flat=True)
    for legacy_user in get_user_model().objects.exclude(id__in=mapped_ids):
        account = get_or_create_account_for_legacy_user(legacy_user)
        if account is not None:
            link_legacy_relations(legacy_user, account)
            if getattr(legacy_user, 'is_superuser', False):
                _ensure_full_access_role(legacy_user, account)


def bridge_request(request):
    from django.conf import settings

    if not getattr(settings, 'LEGACY_FORCE_AUTH_COMPAT', False):
        return
    raw = getattr(request, '_request', request)
    if getattr(raw, '_legacy_fixture_bridged', False):
        return
    raw._legacy_fixture_bridged = True
    user = getattr(request, 'user', None)
    if user is None or isinstance(user, ClubAccount) or not getattr(user, 'is_authenticated', False):
        return
    from django.contrib.auth import get_user_model
    if not isinstance(user, get_user_model()):
        return
    account = bridge_legacy_user(user)
    migrate_test_fixtures()
    if account is not None:
        request.account = account
        request.legacy_user = user
        raw.account = account
        raw.legacy_user = user


def install_api_view_bridge():
    from rest_framework.views import APIView

    if getattr(APIView.check_permissions, '_legacy_fixture_bridge', False):
        return
    original = APIView.check_permissions

    def check_permissions_with_legacy_bridge(self, request, *args, **kwargs):
        bridge_request(request)
        return original(self, request, *args, **kwargs)

    check_permissions_with_legacy_bridge._legacy_fixture_bridge = True
    APIView.check_permissions = check_permissions_with_legacy_bridge
