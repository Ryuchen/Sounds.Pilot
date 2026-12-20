"""Bind an exact in-store wallet quote to the boss's own authorization."""
import json
from dataclasses import asdict
from hashlib import sha256
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from rest_framework.exceptions import PermissionDenied, ValidationError

from club_accounts.models import ClubAccount, LegacyAccountMap
from engagement.funding_wallet import funding_quote, parse_funding_selection
from wallet.models import IdempotencyKey, Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units

from .models import StaffAuditionCandidate
from .purchase_benefits import is_experience, prepare_purchase
from .staff_auditions import AuditionConflict, check_staff, recording_is_current, store_now, verify_candidate


QUOTE_SALT = 'pilot.staff-audition.wallet-quote.v1'
EXECUTION_SCOPE = 'staff_audition.execute'


class AuditionWalletUnitChanged(AuditionConflict):
    default_code = 'WALLET_UNIT_CHANGED'
    default_detail = '钱包记账单位已变化，请由老板重新获取并确认试音报价'


def terms(service):
    return {
        'name': service.name, 'price': service.price, 'price_unit': service.price_unit,
        'service_type': service.service_type, 'purchase_mode': service.purchase_mode,
        'billing_provider_count': service.billing_provider_count,
        'fulfillment_provider_count': service.fulfillment_provider_count,
        'game_category': service.game_category_id, 'gameplay': service.gameplay_id,
        'platform': service.platform, 'security_level': service.security_level,
        'provider_kind': service.provider_kind, 'provider_grade': service.provider_grade,
        'required_level': service.required_level_id, 'service_category': service.service_category_id,
        'allows_discount_coupons': service.allows_discount_coupons, 'room_enabled': service.room_enabled,
    }


def verify_service(audition, service):
    if not service.is_active or terms(service) != audition.terms:
        raise AuditionConflict('服务条款已变化，请重新发起委托')


def quote_units(quote):
    units = quote.get('coin_units_per_coin', LEGACY_COIN_UNITS) if isinstance(quote, dict) else None
    if type(units) is not int or units not in (LEGACY_COIN_UNITS, COIN_HUNDREDTHS):
        raise AuditionConflict('原试音报价单位待核对')
    return units


def quote_values(pricing, promotion, coupon, gift, compensation, *, units):
    amounts = {**asdict(pricing), 'gift_balance_amount': gift, 'compensation_balance_amount': compensation}
    if units == COIN_HUNDREDTHS:
        amounts = {key: convert_coin_units(value, LEGACY_COIN_UNITS, units) for key, value in amounts.items()}
        amounts['coin_units_per_coin'] = units
    return {**amounts, 'promotion_id': getattr(promotion, 'pk', None),
            'coupon_id': getattr(coupon, 'pk', None), 'payment_method': 'WALLET'}


def make_quote(audition, candidate, options, *, expected_units=None):
    from .discount_selection import preview_selected_discount
    from .pricing import DiscountResult

    verify_service(audition, audition.service)
    verify_candidate(audition, candidate)
    service, boss = audition.service, audition.boss
    count = audition.details['game_rounds']
    token = options.get('discount_selection_token')
    coupon_id = options.get('user_coupon_id')
    if getattr(settings, 'DISCOUNT_COMBINATIONS_PAYMENT_ENABLED', False) and not is_experience(service):
        if not token or coupon_id:
            raise ValidationError('请先读取并确认有效的优惠组合')
        selected, promotion, coupon = preview_selected_discount(boss, service, count, token)
        pricing = DiscountResult(selected.original_amount, selected.boss_discount, selected.promo_discount,
                                 selected.coupon_discount, selected.amount)
    else:
        if token:
            raise ValidationError('优惠组合付款暂未开放')
        pricing, promotion, coupon = prepare_purchase(boss, service, count, coupon_id)
    gift, compensation = parse_funding_selection(options)
    wallet = Wallet.objects.select_for_update().filter(account=boss).first()
    if wallet is None or not wallet.is_active:
        raise AuditionConflict('所选钱包资金余额不足，请重新核对')
    units = wallet.coin_units_per_coin
    if expected_units is not None and expected_units != units:
        raise AuditionWalletUnitChanged()
    if units == COIN_HUNDREDTHS:
        from .paid_service_scope import capture as capture_paid_scope

        if (not settings.WALLET_HUNDREDTHS_API_ENABLED or not capture_paid_scope(service)
                or getattr(settings, 'BOSS_FUNDING_SELECTION_ENABLED', False)
                or token or pricing.amount <= 0 or pricing.amount != pricing.original_amount
                or promotion or coupon or gift or compensation):
            raise AuditionConflict('该试音的百分位付款条件待核对')
    if not funding_quote(wallet, pricing.amount, gift, compensation,
                         default_wallet_units=units == COIN_HUNDREDTHS)['balance_sufficient']:
        raise AuditionConflict('所选钱包资金余额不足，请重新核对')
    return quote_values(pricing, promotion, coupon, gift, compensation, units=units)


