"""Rebuild the original accrual from the payment and service settlement."""
from datetime import UTC
from uuid import UUID

from django.conf import settings
from django.core import signing
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from stores.context import current_store, default_store_slug
from wallet.models import Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from .models import PlatformServiceFeeAccrual
from .platform_service_fee import POLICY_VERSION, RATE_BPS, SUPPORTED_POLICY_VERSIONS, _original_order_basis, fee_hundredths
from .platform_service_fee_refunds import main_refund_credit_link, primary_cash_basis


LICENSE_TERMS_SALT = 'orders.platform-service-fee.license-terms.v2'


def _license_facts(store_slug, order_id, payment, settled_at, terms):
    identity = payment.pk if isinstance(payment, Transaction) else ['CARD_PRINCIPAL', payment.pk]
    return [store_slug, order_id, identity, payment.created_at.astimezone(UTC).isoformat(),
            settled_at.astimezone(UTC).isoformat(), terms]


def signed_license_terms(store_slug, order_id, payment, settled_at, terms):
    facts = _license_facts(store_slug, order_id, payment, settled_at, terms)
    return {**terms, 'signature': signing.Signer(salt=LICENSE_TERMS_SALT).sign_object(facts, compress=True)}


def _grant_interval(terms):
    starts_at, effective_at, ends_at = (parse_datetime(terms[field]) for field in ('starts_at', 'effective_at', 'ends_at'))
    if (not all(at is not None and timezone.is_aware(at) for at in (starts_at, effective_at, ends_at))
            or not starts_at <= effective_at < ends_at):
        raise ValueError('原授权时点待核对')
    return effective_at, ends_at


def accrued_license_matches(fee):
    if fee.status != PlatformServiceFeeAccrual.Status.ACCRUED:
        return True
    try:
        payment = fee.card_payment if fee.card_payment_id else fee.payment
        terms = fee.license_terms
        if fee.policy_version == POLICY_VERSION:
            unsigned = {key: value for key, value in terms.items() if key != 'signature'}
            store = current_store()
            slug = store.slug if store else default_store_slug()
            facts = _license_facts(slug, fee.order_id, payment, fee.settled_at, unsigned)
            if (terms.get('settlement_license', terms)['id'] != fee.settlement_license_reference
                    or signing.Signer(salt=LICENSE_TERMS_SALT).unsign_object(terms['signature']) != facts):
                return False
        elif fee.policy_version not in SUPPORTED_POLICY_VERSIONS or fee.settlement_license_reference or 'signature' in terms:
            return False
        if terms['id'] != fee.license_reference:
            return False
        effective, ends = _grant_interval(terms)
        if not effective <= payment.created_at < ends or payment.created_at > fee.settled_at:
            return False
        if 'settlement_license' not in terms:
            return 'intermediate_renewals' not in terms and fee.settled_at < ends
        intermediate = terms.get('intermediate_renewals', [])
        if not isinstance(intermediate, list):
            return False
        grants = {UUID(terms['id'])}
        for renewal in [*intermediate, terms['settlement_license']]:
            next_effective, next_end = _grant_interval(renewal)
            grant = UUID(renewal['id'])
            if (grant in grants or renewal['kind'] != 'RENEW' or renewal['tier'] != terms['tier']
                    or not max(effective, payment.created_at) < next_effective <= ends or next_end <= ends):
                return False
            grants.add(grant)
            effective, ends = next_effective, next_end
        return effective <= fee.settled_at < ends
    except (KeyError, TypeError, ValueError, AttributeError, signing.BadSignature):
        return False


def _legacy_credit_matches(fee, amount, *, kind, remark, user_id=None, account_id=None, allow_conversion=False):
    rows = list(fee.order.transactions.filter(tx_type=kind, remark=remark, status=Transaction.Status.SUCCESS,
                                              amount__gt=0, reversal_of__isnull=True)
                .select_related('wallet__user')[:2])
    if not amount:
        return not rows
    if len(rows) != 1:
        return False
    tx = rows[0]
    if (tx.reversals.filter(created_at__lte=fee.settled_at).exists()
            or tx.created_at < fee.payment.created_at or (fee.recorded_at and tx.created_at > fee.recorded_at)
            or (tx.coin_units_per_coin != LEGACY_COIN_UNITS and not allow_conversion)
            or tx.balance_before + tx.amount != tx.balance_after
            or convert_coin_units(tx.amount, tx.coin_units_per_coin, COIN_HUNDREDTHS)
               != convert_coin_units(amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)):
        return False
    if kind == Transaction.TxType.SHOP_INCOME:
        return (not tx.wallet.account_id and tx.wallet.user_id is not None
                and tx.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME)
    return (tx.wallet.user_id == user_id and (account_id is None or tx.wallet.account_id == account_id))


