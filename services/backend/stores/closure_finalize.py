"""SA02 final settlement stop transaction and its platform endpoint."""
from __future__ import annotations

import hmac
from collections.abc import Mapping
from datetime import timedelta

from django.conf import settings
from django.db import DatabaseError, IntegrityError, InterfaceError
from django.db import transaction as control_transaction
from django.utils import timezone

from common.api_envelope import error_from, json_response
from common.canonical_json import digest
from .closure import ClosureError, _reason, _request_id, _sample_clock, read_platform_closure
from .context import store_context
from .db import transaction as store_transaction
from .models import (
    PlatformAuditEvent, Store, StoreClosureFinalization, StoreClosureNotice,
)
from .platform_closure import PlatformClosureBase
from .platform_closure_readiness import settlement_readiness
from .platform_permissions import platform_may

SELF_SERVICE_WINDOW_DAYS = 90
FINALIZE_VERSION = 'SA02_FINALIZE_V1'


def _fingerprint(store_id, actor_id, reason):
    return digest({
        'store_id': store_id,
        'actor_id': str(actor_id),
        'operation': 'CLOSURE_FINALIZED',
        'values': {'reason': reason},
    }, ascii_safe=False)


def self_service_expires_at(finalized_at):
    return finalized_at + timedelta(days=SELF_SERVICE_WINDOW_DAYS)


def finalization_summary(finalization, *, replayed):
    return {
        'id': str(finalization.pk),
        'status': 'FINALIZED',
        'store_status': Store.Status.DISABLED,
        'finalized_at': finalization.finalized_at.isoformat(),
        'self_service_expires_at': self_service_expires_at(finalization.finalized_at).isoformat(),
        'snapshot_sha256': finalization.snapshot_sha256,
        'notice_id': str(finalization.notice_id),
        'client_request_id': finalization.client_request_id,
        'reason': finalization.reason,
        'clock_source': finalization.clock_source,
        'clock_identity': finalization.clock_identity,
        'replayed': replayed,
    }


def _publish_disabled_route(store):
    if not (getattr(settings, 'ISOLATED_CONTROL_PLANE', False) and store.initialized_at):
        return
    from .models import StoreRoutingRevision
    from .routing_snapshot import capture, latest_revision, publish

    revision, _ = StoreRoutingRevision.objects.select_for_update().get_or_create(store=store)
    revision.version = max(revision.version, latest_revision(store)) + 1
    revision.save(update_fields=['version'])
    # The durable tombstone must be committed with the control-plane disable.
    publish(capture(store, revision.version), require_current=True)


def _locked_store(store_id):
    store = Store.objects.select_for_update().filter(pk=store_id).first()
    if store is None:
        raise ClosureError('门店不存在', 404, 'STORE_NOT_FOUND')
    return store


def _lock_store_writes():
    # Lock order: control Store row -> store wallet book gate -> order money
    # mutex -> wallet/account rows. Existing wallet writers acquire the shared
    # gate before the order mutex, so an exclusive gate here never reverses that
    # order and drains in-flight store money writes before finalization commits.
    if settings.WALLET_BOOK_WRITE_GATE_ENABLED:
        from wallet.book_write_gate import WalletBookGateUnavailable, lock_wallet_book_gate
        try:
            paused, _request_id_value = lock_wallet_book_gate(exclusive=True)
        except WalletBookGateUnavailable as exc:
            raise ClosureError(str(exc.detail), exc.status_code, exc.default_code) from exc
        except DatabaseError as exc:
            raise ClosureError('门店钱包写入状态暂不可核对', 503, 'WALLET_BOOK_GATE_UNAVAILABLE') from exc
        if paused:
            raise ClosureError('门店钱包正在切换记账单位，请稍后重试', 503, 'WALLET_BOOK_WRITE_PAUSED')
    from orders.financial_lock import lock_order_money
    lock_order_money()


