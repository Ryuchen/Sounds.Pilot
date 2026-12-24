"""Recover messages from a specific committed after-sale closure event."""
import logging

from django.conf import settings

from common.canonical_json import digest

from .delivery import DeliveryDecision, account_matches_cycle, deliver_order_event, record_intent

log = logging.getLogger(__name__)


def enabled():
    return (getattr(settings, 'AFTERSALE_CLOSURE_NOTICE_RECOVERY_ENABLED', False)
            and getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False))


def _fingerprint(entry):
    return digest(entry)


def record(case, *, account_id, legacy_user_id, cycle, account_type, title, preview):
    from .models import AfterSaleClosureNotice
    history = case.history
    if (not isinstance(history, list) or not history or not isinstance(history[-1], dict)
            or history[-1].get('status') not in ('RESOLVED', 'REFUNDED', 'PARTIALLY_REFUNDED')
            or not case.resolved_at or history[-1].get('resolved_at') != case.resolved_at.isoformat()):
        raise ValueError('售后结案事件来源不可核验')
    record_intent(
        AfterSaleClosureNotice,
        lookup={'case': case, 'history_index': len(history) - 1, 'account_id': account_id},
        defaults={'history_fingerprint': _fingerprint(history[-1]), 'business_cycle': cycle,
                  'account_type': account_type, 'legacy_user_id': legacy_user_id,
                  'title': title[:100], 'preview': preview[:255]},
        mismatch_error='售后结案通知事实不一致',
        schedule=lambda pk: deliver(pk),
    )


def deliver(intent_id):
    from .models import AfterSaleClosureNotice
    from .order_cycle import recipient_cycle

    def evaluate(intent, ctx):
        account, order, case = ctx
        history = case.history if case else None
        source = (history[intent.history_index] if isinstance(history, list)
                  and intent.history_index < len(history) else None)
        cycle = intent.business_cycle
        correct_role = (order and ((intent.account_type == 'BOSS' and order.customer_account_id == intent.account_id)
                        or (intent.account_type == 'PROVIDER' and order.customer_account_id != intent.account_id)))
        valid = bool(
            case and order and isinstance(source, dict) and _fingerprint(source) == intent.history_fingerprint
            and intent.history_index == len(history) - 1 and case.status == source.get('status')
            and case.resolved_at and case.resolved_at.isoformat() == source.get('resolved_at')
            and source.get('status') in ('RESOLVED', 'REFUNDED', 'PARTIALLY_REFUNDED')
            and correct_role and recipient_cycle(order, intent.account_id) == cycle
            and account_matches_cycle(account, cycle, account_type=intent.account_type)
        )
        if not valid:
            return DeliveryDecision.skip('结案来源不可核验或收件账号周期已变化')
        return DeliveryDecision.order_notice(intent, account, order, recipient_id=intent.legacy_user_id)

    deliver_order_event(intent_id, AfterSaleClosureNotice, 'case', evaluate)
