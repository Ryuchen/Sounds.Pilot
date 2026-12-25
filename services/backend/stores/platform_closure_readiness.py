"""Store-scoped, read-only E3 settlement preflight; never a finalization grant."""
from __future__ import annotations

import re

from django.db import DatabaseError, InterfaceError
from django.utils import timezone
from django.utils.connection import ConnectionDoesNotExist

from wallet.closure_card_readiness import read_closure_store_card_facts
from wallet.closure_settlement_readiness import build_closure_funds_readiness
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS

from common.api_envelope import error_from, json_response
from common.canonical_json import digest
from .closure import ClosureError, read_platform_closure
from .context import store_context
from .models import StoreClosureFinalization
from .platform_closure import PlatformClosureBase


OBLIGATION_CODES = (
    'ORDERS', 'RESERVATIONS', 'AFTERSALES', 'REPORTS', 'INCOME_HOLDS', 'WITHDRAWALS',
    'DEPOSIT_DEFICITS', 'RECOVERY_PERMITS', 'GIFT_APPROVALS', 'REWARD_CLAIMS',
    'PAYROLL', 'OTHER_RIGHTS',
)
TOTAL_FIELDS = (
    'wallet_units', 'principal_units', 'gift_units', 'compensation_units',
    'points_hundredths', 'frozen_units', 'refund_fen', 'paid_fen',
)
_CODE = re.compile(r'[A-Z][A-Z0-9_]{0,79}')
_RESOURCE = re.compile(r'[a-z][a-z0-9_-]{0,63}')
_REFERENCE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
# PC04 card returns and the middleware/finalize shared write barrier are both
# implemented; policy holds no static blockers for an otherwise clear store.
POLICY_BLOCKERS = []
CLOSURE_POLICY = {
    'complete': True,
    'fee_rules': 'PC04_READY',
    'final_write_barrier': 'ENFORCED',
    'blockers': [],
}


def closure_obligation_readiness(store):
    """Late import keeps the API module independently testable during rollout."""
    from .closure_obligations import closure_obligation_readiness as scan
    return scan(store)


def _digest(value):
    return digest(value, ascii_safe=False)


def _read_blocker(store):
    return {'code': 'READ_INCOMPLETE', 'resource': 'store', 'reference': f'store:{store.pk}'}


def _public_blocker(row, store):
    if not isinstance(row, dict):
        return _read_blocker(store)
    code = row.get('code')
    resource = row.get('resource')
    reference = row.get('reference')
    if (isinstance(code, str) and _CODE.fullmatch(code)
            and isinstance(resource, str) and _RESOURCE.fullmatch(resource)
            and isinstance(reference, str) and _REFERENCE.fullmatch(reference)):
        return {'code': code, 'resource': resource, 'reference': reference}
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        return _read_blocker(store)
    object_type = row.get('object_type')
    object_id = row.get('object_id')
    if object_type == 'CLOSURE_RETURN_CASE' and object_id:
        return {'code': code, 'resource': 'closure_return_case', 'reference': f'case:{object_id}'}
    if object_type == 'BOSS_ACCOUNT' and row.get('account_id') is not None:
        return {'code': code, 'resource': 'boss_account',
                'reference': f"account:{row['account_id']}"}
    return {'code': code, 'resource': 'store', 'reference': f'store:{store.pk}'}