def _create_finalization(actor, store, reason, request_id, fingerprint):
    state = read_platform_closure(store)
    if state['status'] != 'SETTLEMENT_PENDING':
        raise ClosureError('门店尚未进入待结清状态', 409, 'CLOSURE_NOT_SETTLEMENT_PENDING')
    readiness = settlement_readiness(store)
    reasons = list(readiness.get('blocking_reasons') or [])
    if not readiness.get('can_finalize') or reasons:
        raise ClosureError(
            '门店仍有未清事项或客观未知项，不能最终结清停用', 409, 'CLOSURE_NOT_READY',
            data={'blocking_reasons': reasons, 'status': readiness.get('status')},
        )
    notice = StoreClosureNotice.objects.filter(store=store).first()
    if notice is None:
        raise ClosureError('门店闭店公示记录缺失', 409, 'CLOSURE_NOT_STARTED')
    clock = _sample_clock()
    funds = readiness['funds']
    obligations = readiness['obligations']
    snapshot = {
        'version': FINALIZE_VERSION,
        'store': {'id': store.pk, 'slug': store.slug, 'status_before': store.status},
        'notice_id': str(notice.pk),
        'finalized_at': clock.instant.isoformat(),
        'policy': readiness['policy'],
        'funds': funds,
        'obligations': obligations,
        'readiness_snapshot_sha256': readiness['snapshot_sha256'],
    }
    snapshot_sha256 = digest({
        'domain': 'closure_finalization',
        'store_id': store.pk,
        'notice_id': str(notice.pk),
        'finalized_at': clock.instant.isoformat(),
        'funds_sha256': funds['facts_sha256'],
        'obligations_sha256': obligations['facts_sha256'],
        'policy': readiness['policy'],
        'readiness_sha256': readiness['snapshot_sha256'],
    }, ascii_safe=False)
    finalization = StoreClosureFinalization.objects.create(
        store=store, notice=notice, finalized_at=clock.instant,
        clock_source=clock.source, clock_identity=clock.identity,
        snapshot_sha256=snapshot_sha256, snapshot=snapshot,
        client_request_id=request_id, request_fingerprint=fingerprint,
        actor=actor, reason=reason,
    )
    stamp = timezone.now()
    updated = Store.objects.filter(pk=store.pk, status=store.status).update(
        status=Store.Status.DISABLED, updated_at=stamp,
    )
    if updated != 1:
        raise ClosureError('门店状态已变化，请重新核对', 409, 'STORE_STATE_CONFLICT')
    store.status = Store.Status.DISABLED
    store.updated_at = stamp
    try:
        _publish_disabled_route(store)
    except (DatabaseError, InterfaceError, ValueError) as exc:
        raise ClosureError('门店路由状态暂不可安全更新，请稍后重试', 503,
                           'STORE_ROUTE_UPDATE_UNAVAILABLE') from exc
    PlatformAuditEvent.objects.create(
        account=actor, action='closure.finalized', target_store_slug=store.slug,
        target_type='closure_finalization', target_id=str(finalization.pk),
        detail={
            'client_request_id': request_id, 'reason': reason,
            'notice_id': str(notice.pk), 'finalized_at': clock.instant.isoformat(),
            'snapshot_sha256': snapshot_sha256, 'clock_source': clock.source,
            'clock_identity': clock.identity, 'store_status': Store.Status.DISABLED,
            'self_service_expires_at': self_service_expires_at(clock.instant).isoformat(),
        },
    )
    return finalization


def finalize_closure(actor, *, store_id, reason, client_request_id):
    reason = _reason(reason)
    request_id = _request_id(client_request_id)
    fingerprint = _fingerprint(store_id, actor.pk, reason)
    try:
        with control_transaction.atomic(using='default'):
            store = _locked_store(store_id)
            if not platform_may(actor, 'closure:manage', store_slug=store.slug):
                raise ClosureError('缺少该门店的闭店平台权限', 403, 'PLATFORM_FORBIDDEN')
            existing = StoreClosureFinalization.objects.select_for_update().filter(store=store).first()
            if existing is not None:
                if existing.client_request_id == request_id:
                    if not hmac.compare_digest(existing.request_fingerprint, fingerprint):
                        raise ClosureError('请求编号已用于其他闭店最终结清内容', 409, 'REQUEST_ID_CONFLICT')
                    return existing, False
                raise ClosureError(
                    '门店已完成闭店最终停用，不能再次结清', 409, 'CLOSURE_ALREADY_FINALIZED',
                )
            with store_context(store):
                with store_transaction.atomic():
                    _lock_store_writes()
                    existing = StoreClosureFinalization.objects.select_for_update().filter(store=store).first()
                    if existing is not None:
                        if existing.client_request_id == request_id:
                            if not hmac.compare_digest(existing.request_fingerprint, fingerprint):
                                raise ClosureError('请求编号已用于其他闭店最终结清内容', 409,
                                                   'REQUEST_ID_CONFLICT')
                            return existing, False
                        raise ClosureError(
                            '门店已完成闭店最终停用，不能再次结清', 409, 'CLOSURE_ALREADY_FINALIZED',
                        )
                    finalization = _create_finalization(actor, store, reason, request_id, fingerprint)
                    return finalization, True
    except IntegrityError as exc:
        raise ClosureError('闭店最终结清发生并发冲突，请用原请求编号核对', 409,
                           'CLOSURE_FINALIZE_CONFLICT') from exc


class PlatformStoreClosureFinalizeView(PlatformClosureBase):
    def post(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:manage')
            if (not isinstance(request.data, Mapping)
                    or set(request.data) != {'reason', 'client_request_id'}):
                raise ClosureError('请填写最终结清原因和请求编号')
            finalization, created = finalize_closure(
                request.platform_account, store_id=store.pk,
                reason=request.data['reason'],
                client_request_id=request.data['client_request_id'],
            )
            return json_response({
                'code': 0,
                'msg': '门店已完成最终结清停用；常规业务入口已关闭，本人历史查询保留 90 天',
                'data': finalization_summary(finalization, replayed=not created),
            }, 201 if created else 200)
        except ClosureError as error:
            return error_from(error)
        except (DatabaseError, InterfaceError):
            return json_response({
                'code': 503, 'errorCode': 'CLOSURE_FINALIZE_UNAVAILABLE',
                'msg': '闭店最终结清服务暂不可用，请稍后重试',
            }, 503)