def signed_quote(audition, candidate, options):
    from stores.context import current_store

    quote = make_quote(audition, candidate, options)
    payload = {'store': current_store().slug, 'audition_id': audition.pk, 'candidate_id': candidate.pk,
               'boss_id': audition.boss_id, 'boss_cycle': audition.boss_cycle, 'options': options, 'quote': quote}
    return quote, signing.dumps(payload, salt=QUOTE_SALT, compress=True)


def signed_quote_payload(audition, token):
    from stores.context import current_store

    try:
        payload = signing.loads(token, salt=QUOTE_SALT)
    except signing.BadSignature as exc:
        raise AuditionConflict('试音报价无效，请重新获取') from exc
    if (payload['store'], payload['audition_id'], payload['boss_id'], payload['boss_cycle']) != (
            current_store().slug, audition.pk, audition.boss_id, audition.boss_cycle):
        raise AuditionConflict('试音报价与本次委托不匹配')
    return payload


def read_quote(audition, token):
    payload = signed_quote_payload(audition, token)
    candidate = StaffAuditionCandidate.objects.filter(audition=audition, pk=payload['candidate_id']).first()
    units = quote_units(payload['quote'])
    if candidate is None or make_quote(audition, candidate, payload['options'], expected_units=units) != payload['quote']:
        raise AuditionConflict('人选、价格或优惠已变化，请重新获取并确认报价')
    return candidate, confirmation_terms(payload, token)


def confirmation_terms(payload, token):
    terms = {'options': payload['options'], 'quote': payload['quote']}
    if quote_units(payload['quote']) == COIN_HUNDREDTHS:
        terms['signed_quote'] = token
    return terms


def verify_original_confirmation(confirmation, token):
    payload = signed_quote_payload(confirmation.audition, token)
    signed = confirmation_terms(payload, token)
    if (confirmation.token_digest != sha256(token.encode()).hexdigest()
            or confirmation.candidate_id != payload['candidate_id']
            or confirmation.quote_coin_units_per_coin != quote_units(payload['quote'])
            or json.dumps(confirmation.quote, sort_keys=True) != json.dumps(signed, sort_keys=True)):
        raise AuditionConflict('原试音确认与签名报价不一致，请先核对')


def _execution_receipt(audition):
    return IdempotencyKey.objects.filter(account_id=audition.executed_by_id,
        request_id=audition.execution_request_id, scope=EXECUTION_SCOPE).first()