def _public_funds(raw, store):
    complete = raw.get('complete') is True
    counts = raw.get('counts') if isinstance(raw.get('counts'), dict) else {}
    count_values = [counts.get(key) for key in ('accounts', 'completed', 'zero_balance')]
    valid_counts = all(type(value) is int and value >= 0 for value in count_values)
    totals = raw.get('totals')
    units = raw.get('coin_units_per_coin', LEGACY_COIN_UNITS)
    blockers = [_public_blocker(row, store) for row in raw.get('blockers', [])]
    facts = raw.get('facts_sha256')
    valid_facts = isinstance(facts, str) and re.fullmatch(r'[0-9a-f]{64}', facts) is not None
    if not valid_counts or not valid_facts or type(units) is not int or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
        complete = False
        blockers.append(_read_blocker(store))
    if complete and (not isinstance(totals, dict) or set(totals) != set(TOTAL_FIELDS)
                     or any(type(totals.get(field)) is not int for field in TOTAL_FIELDS)):
        complete = False
        blockers.append(_read_blocker(store))
    if not complete:
        totals = None
    if not blockers and raw.get('status') != 'CLEAR':
        blockers.append({'code': 'FUNDS_REVIEW_REQUIRED', 'resource': 'store',
                         'reference': f'store:{store.pk}'})
    status = 'UNKNOWN' if not complete else 'BLOCKED' if blockers else 'CLEAR'
    public_counts = [value if type(value) is int and value >= 0 else 0 for value in count_values]
    public_totals = {field: totals[field] for field in TOTAL_FIELDS} if totals is not None else None
    if not valid_facts:
        facts = _digest({
            'domain': 'funds', 'store_id': store.pk, 'complete': complete,
            'counts': public_counts, 'totals': public_totals, 'blockers': blockers,
        })
    return {
        'complete': complete,
        'status': status,
        'account_count': public_counts[0],
        'completed_count': public_counts[1],
        'zero_balance_count': public_counts[2],
        'totals': public_totals,
        'blockers': blockers,
        'facts_sha256': facts,
        **({'coin_units_per_coin': units} if units == COIN_HUNDREDTHS else {}),
    }


def _public_obligations(raw, store):
    if isinstance(raw, dict) and isinstance(raw.get('obligations'), dict):
        raw = raw['obligations']
    if not isinstance(raw, dict):
        raw = {}
    complete = raw.get('complete') is True
    metrics = raw.get('metrics')
    valid_metrics = isinstance(metrics, list) and len(metrics) == len(OBLIGATION_CODES)
    if valid_metrics:
        rows_by_code = {row.get('code'): row for row in metrics if isinstance(row, dict)}
        valid_metrics = set(rows_by_code) == set(OBLIGATION_CODES) and all(
            set(row) == {'code', 'count'}
            and (row.get('count') is None or type(row.get('count')) is int and row['count'] >= 0)
            for row in rows_by_code.values()
        )
    if valid_metrics:
        metrics = [
            {'code': code, 'count': rows_by_code[code]['count']}
            for code in OBLIGATION_CODES
        ]
    blockers = [_public_blocker(row, store) for row in raw.get('blockers', [])]
    facts = raw.get('facts_sha256')
    valid_facts = isinstance(facts, str) and re.fullmatch(r'[0-9a-f]{64}', facts) is not None
    has_unknown_counts = valid_metrics and any(row['count'] is None for row in metrics)
    if not valid_metrics or not valid_facts or has_unknown_counts:
        complete = False
        blockers.append(_read_blocker(store))
    if not valid_metrics:
        metrics = [{'code': code, 'count': None} for code in OBLIGATION_CODES]
    if not blockers and raw.get('status') != 'CLEAR':
        blockers.append({'code': 'BUSINESS_OBLIGATIONS', 'resource': 'store',
                         'reference': f'store:{store.pk}'})
    status = 'UNKNOWN' if not complete else 'BLOCKED' if blockers else 'CLEAR'
    if not valid_facts:
        facts = _digest({
            'domain': 'obligations', 'store_id': store.pk, 'complete': complete,
            'metrics': metrics, 'blockers': blockers,
        })
    return {
        'complete': complete,
        'status': status,
        'metrics': metrics,
        'blockers': blockers,
        'facts_sha256': facts,
    }


def _closure_facts(state, store):
    notice = state.get('notice') or {}
    event = state.get('expiry_event') or {}
    return {
        'store': {'id': store.pk, 'slug': store.slug, 'status': store.status},
        'notice': {
            'id': notice.get('id'), 'status': state.get('status'),
            'notice_policy_version': notice.get('notice_policy_version'),
            'notice_days': notice.get('notice_days'),
            'started_at': notice.get('started_at'),
            'earliest_settlement_at': notice.get('earliest_settlement_at'),
        },
        'expiry_event': {
            'id': event.get('id'), 'kind': event.get('kind'), 'occurred_at': event.get('occurred_at'),
        },
    }


