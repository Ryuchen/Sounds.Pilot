"""Store staff endpoints for PC01 bank evidence and card principal credits."""
from collections.abc import Mapping

from django.db import IntegrityError
from django.db.models import Q, Sum
from django.urls import path
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from club_accounts.authentication import ClubAccountAuthentication
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from common.media import build_media_url
from console.store_roles import CARD_BANK_REGISTRAR, CARD_BANK_VERIFIER
from engagement.db_conflict import api_lock_conflict
from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS
from wallet.services import MAX_REQUEST_ID_LENGTH
from wallet.store_card_bank import (
    StoreCardPurchaseOrder, prepare_store_card_purchase, read_store_card_bank_entry,
    register_store_card_bank_entry, verify_store_card_bank_entry, verify_store_card_bank_reversal,
)
from wallet.store_card_cash_proof import MAX_PAID_FEN, StoreCardCashProof, _permitted, read_store_card_cash_proof
from wallet.store_card_funding import StoreCardCredit, credit_store_card_cash
from wallet.store_card_history import read_store_card_history
from wallet.store_card_issuance import StoreCardIssuancePolicy
from wallet.store_card_models import BossCard, PrepaidCardProduct
from wallet.store_card_perk_views import StoreCardPerkExtendView, StoreCardPerkRedeemView, StoreCardPerkStaffListView
from wallet.store_card_refund_views import (
    StoreCardRefundDetailView, StoreCardRefundListView, StoreCardRefundPaymentView,
    StoreCardRefundPrepareView, StoreCardRefundReleaseView,
)
from wallet.store_card_tier_views import StoreCardTierEnableView, StoreCardTierListView
from common.api_envelope import NoStoreCacheMixin


_MAX_ID = 2 ** 63 - 1
_MAX_VERSION = 2 ** 31 - 1