def _verify_legacy_posting(audition, quote):
    from .precise_settlement_models import OrderPreciseSettlement

    order = audition.order
    if order is None:
        raise AuditionConflict('原试音订单待核对')
    audit, snapshot = order.funding_confirmation, getattr(order, 'default_points_snapshot', None)
    receipt = _execution_receipt(audition)
    response = receipt.response if receipt else None
    posted = response.get('data') if isinstance(response, dict) else None
    if ((isinstance(audit, dict) and 'audition_quote_coin_units_per_coin' in audit)
            or (snapshot and snapshot.coin_units_per_coin == COIN_HUNDREDTHS)
            or (isinstance(posted, dict) and 'payment' in posted)
            or OrderPreciseSettlement.objects.filter(order=order).exists()
            or order.transactions.filter(tx_type=Transaction.TxType.PAY, coin_units_per_coin=COIN_HUNDREDTHS).exists()):
        raise AuditionConflict('原试音付款单位待核对')
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY).select_related('wallet')[:2])
    if (len(payments) != 1 or not isinstance(response, dict) or response.get('code') != 0
            or posted != {'id': order.pk, 'order_no': order.order_no}):
        raise AuditionConflict('原试音付款凭证待核对')
    payment = payments[0]
    if (type(quote.get('amount')) is not int or quote['amount'] != order.amount
            or order.customer_account_id != audition.boss_id or order.business_cycle != audition.boss_cycle
            or payment.coin_units_per_coin != LEGACY_COIN_UNITS or payment.amount != -order.amount
            or payment.status != Transaction.Status.SUCCESS or payment.reversal_of_id or payment.reversals.exists()
            or payment.wallet.account_id != audition.boss_id or payment.wallet.user_id != order.customer_id
            or payment.operator_account_id != audition.executed_by_id
            or payment.balance_before + payment.amount != payment.balance_after):
        raise AuditionConflict('原试音付款凭证待核对')


def confirmed_quote(confirmation, *, check_posting=False):
    saved = confirmation.quote
    if not isinstance(saved, dict) or not isinstance(saved.get('options'), dict):
        raise AuditionConflict('原试音确认内容待核对')
    quote = saved.get('quote')
    units = quote_units(quote)
    if units != confirmation.quote_coin_units_per_coin:
        raise AuditionConflict('原试音确认单位待核对')
    if units == COIN_HUNDREDTHS or 'signed_quote' in saved:
        token = saved.get('signed_quote')
        if not isinstance(token, str) or not token:
            raise AuditionConflict('原试音确认签名待核对')
        verify_original_confirmation(confirmation, token)
    elif check_posting:
        _verify_legacy_posting(confirmation.audition, quote)
    return quote