def _legacy_settlement_matches(fee):
    from .precise_settlement import legacy_wallet_conversion_supported

    order = fee.order
    assignments = list(order.providers.all()[:2])
    if assignments:
        if len(assignments) != 1:
            return False
        assignment = assignments[0]
        if (assignment.released_at or assignment.settled_at != fee.settled_at
                or assignment.settlement_base != order.amount or assignment.provider_income != order.provider_income
                or (assignment.provider_id, assignment.provider_account_id) != (order.provider_id, order.provider_account_id)):
            return False
    if (order.required_provider_count != 1 or not order.provider_id
            or order.provider_income + order.shop_income + order.inviter_commission != order.amount):
        return False
    number = order.order_no
    allow_conversion = legacy_wallet_conversion_supported(order, assignments)
    return (
        _legacy_credit_matches(fee, order.provider_income, kind=Transaction.TxType.INCOME, remark=f'订单收入：{number}',
                               user_id=order.provider_id, account_id=order.provider_account_id,
                               allow_conversion=allow_conversion)
        and _legacy_credit_matches(fee, order.shop_income, kind=Transaction.TxType.SHOP_INCOME,
                                   remark=f'平台收入：{number}', allow_conversion=allow_conversion)
        and _legacy_credit_matches(fee, order.inviter_commission, kind=Transaction.TxType.INCOME, remark=f'推荐分佣：{number}',
                                  user_id=order.inviter_id, account_id=order.inviter_account_id)
    )


def accrued_amount(fee, *, team_period_end=None):
    from .platform_service_fee_points import fee_for_settled_points

    if fee.card_payment_id:
        from .platform_service_fee_card import verified_amount
        return verified_amount(fee)
    order, payment = fee.order, fee.payment
    if fee.cancellation_refund_id:
        from .platform_service_fee_cancellation import accrued_cancellation_amount

        return (accrued_cancellation_amount(fee)
                if fee.policy_version in SUPPORTED_POLICY_VERSIONS and fee.rate_bps == RATE_BPS else None)
    settlement = fee.addon_settlement
    at = order.settled_at
    if settlement and settlement.precise_settlement_id:
        from .precise_addon import team_addons_supported

        if team_addons_supported(order, settlement.precise_settlement):
            at = settlement.settled_at
    if (fee.status == PlatformServiceFeeAccrual.Status.REVIEW or fee.fee_coin_hundredths is None
            or fee.settled_at != at or fee.policy_version not in SUPPORTED_POLICY_VERSIONS
            or fee.rate_bps != RATE_BPS
            or not accrued_license_matches(fee)):
        return None
    recorded = fee.net_original_coin_hundredths
    if recorded is None:
        recorded = fee.original_coin_hundredths
    if fee.addon_settlement_id or payment.order_id is None:
        # The enclosing order fold verifies individual add-on settlement groups.
        basis = recorded
    elif payment.order_id != order.pk:
        return None
    elif hasattr(order, 'points_redemption'):
        return fee_for_settled_points(fee)[0]
    else:
        charges = set(order.transactions.filter(tx_type=Transaction.TxType.PAY, status=Transaction.Status.SUCCESS,
            amount__lt=0, reversal_of__isnull=True).values_list('pk', flat=True))
        original = _original_order_basis(order)
        if charges != {payment.pk} or original is None or original != fee.original_coin_hundredths:
            return None
        before = list(order.refund_records.filter(
            Q(created_at__lte=fee.settled_at) | Q(customer_transaction__created_at__lte=fee.settled_at)))
        credits = set(order.transactions.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS,
            amount__gt=0, created_at__lte=fee.settled_at).values_list('pk', flat=True))
        links = [main_refund_credit_link(refund) for refund in before]
        if any(credit is None for credit in links) or credits != {credit.pk for credit in links}:
            return None
        basis = primary_cash_basis(payment, fee.settled_at, original, before, team_period_end=team_period_end,
                                   recorded_at=fee.recorded_at or fee.settled_at)
        if not before and not order.addon_intents.filter(payment__isnull=False).exists():
            if payment.coin_units_per_coin == COIN_HUNDREDTHS:
                from .precise_settlement import verify_plan

                plan = getattr(order, 'precise_settlement', None)
                if not plan or plan.finalized_at != fee.settled_at or plan.payment_id != payment.pk:
                    return None
                if order.required_provider_count != 2 and plan.vip_discount_terms is None and plan.discount_terms is None:
                    verify_plan(order, plan, list(order.providers.order_by('pk')))
            elif not _legacy_settlement_matches(fee):
                return None
    if basis is None or basis != recorded:
        return None
    return fee.fee_coin_hundredths if fee_hundredths(basis, fee.rate_bps) == fee.fee_coin_hundredths else None