class _Input(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            if set(data) - self.fields.keys():
                raise serializers.ValidationError({'non_field_errors': ['包含此操作不接受的字段']})
            if hasattr(data, 'getlist') and any(len(data.getlist(key)) != 1 for key in data):
                raise serializers.ValidationError({'non_field_errors': ['请求字段不能重复']})
        return super().to_internal_value(data)


class _OrderLookup(_Input):
    order_no = serializers.CharField(max_length=64)


class _CardHistoryLookup(_Input):
    card_id = serializers.IntegerField(min_value=1, max_value=_MAX_ID)


class _PrepareOrder(_OrderLookup):
    boss_id = serializers.IntegerField(min_value=1, max_value=_MAX_ID)
    boss_cycle = serializers.IntegerField(min_value=1, max_value=_MAX_VERSION)
    product_id = serializers.IntegerField(min_value=1, max_value=_MAX_ID)
    product_version = serializers.IntegerField(min_value=1, max_value=_MAX_VERSION)
    expected_fen = serializers.IntegerField(min_value=1, max_value=MAX_PAID_FEN)
    card_id = serializers.IntegerField(min_value=1, max_value=_MAX_ID, required=False, allow_null=True)


class _BankLookup(_Input):
    trade_no = serializers.CharField(max_length=64)


class _BankFacts(_BankLookup):
    recipient_ref = serializers.RegexField(r'\A[A-Za-z0-9_.:-]{1,128}\Z', max_length=128)
    paid_fen = serializers.IntegerField(min_value=1, max_value=MAX_PAID_FEN)
    settled_at = serializers.CharField(max_length=40)

    def validate_settled_at(self, value):
        try:
            timestamp = parse_datetime(value)
        except ValueError:
            timestamp = None
        if timestamp is None or timezone.is_naive(timestamp):
            raise serializers.ValidationError('银行结算时间须包含时区')
        return timestamp


class _RegisterBankEntry(_BankFacts):
    currency = serializers.ChoiceField(choices=['CNY'], default='CNY')
    proof_image = serializers.FileField()
    purchase_reference = serializers.CharField(max_length=64, required=False, allow_blank=True)
    reverses_trade_no = serializers.CharField(max_length=64, required=False)


class _ConfirmBankEvidence(_BankFacts):
    expected_version = serializers.IntegerField(min_value=1, max_value=_MAX_VERSION)
    content_sha256 = serializers.RegexField(r'\A[0-9a-f]{64}\Z')


class _ConfirmBankCredit(_ConfirmBankEvidence):
    order_no = serializers.CharField(max_length=64)


class _PostCredit(_BankLookup):
    receipt_version = serializers.IntegerField(min_value=1, max_value=_MAX_VERSION)
    policy_version = serializers.IntegerField(min_value=1, max_value=_MAX_VERSION)
    client_request_id = serializers.CharField(max_length=MAX_REQUEST_ID_LENGTH)


class _CardFundingConflict(APIException):
    status_code = 409
    default_detail = '店存卡原证或配置已有变化，请按原号核对后重试'


@api_lock_conflict
def _write(operation, account, **fields):
    try:
        return operation(account, **fields)
    except IntegrityError as exc:
        raise _CardFundingConflict() from exc
    except ValueError as exc:
        raise _CardFundingConflict(str(exc)) from exc


def _fields(serializer_class, data):
    serializer = serializer_class(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def _response(request, data):
    if request.method == 'POST':
        # The bank log, original order or credit holds the business audit.
        request._request._business_audit_recorded = True
    return Response({'code': 0, 'data': data})


def _order_data(order):
    return {'id': order.pk, 'order_no': order.order_no, 'kind': order.kind, 'boss_id': order.boss_id,
            'boss_cycle': order.boss_cycle, 'product_id': order.product_id, 'product_version': order.product_version,
            'card_id': order.card_id, 'expected_fen': order.expected_fen, 'created_at': order.created_at,
            'created_by_id': order.created_by_id, 'created_cycle': order.created_cycle}


def _verification_data(proof):
    policy_version = StoreCardIssuancePolicy.objects.filter(store_slug=proof.store_slug).values_list(
        'version', flat=True,
    ).first()
    credit_id = StoreCardCredit.objects.filter(cash_proof=proof).values_list('pk', flat=True).first()
    return {'id': proof.pk, 'status': proof.status, 'receipt_version': proof.version, 'trade_no': proof.trade_no,
            'bank_entry_id': proof.bank_entry_id, 'purchase_order_id': proof.purchase_order_id,
            'verified_by_id': proof.verified_by_id, 'verified_cycle': proof.verified_cycle,
            'verified_at': proof.verified_at, 'reversed_at': proof.reversed_at,
            'policy_version': policy_version, 'credit_id': credit_id}


def _bank_data(request, entry):
    data = {'id': entry.pk, 'trade_no': entry.trade_no, 'recipient_ref': entry.recipient_ref,
            'paid_fen': entry.paid_fen, 'currency': entry.currency, 'settled_at': entry.settled_at,
            'settlement': entry.settlement, 'version': entry.version, 'purchase_reference': entry.purchase_reference,
            'reverses_trade_no': entry.reverses.trade_no if entry.reverses_id else None,
            'content_sha256': entry.content_sha256, 'proof_image_url': build_media_url(request, entry.proof_image),
            'recorded_by_id': entry.recorded_by_id, 'recorded_cycle': entry.recorded_cycle,
            'recorded_at': entry.recorded_at, 'checked_by_id': entry.checked_by_id,
            'checked_cycle': entry.checked_cycle, 'checked_at': entry.checked_at}
    if not entry.reverses_id:
        data.update(entry.reversals.aggregate(
            recorded_reversal_fen=Sum('paid_fen', default=0),
            checked_reversal_fen=Sum('paid_fen', filter=Q(version=2), default=0),
        ))
        if _permitted(request.account):
            proof = StoreCardCashProof.objects.filter(bank_entry=entry, store_slug=entry.store_slug).first()
            data['verification'] = _verification_data(proof) if proof else None
    return data


class _StaffBankView(NoStoreCacheMixin, APIView):
    authentication_classes = [ClubAccountAuthentication]
    permission_classes = [IsClubAccountAuthenticated]
    parser_classes = [JSONParser]

    def require_role(self, request, role=CARD_BANK_VERIFIER):
        if not _permitted(request.account, role=role):
            raise PermissionDenied('需要本店店存卡银行登记或核证授权')


class StoreCardHistoryView(_StaffBankView):
    def get(self, request):
        self.require_role(request)
        params = _fields(_CardHistoryLookup, request.query_params)
        try:
            history = read_store_card_history(params['card_id'])
        except BossCard.DoesNotExist as exc:
            raise NotFound('未找到本店店存卡') from exc
        return _response(request, history)


class StoreCardPurchaseOrderView(_StaffBankView):
    def get(self, request):
        self.require_role(request)
        data = _fields(_OrderLookup, request.query_params)
        order = StoreCardPurchaseOrder.objects.filter(store_slug=current_store().slug, **data).first()
        if order is None or order.order_no != data['order_no']:
            raise NotFound('未找到本店原开卡或续充单')
        return _response(request, _order_data(order))

    def post(self, request):
        self.require_role(request)
        data = dict(_fields(_PrepareOrder, request.data))
        boss_id, cycle = data.pop('boss_id'), data.pop('boss_cycle')
        boss = ClubAccount.objects.filter(pk=boss_id, account_type=ClubAccount.AccountType.BOSS).first()
        product = PrepaidCardProduct.objects.filter(pk=data.pop('product_id')).first()
        card_id = data.pop('card_id', None)
        card = BossCard.objects.filter(pk=card_id).first() if card_id is not None else None
        if not boss or not product or (card_id is not None and card is None):
            raise NotFound('未找到本店老板、卡档或原卡')
        if boss.business_cycle != cycle:
            raise _CardFundingConflict('老板在店周期已变化')
        order = _write(prepare_store_card_purchase, request.account, boss=boss, product=product, card=card, **data)
        return _response(request, _order_data(order))


class StoreCardBankEntryView(_StaffBankView):
    parser_classes = [MultiPartParser]

    def get(self, request):
        data = _fields(_BankLookup, request.query_params)
        try:
            entry = read_store_card_bank_entry(request.account, data['trade_no'])
        except ValueError as exc:
            raise NotFound('未找到本店银行原流水') from exc
        return _response(request, _bank_data(request, entry))

    def post(self, request):
        self.require_role(request, CARD_BANK_REGISTRAR)
        data = _fields(_RegisterBankEntry, request.data)
        entry = _write(register_store_card_bank_entry, request.account, **data)
        return _response(request, _bank_data(request, entry))


class StoreCardBankVerifyView(_StaffBankView):
    def post(self, request):
        self.require_role(request)
        data = _fields(_ConfirmBankCredit, request.data)
        proof = _write(verify_store_card_bank_entry, request.account, **data)
        return _response(request, _verification_data(proof))


class StoreCardBankReversalVerifyView(_StaffBankView):
    def post(self, request):
        self.require_role(request)
        data = _fields(_ConfirmBankEvidence, request.data)
        entry = _write(verify_store_card_bank_reversal, request.account, **data)
        return _response(request, _bank_data(request, entry))


class StoreCardPostCreditView(_StaffBankView):
    throttle_scope = 'wallet_write'

    def post(self, request):
        self.require_role(request)
        data = _fields(_PostCredit, request.data)
        try:
            proof = read_store_card_cash_proof(request.account, data['trade_no'])
        except ValueError as exc:
            raise NotFound('未找到本店实收核证') from exc
        order = proof.purchase_order
        if order is None:
            raise _CardFundingConflict('实收回执尚未关联独立银行到账与本店原单')
        credit = _write(credit_store_card_cash, request.account, boss=order.boss, product=order.product,
                        product_version=order.product_version, card=order.card, **data)
        return _response(request, {
            'id': credit.pk, 'receipt_id': credit.receipt_id, 'card_id': credit.receipt.card_id,
            'trade_no': credit.receipt.trade_no, 'kind': credit.receipt.kind, 'paid_fen': credit.receipt.paid_fen,
            'purchase_order_id': credit.cash_proof.purchase_order_id, 'cash_proof_id': credit.cash_proof_id,
            'receipt_version': credit.cash_proof_version, 'operator_id': credit.receipt.operator_id,
            'operator_cycle': credit.operator_cycle, 'client_request_id': credit.request.request_id,
            'coin_units_per_coin': COIN_HUNDREDTHS, 'principal_before': credit.principal_before_hundredths,
            'credited': credit.credited_hundredths, 'principal_after': credit.principal_after_hundredths,
        })


urlpatterns = [
    path('orders/', StoreCardPurchaseOrderView.as_view(), name='store-card-funding-orders'),
    path('history/', StoreCardHistoryView.as_view(), name='store-card-funding-history'),
    path('bank-entries/', StoreCardBankEntryView.as_view(), name='store-card-bank-entries'),
    path('bank-entries/verify/', StoreCardBankVerifyView.as_view(), name='store-card-bank-verify'),
    path('bank-entries/verify-reversal/', StoreCardBankReversalVerifyView.as_view(), name='store-card-bank-verify-reversal'),
    path('post/', StoreCardPostCreditView.as_view(), name='store-card-funding-post'),
    path('tiers/', StoreCardTierListView.as_view(), name='store-card-tier-list'),
    path('tiers/<int:tier_id>/enable/', StoreCardTierEnableView.as_view(), name='store-card-tier-enable'),
    path('perks/', StoreCardPerkStaffListView.as_view(), name='store-card-perk-list'),
    path('perks/<int:perk_id>/redeem/', StoreCardPerkRedeemView.as_view(), name='store-card-perk-redeem'),
    path('perks/<int:perk_id>/extend/', StoreCardPerkExtendView.as_view(), name='store-card-perk-extend'),
    path('card-refunds/', StoreCardRefundListView.as_view(), name='store-card-refund-list'),
    path('card-refunds/prepare/', StoreCardRefundPrepareView.as_view(), name='store-card-refund-prepare'),
    path('card-refunds/<uuid:case_id>/', StoreCardRefundDetailView.as_view(), name='store-card-refund-detail'),
    path('card-refunds/<uuid:case_id>/record-payment/', StoreCardRefundPaymentView.as_view(),
         name='store-card-refund-payment'),
    path('card-refunds/<uuid:case_id>/release/', StoreCardRefundReleaseView.as_view(),
         name='store-card-refund-release'),
]
