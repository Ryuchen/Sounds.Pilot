"""Atomic multi-gift checkout using the same ledger path as a single gift."""
import hashlib
import json
from django.conf import settings
from stores.db import transaction
from rest_framework.exceptions import ValidationError
from club_accounts.models import ClubAccount
from wallet.book_write_gate import admit_wallet_write
from wallet.receipts import fund_success
from wallet.money import LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.services import claim_fund_write, get_wallet
from .financial_lock import lock_payroll_if_enabled
from .models import ServiceItem
from .gifts import MAX_GIFT_QUANTITY, gift_available, gift_context
from common.api_envelope import error_from_status, error_response


class LineRequest:
    def __init__(self, request, data, lifecycle_participants=None):
        self.original, self.data = request, data
        self.lifecycle_participants = lifecycle_participants
    def __getattr__(self, key):
        return getattr(self.original, key)


class BasketRejected(Exception):
    def __init__(self, response):
        self.response = response


def send_basket(view, request, *, order_id=None):
    if request.account.account_type != ClubAccount.AccountType.BOSS:
        return error_from_status(403, '仅老板可以赠送礼物')
    items = request.data.get('items')
    request_id = request.data.get('client_request_id')
    if not isinstance(request_id, str) or not 8 <= len(request_id) <= 128:
        return error_from_status(400, '请重新确认赠礼操作')
    if not isinstance(items, list) or not 1 <= len(items) <= 30:
        return error_from_status(400, '请选择 1 至 30 款礼物')
    quantities = {}
    for item in items:
        if not isinstance(item, dict) or type(item.get('gift_service_id')) is not int or not 1 <= item['gift_service_id'] < 2**63 or type(item.get('quantity')) is not int or not 1 <= item['quantity'] <= MAX_GIFT_QUANTITY:
            return error_from_status(400, '礼物或赠送数量无效')
        pk = item['gift_service_id']
        quantities[pk] = quantities.get(pk, 0) + item['quantity']
        if quantities[pk] > MAX_GIFT_QUANTITY:
            return error_from_status(400, '单款礼物最多赠送 999 件')
    lifecycle_participants = None
    if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
        from .gift_lifecycle import participants
        try:
            lifecycle_participants = participants(request, order_id)
        except ValidationError as exc:
            return error_from_status(400, str(exc.detail[0]))
    try:
        with transaction.atomic():
            admit_wallet_write()
            if lifecycle_participants:
                from club_accounts.provider_lifecycle import ProviderLifecycleError
                from .gift_lifecycle import lock_and_check
                try:
                    active = lock_and_check(*lifecycle_participants)
                except ProviderLifecycleError:
                    return error_from_status(503, '陪玩账号状态暂不可核验，请联系客服')
                if not active:
                    return error_from_status(409, '收礼陪玩状态已变化，请重新选择')
            lock_payroll_if_enabled()
            if order_id is not None:
                # Match single gifts and source-order refunds before wallets.
                try:
                    gift_context(request, order_id=order_id, provider_id=request.data.get('provider_id'), lock=True)
                except ValidationError as exc:
                    return error_from_status(400, str(exc.detail[0]))
            from .financial_lock import lock_order_money
            lock_order_money()
            wallet = get_wallet(account=request.account, user=request.legacy_user, for_update=True)
            services = list(ServiceItem.objects.select_for_update().select_related('service_category').filter(
                pk__in=quantities, is_active=True, service_category__is_active=True, service_category__is_gift=True,
                purchase_mode='DIRECT', is_addon=False, gameplay__isnull=True).order_by('pk'))
            if len(services) != len(quantities) or any(not gift_available(item) for item in services):
                return error_from_status(400, '部分礼物已下架或不在活动时间内，请重新选择')
            units = wallet.coin_units_per_coin
            submitted_units = request.data.get('coin_units_per_coin', LEGACY_COIN_UNITS)
            if type(submitted_units) is not int or submitted_units != units:
                return error_response(409, 'WALLET_UNIT_CHANGED', '钱包记账单位已变化，请刷新后重新确认')
            total = convert_coin_units(sum(item.price * quantities[item.pk] for item in services), LEGACY_COIN_UNITS, units)
            expected = request.data.get('expected_amount')
            if type(expected) is not int or expected != total:
                return error_response(409, 'PRICE_CHANGED', '礼物价格已变化，请刷新后重新确认')
            if not 0 < total <= coin_amount_limit(units) or not wallet.is_active or wallet.balance < total:
                return error_from_status(400, '钱包不可用或余额不足，请核对赠礼金额')
            from engagement.services import wallet_funding_parts
            if wallet_funding_parts(wallet)['prepaid_balance'] < total:
                return error_from_status(400, '本金余额不足，礼物只能使用本金支付')
            fingerprint = {'items': quantities, 'provider': request.data.get('provider_id'), 'source': order_id, 'total': total}
            if units != LEGACY_COIN_UNITS:
                fingerprint['coin_units_per_coin'] = units
            allowed, reason = claim_fund_write(account=request.account, request_id=request_id, scope='order.tip',
                fingerprint=json.dumps(fingerprint, sort_keys=True))
            if not allowed:
                return error_from_status(409, reason)
            orders = []
            for item in services:
                payload = {**request.data, 'gift_service_id': item.pk, 'quantity': quantities[item.pk],
                    'expected_amount': convert_coin_units(item.price * quantities[item.pk], LEGACY_COIN_UNITS, units),
                    'client_request_id': 'giftline:' + hashlib.sha256(f'{request_id}:{item.pk}'.encode()).hexdigest()}
                payload.pop('items', None)
                response = view.create_one(LineRequest(request, payload, lifecycle_participants), order_id, book_admitted=True)
                if response.data.get('code') != 0:
                    raise BasketRejected(response)
                orders.append(response.data['data'])
            data = {
                'orders': orders, 'amount': total, 'quantity': sum(quantities.values()),
                'naming_days': sum(item.gift_naming_days * quantities[item.pk] for item in services),
            }
            if units != LEGACY_COIN_UNITS:
                data['coin_units_per_coin'] = units
            return fund_success(request, 'order.tip', msg='礼物已全部送达', data=data)
    except BasketRejected as error:
        return error.response