def _finalized_readiness(store, finalization):
    snapshot = finalization.snapshot if isinstance(finalization.snapshot, dict) else {}
    funds = snapshot.get('funds')
    obligations = snapshot.get('obligations')
    if not isinstance(funds, dict):
        funds = _public_funds({
            'complete': False,
            'counts': {'accounts': 0, 'completed': 0, 'zero_balance': 0},
            'totals': None, 'blockers': [], 'facts_sha256': None,
        }, store)
    if not isinstance(obligations, dict):
        obligations = _public_obligations({
            'complete': False, 'metrics': [], 'blockers': [], 'facts_sha256': None,
        }, store)
    return {
        'status': 'FINALIZED',
        'complete': funds.get('complete') is True and obligations.get('complete') is True,
        'can_finalize': False,
        'observed_at': finalization.finalized_at.isoformat(),
        'snapshot_sha256': finalization.snapshot_sha256,
        'funds': funds,
        'obligations': obligations,
        'policy': dict(CLOSURE_POLICY, blockers=list(POLICY_BLOCKERS)),
        'blocking_reasons': ['CLOSURE_FINALIZED'],
    }


def settlement_readiness(store):
    finalization = StoreClosureFinalization.objects.filter(store=store).first()
    if finalization is not None:
        return _finalized_readiness(store, finalization)
    state = read_platform_closure(store)
    if state['status'] != 'SETTLEMENT_PENDING':
        raise ClosureError('门店尚未进入待结清状态', 409, 'CLOSURE_NOT_SETTLEMENT_PENDING')
    funds_raw = build_closure_funds_readiness(store)
    funds = _public_funds(funds_raw.get('funds', funds_raw), store)
    with store_context(store):
        obligations = _public_obligations(closure_obligation_readiness(store), store)
    complete = funds['complete'] and obligations['complete']
    reasons = []
    if funds['blockers']:
        reasons.append('FUNDS_REVIEW_REQUIRED')
    if obligations['blockers']:
        reasons.append('BUSINESS_OBLIGATIONS')
    if not complete:
        reasons.append('READ_INCOMPLETE')
    can_finalize = bool(
        complete and not reasons and funds['status'] == 'CLEAR' and obligations['status'] == 'CLEAR'
    )
    snapshot = _digest({
        'version': 'E3_READINESS_V2', 'closure': _closure_facts(state, store),
        'funds_sha256': funds['facts_sha256'], 'obligations_sha256': obligations['facts_sha256'],
        'policy': CLOSURE_POLICY,
    })
    return {
        'status': 'CLEAR' if can_finalize else ('BLOCKED' if complete else 'UNKNOWN'),
        'complete': complete,
        'can_finalize': can_finalize,
        'observed_at': timezone.now().isoformat(),
        'snapshot_sha256': snapshot,
        'funds': funds,
        'obligations': obligations,
        'policy': dict(CLOSURE_POLICY, blockers=list(POLICY_BLOCKERS)),
        'blocking_reasons': reasons,
    }


class PlatformStoreClosureReadinessView(PlatformClosureBase):
    def get(self, request, pk):
        try:
            store = self.authorized_store(request, pk, 'closure:view')
            data = settlement_readiness(store)
            # Existing callers validate the exact unexpanded response keys.
            if request.query_params.getlist('include') == ['store_cards']:
                with store_context(store):
                    card_facts = read_closure_store_card_facts()
                data['store_cards'] = {**card_facts, 'facts_sha256': _digest(card_facts)}
            return json_response({'code': 0, 'data': data})
        except ClosureError as error:
            return error_from(error)
        except (ConnectionDoesNotExist, DatabaseError, InterfaceError):
            return json_response({
                'code': 503, 'errorCode': 'CLOSURE_READINESS_UNAVAILABLE',
                'msg': '结清预检暂时无法读取，请稍后重试；当前状态未确认',
            }, 503)
