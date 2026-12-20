"""Read an owner's existing card records in the authenticated store context."""

from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db.models import Q
from rest_framework.exceptions import ValidationError
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import AccessToken

from club_accounts.models import ClubAccount
from club_accounts.tokens import account_for_claims
from orders.store_card_evidence import verified_card_refund_posting
from orders.models import NegotiationExecution, Order
from stores.context import current_store
from stores.db import connection, transaction
from wallet.book_snapshot import read_wallet_book
from wallet.models import BossCard
from wallet.money import COIN_HUNDREDTHS
from wallet.store_card_history import checked_store_card_receipts
from wallet.store_card_payment import verified_original_card_payment


def _owner_for_history(token):
    # The caller supplies request.auth from ClubAccountAuthentication. Resolve
    # it again against the current store and account before reading history.
    if not isinstance(token, AccessToken):
        raise PermissionDenied('请使用本店老板身份登录')
    try:
        owner = account_for_claims(token)
    except TokenError as exc:
        raise PermissionDenied(str(exc)) from exc
    if owner.account_type != ClubAccount.AccountType.BOSS:
        raise PermissionDenied('请使用本店老板身份登录')
    return owner


def _owner_snapshot():
    if current_store() is None:
        raise PermissionDenied('请从所属门店入口登录')
    return read_wallet_book() if connection.vendor == 'mysql' else transaction.atomic()


def _checked_history_payment(order):
    payment = verified_original_card_payment(order)
    response = payment.request.response
    result = response['data']
    if (type(response['code']) is not int or type(result['id']) is not int
            or type(result.get('amount')) is not int or result['amount'] != order.amount
            or type(order.funding_confirmation['card_id']) is not int
            or any(type(result['payment'][key]) is not int
                   for key in ('card_id', 'amount', 'coin_units_per_coin', 'receipt_id'))):
        raise ValueError('店存卡原扣款回执类型待核对')
    return payment


def _checked_history_return(order, refund):
    if (order.payment_status != Order.PaymentStatus.REFUNDED
            and not NegotiationExecution.objects.filter(refund=refund, customer_transaction__isnull=True).exists()):
        raise ValueError('店存卡原协商返款待核对')
    return verified_card_refund_posting(refund, lock=False)[1]


def _card_order_totals(card):
    """Total original debits and actual returns independently in hundredths."""
    orders = Order.objects.filter(
        Q(store_card_payment__card=card)
        | Q(customer_account_id=card.boss_id, funding_confirmation__source='CARD_PRINCIPAL',
            funding_confirmation__card_id=card.pk),
    )
    consumed = refunded = 0
    unverified_return = False
    for order in orders.iterator(chunk_size=100):
        try:
            payment = _checked_history_payment(order)
        except (ObjectDoesNotExist, ValueError):
            return None, None
        if payment.card_id != card.pk:
            return None, None
        consumed += payment.debited_hundredths

        refunds = list(order.refund_records.all()[:2])
        if not refunds:
            if (order.payment_status != Order.PaymentStatus.PAID or order.refunded_at
                    or hasattr(payment, 'principal_return')):
                unverified_return = True
            continue
        if len(refunds) != 1:
            unverified_return = True
            continue
        try:
            returned = _checked_history_return(order, refunds[0])
        except (ObjectDoesNotExist, ValidationError, ValueError):
            unverified_return = True
        else:
            refunded += returned.returned_hundredths
    return consumed or None, None if unverified_return else (refunded or None)


def _card_snapshot(card):
    terms = card.opening_terms()
    consumed, refunded = _card_order_totals(card)
    return {
        'card_id': card.pk,
        'store_slug': terms.store_slug,
        'status': card.status,
        'principal_hundredths': card.principal_hundredths,
        'principal_coins': card.principal_hundredths // COIN_HUNDREDTHS,
        'opening_terms': {
            'tier_id': terms.tier_id,
            'tier_version': terms.tier_version,
            'price_rate': terms.price_rate,
            'eligible_service_ids': sorted(terms.eligible_service_ids),
        },
        'consumed_hundredths': consumed,
        'refunded_hundredths': refunded,
    }


def list_owned_store_cards(token):
    """List recorded cards regardless of current eligibility for new purchases."""
    with _owner_snapshot():
        owner = _owner_for_history(token)
        cards = [_card_snapshot(card) for card in BossCard.objects.filter(boss_id=owner.pk).order_by('pk')]
    _owner_for_history(token)
    return cards


def read_owned_store_card(token, card_id):
    """Read one card and its recorded receipts, or raise BossCard.DoesNotExist."""
    with _owner_snapshot():
        owner = _owner_for_history(token)
        if type(card_id) is not int or card_id <= 0:
            raise BossCard.DoesNotExist('店存卡不存在')
        card = BossCard.objects.get(pk=card_id, boss_id=owner.pk)
        result = _card_snapshot(card)
        result['receipts'] = [
            {'kind': receipt.kind, 'received_fen': receipt.paid_fen if verified else None}
            for receipt, _, verified in checked_store_card_receipts(card)
        ]
    _owner_for_history(token)
    return result