class ConfirmedAuditionPayment:
    """Internal authority built from the locked audition and its current confirmation."""

    def __init__(self, audition, confirmation):
        self.audition = audition
        self.confirmation = confirmation

    def request(self, staff_request, execution_id):
        audition = self.audition
        confirmation = self.confirmation
        confirmed_quote(confirmation)
        options = confirmation.quote['options']
        payload = {**audition.details, **{key: value for key, value in options.items() if key != 'payment_method'},
                   'customer_id': audition.boss_id, 'service_id': audition.service_id,
                   'escort_mode': 'DOUBLE' if confirmation.candidate.partner_id else 'SINGLE',
                   'providers': [{'provider_id': pk} for pk in confirmation.candidate.provider_ids],
                   'boss_confirmation_method': 'WALLET', 'boss_confirmation': '老板本人站内试音确认',
                   'client_request_id': execution_id}
        return SimpleNamespace(account=staff_request.account, legacy_user=staff_request.legacy_user,
                               path=staff_request.path, data=payload)

    def verify_wallet_unit(self, units):
        if quote_units(confirmed_quote(self.confirmation)) != units:
            raise AuditionWalletUnitChanged()

    def verify_locked(self, service, profiles, pricing, promotion, coupon, gift, compensation, *, units, staff):
        audition = self.audition
        candidate = self.confirmation.candidate
        verify_service(audition, service)
        boss = ClubAccount.objects.filter(pk=audition.boss_id).first()
        if (boss is None or not boss.is_active or not boss.can_login or not boss.license_membership_active
                or boss.business_cycle != audition.boss_cycle):
            raise AuditionConflict('老板的门店身份已变化，付款未执行')
        seats = [(candidate.lead_id, candidate.lead_cycle, candidate.lead_recording)]
        if candidate.partner_id:
            seats.append((candidate.partner_id, candidate.partner_cycle, candidate.partner_recording))
        if len(profiles) != len(seats) or any(profile.account_id != owner_id
                or not recording_is_current(profile.account, cycle, recording, verify_content=True)
                for profile, (owner_id, cycle, recording) in zip(profiles, seats)):
            raise AuditionConflict('报名人选或录音已变化，付款未执行')
        if quote_values(pricing, promotion, coupon, gift, compensation, units=units) != self.confirmation.quote['quote']:
            raise AuditionConflict('价格或付款来源已变化，请由老板重新确认')
        current_staff = ClubAccount.objects.filter(pk=staff.pk, account_type=ClubAccount.AccountType.STAFF,
            business_cycle=staff.business_cycle, is_active=True, can_login=True, license_membership_active=True).first()
        if not current_staff:
            raise PermissionDenied('客服派单身份已变化，请重新登录核对')
        check_staff(current_staff, audition.session, audition.group, for_write=True)
        now = store_now(audition)
        if now >= audition.expires_at:
            raise AuditionConflict('委托已超时，付款未执行')
        return now

    def original_posting(self, staff_request):
        from engagement.default_funding_refunds import verify_default_principal_posting, verified_sources
        from wallet.receipts import fingerprint_for
        from .precise_settlement_models import OrderPreciseSettlement

        quote = confirmed_quote(self.confirmation, check_posting=True)
        units = quote_units(quote)
        audition = self.audition
        original = self.request(staff_request, audition.execution_request_id)
        receipt = _execution_receipt(audition)
        if not receipt or receipt.request_fingerprint != fingerprint_for(original.path, original.data):
            raise AuditionConflict('原试音付款凭证待核对')
        if units == LEGACY_COIN_UNITS:
            return None
        order = audition.order
        if order is None:
            raise AuditionConflict('原试音订单待核对')
        response = receipt.response
        posted = response.get('data') if isinstance(response, dict) else None
        audit = order.funding_confirmation
        plan = OrderPreciseSettlement.objects.filter(order=order).select_related('payment__wallet').first()
        payment = plan.payment if plan else None
        amount = convert_coin_units(order.amount, LEGACY_COIN_UNITS, units)
        expected = {'amount': amount, 'coin_units_per_coin': units,
                    'transaction_id': payment.pk if payment else None}
        if (not isinstance(response, dict) or response.get('code') != 0
                or posted != {'id': order.pk, 'order_no': order.order_no, 'payment': expected}
                or order.customer_account_id != audition.boss_id or order.business_cycle != audition.boss_cycle
                or order.responsible_staff_id != audition.executed_by_id or not isinstance(audit, dict)
                or any(audit.get(key) != value for key, value in self.audit().items())
                or not payment or (plan.paid_amount, plan.coin_units_per_coin) != (amount, units)
                or type(quote.get('amount')) is not int or quote['amount'] != amount
                or payment.coin_units_per_coin != units or payment.wallet.user_id != order.customer_id
                or payment.operator_account_id != audition.executed_by_id
                or list(order.transactions.filter(tx_type=Transaction.TxType.PAY).values_list('pk', flat=True)[:2]) != [payment.pk]):
            raise AuditionConflict('原试音付款凭证待核对')
        try:
            snapshot = verify_default_principal_posting(order, payment.wallet)
            if (snapshot.coin_units_per_coin != units
                    or any(row.kind != 'PREPAID' for row in verified_sources(order, snapshot, lock=False))):
                raise ValidationError('原试音付款来源待核对')
        except (ValidationError, ValueError) as exc:
            raise AuditionConflict('原试音付款凭证待核对') from exc
        return expected

    def audit(self):
        quote = self.confirmation.quote['quote']
        terms = ({'audition_quote_amount': quote['amount'], 'audition_quote_coin_units_per_coin': COIN_HUNDREDTHS}
                 if quote_units(quote) == COIN_HUNDREDTHS else {})
        return {**terms, 'staff_audition_id': self.audition.pk, 'confirmation_id': self.confirmation.pk,
                'confirmed_by_account_id': self.audition.boss_id,
                'confirmed_by_business_cycle': self.audition.boss_cycle,
                'confirmed_at': self.confirmation.confirmed_at.isoformat()}

    def referral_snapshot(self):
        if not getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
            return None
        from orders.referral_cycle import capture
        user_id = LegacyAccountMap.objects.filter(account_id=self.audition.boss_id).values_list('legacy_user_id', flat=True).first()
        legacy = get_user_model().objects.filter(pk=user_id).first() if user_id else None
        return capture(self.audition.boss, legacy,
                       self.confirmation.candidate.provider_ids)
