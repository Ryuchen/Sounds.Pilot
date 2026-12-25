"""Boss and staff endpoints for store-card promised perks (PC06, PC07)."""
from collections.abc import Mapping

from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.permissions import IsClubAccountAuthenticated
from common.api_envelope import NoStoreCacheMixin, error_response
from console.permissions import get_account_permissions, is_console_account
from wallet.store_card_models import BossCard
from wallet.store_card_perks import (
    PERK_FULFILL_PERMISSION, PerkRuleError, claim_store_card_perk, extend_store_card_perk, redeem_store_card_perk,
    serialize_perk,
)


def _body(request, required, optional=()):
    data = request.data
    if not isinstance(data, Mapping):
        raise PerkRuleError(400, 'VALIDATION_ERROR', '请求体须为 JSON 对象')
    keys = set(data)
    if not set(required).issubset(keys) or keys - (set(required) | set(optional)):
        raise PerkRuleError(400, 'VALIDATION_ERROR', '请求字段不完整或包含不支持的字段')
    return {key: data[key] for key in keys if key in set(required) | set(optional)}


class _PerkView(NoStoreCacheMixin, APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser]

    def respond(self, perk, event, replayed):
        data = serialize_perk(perk)
        data['event_id'] = event.pk
        return Response({'code': 0, 'data': data, 'replayed': replayed})


class StoreCardPerkListView(_PerkView):
    def get(self, request, card_id):
        card = BossCard.objects.filter(pk=card_id, boss_id=request.account.pk).first()
        if card is None:
            return error_response(404, 'NOT_FOUND', '店存卡不存在')
        return Response({'code': 0, 'data': [serialize_perk(row) for row in card.perks.order_by('pk')]})


class StoreCardPerkClaimView(_PerkView):
    def post(self, request, card_id, perk_id):
        try:
            values = _body(request, ('quantity', 'expected_version', 'client_request_id'), ('note',))
            cycle = request.auth.get('business_cycle') if request.auth is not None else None
            if type(cycle) is not int:
                raise PerkRuleError(401, 'UNAUTHORIZED', '登录状态已变化，请重新登录')
            perk, event, replayed = claim_store_card_perk(
                account=request.account, card_id=card_id, perk_id=perk_id,
                quantity=values['quantity'], expected_version=values['expected_version'],
                client_request_id=values['client_request_id'], note=values.get('note', ''),
                token_business_cycle=cycle,
            )
        except PerkRuleError as exc:
            return error_response(exc.status, exc.code, str(exc))
        return self.respond(perk, event, replayed)


class StoreCardPerkStaffListView(_PerkView):
    def get(self, request):
        if not is_console_account(request.account) or PERK_FULFILL_PERMISSION not in get_account_permissions(request.account):
            return error_response(403, 'FORBIDDEN', '需要店存卡承诺权益交付权限')
        raw = request.query_params.get('card_id', '')
        if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) <= 9223372036854775807:
            return error_response(400, 'VALIDATION_ERROR', '请指定有效的店存卡编号')
        card_id = int(raw)
        card = BossCard.objects.filter(pk=card_id).first()
        if card is None:
            return error_response(404, 'NOT_FOUND', '店存卡不存在')
        perks = [serialize_perk(row) for row in card.perks.order_by('pk')]
        return Response({'code': 0, 'data': {'card_id': card_id, 'perks': perks}})


class StoreCardPerkRedeemView(_PerkView):
    def post(self, request, perk_id):
        try:
            values = _body(request, ('quantity', 'expected_version', 'client_request_id', 'note'))
            perk, event, replayed = redeem_store_card_perk(
                staff_account=request.account, perk_id=perk_id,
                quantity=values['quantity'], expected_version=values['expected_version'],
                client_request_id=values['client_request_id'], note=values['note'],
            )
        except PerkRuleError as exc:
            return error_response(exc.status, exc.code, str(exc))
        return self.respond(perk, event, replayed)


class StoreCardPerkExtendView(_PerkView):
    def post(self, request, perk_id):
        try:
            values = _body(request, ('days', 'reason_source', 'reason', 'expected_version', 'client_request_id'))
            perk, event, replayed = extend_store_card_perk(
                staff_account=request.account, perk_id=perk_id,
                days=values['days'], reason_source=values['reason_source'], reason=values['reason'],
                expected_version=values['expected_version'], client_request_id=values['client_request_id'],
            )
        except PerkRuleError as exc:
            return error_response(exc.status, exc.code, str(exc))
        return self.respond(perk, event, replayed)
