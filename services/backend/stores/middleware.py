import json

from django.core import signing
from django.db import DatabaseError, InterfaceError

from common.api_envelope import django_error_response
from .context import StoreNotFound, StoreUnavailable, resolve_store, store_context
from .hosts import CONTROL_DB_READ_ONLY_PATHS, host_store_slug, is_admin_host, request_store_slug


class StoreMiddleware:
    """Select a known store before sessions, auth and business database access."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if is_admin_host(request.get_host()):
            from .admin_entry import neutral_admin_request
            return neutral_admin_request(request, self.get_response)
        # Readiness and static files need Host validation, but no tenant route.
        if request.path.startswith('/static/') or request.path == '/api/health/':
            request.get_host()
            return self.get_response(request)
        try:
            slug = request_store_slug(request.get_host(), request.headers.get('X-Store-Slug'), request.GET.getlist('store'))
        except StoreNotFound as exc:
            from .media import legacy_public_media_redirect
            response = legacy_public_media_redirect(request)
            if response is not None:
                return response
            return django_error_response(404, 'STORE_NOT_FOUND', str(exc))
        except (DatabaseError, InterfaceError):
            return django_error_response(503, 'STORE_DIRECTORY_UNAVAILABLE', '门店域名服务暂不可用，请稍后重试')
        except ValueError as exc:
            return django_error_response(400, 'STORE_ROUTE_INVALID', str(exc))
        try:
            # Only QR login scenes carry a ticket-based routing hint. The H5
            # UUID is looked up with its polling secret in the host store.
            web_login = '/web-login/' in request.path
            h5_state = request.GET.get('state') if request.path.endswith('/h5-login/callback/') else None
            if web_login or h5_state:
                ticket = request.GET.get('ticket') if web_login else None
                if web_login and request.method == 'POST' and request.content_type == 'application/json':
                    try:
                        data = json.loads(request.body or b'{}')
                        if isinstance(data, dict):
                            ticket = data.get('ticket', ticket)
                    except (ValueError, UnicodeDecodeError):
                        pass  # DRF will return the ordinary malformed-body error.
                if h5_state:
                    claim = signing.loads(h5_state, salt='pilot.wechat-h5.login.v1', max_age=600)
                    selected_slug = claim.get('store_slug')
                    if selected_slug:
                        if slug is not None and slug != selected_slug:
                            return django_error_response(400, 'WECHAT_AUTH_STORE_MISMATCH', '授权请求与当前门店不一致，请重新发起')
                        slug = selected_slug
                elif ticket:
                    from .media import decode_login_scene
                    from .models import Store
                    store_id, _ = decode_login_scene(ticket)
                    if store_id is not None:
                        if slug is not None and host_store_slug(request.get_host()) == slug:
                            selected = resolve_store(slug, allow_cached=True)
                            if selected.pk != store_id:
                                return django_error_response(400, 'LOGIN_TICKET_STORE_MISMATCH', '登录票据与当前门店不一致，请重新扫码')
                        else:
                            selected = Store.objects.filter(pk=store_id).first()
                        if selected is None:
                            raise StoreNotFound('门店不存在，请重新扫码')
                        if slug is not None and slug != selected.slug:
                            return django_error_response(400, 'LOGIN_TICKET_STORE_MISMATCH', '登录票据与当前门店不一致，请重新扫码')
                        slug = selected.slug
            # Offline routing is allowed only for the server-bound store host,
            # never merely because a query parameter/header named a store.
            if slug is None:
                raise StoreNotFound('缺少所属门店，请使用门店入口')
            control_only = request.path.rstrip('/') in CONTROL_DB_READ_ONLY_PATHS
            allow_cached = not control_only and bool(host_store_slug(request.get_host()))
            try:
                store = resolve_store(slug, allow_cached=allow_cached, publish_snapshot=not control_only)
            except StoreUnavailable:
                public_disabled_read = (
                    request.method in ('GET', 'HEAD')
                    and request.path in ('/api/stores/current/', '/api/stores/closure/')
                )
                if public_disabled_read:
                    store = resolve_store(slug, require_active=False, allow_cached=allow_cached)
                    if store.status != 'DISABLED':
                        raise
                else:
                    store = resolve_store(slug, require_active=False, allow_cached=allow_cached)
                    if store.status != 'DISABLED':
                        raise
                    from .models import StoreClosureFinalization
                    if not StoreClosureFinalization.objects.filter(store_id=store.pk).exists():
                        # Ordinary disabled stores keep their exact legacy refusal.
                        raise
                    closed_login_paths = {
                        '/api/users/password-login', '/api/users/account-login',
                        '/api/users/refresh',
                    }
                    read_or_login = request.method in ('GET', 'HEAD', 'OPTIONS') or (
                        request.method == 'POST' and request.path.rstrip('/') in closed_login_paths
                    )
                    if not read_or_login:
                        response = django_error_response(
                            410, 'STORE_FINALIZED', '本店已完成停业结清，仅可查看历史记录',
                        )
                        response['X-Store-Slug'] = store.slug
                        return response
        except StoreNotFound as exc:
            return django_error_response(404, 'STORE_NOT_FOUND', str(exc))
        except StoreUnavailable as exc:
            return django_error_response(403, 'STORE_UNAVAILABLE', str(exc))
        except (DatabaseError, InterfaceError):
            return django_error_response(503, 'STORE_DIRECTORY_UNAVAILABLE', '门店服务暂不可用，请稍后重试')
        except signing.BadSignature:
            return django_error_response(400, 'WECHAT_AUTH_REQUEST_INVALID', '微信授权请求已失效，请重新发起')
        except (ValueError, TypeError):
            return django_error_response(400, 'LOGIN_TICKET_INVALID', '登录票据格式不正确，请重新扫码')
        request.store = store
        with store_context(store):
            response = self.get_response(request)
            response['X-Store-Slug'] = store.slug
            return response
