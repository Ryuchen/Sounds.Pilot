from rest_framework.permissions import BasePermission



def resolve_club_account(request):
    """Resolve an optional account without making a public read require login."""
    account = getattr(request, 'account', None)
    return account if account and account.is_active and account.can_login else None


class IsClubAccountAuthenticated(BasePermission):
    message = '请先登录俱乐部业务账户'

    def has_permission(self, request, view):
        return resolve_club_account(request) is not None
