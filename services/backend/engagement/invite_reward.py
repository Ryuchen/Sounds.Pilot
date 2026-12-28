"""Award once from the first conclusively eligible payment of an original invitation."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from dataclasses import dataclass
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError
from club_accounts.models import ClubAccount
from console.invite_attribution_lookup import _legacy_matches
from console.invite_referral_binding import AUDIT_RESOURCE, SCOPE as INVITATION_SCOPE
from console.models import AdminAuditLog
from orders.financial_lock import lock_existing_order_money
from orders.grab_refunded_facts import verified_coin_refund
from orders.models import Order, OrderPlatformSubsidy
from orders.ordinary_refund_receipt_evidence import verified_shares
from orders.points_service_payment import needs_integrated_processing
from orders.precise_negotiation import terms_unit
from orders.settlement import SettlementError
from stores.context import current_store
from stores.db import transaction
from stores.license_benefits import check_new_benefits
from wallet.book_write_gate import admit_wallet_write
from wallet.models import IdempotencyKey, Transaction
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units
from wallet.receipts import fingerprint_for
from wallet.services import MAX_REQUEST_ID_LENGTH, claim_idempotency_key
from wallet.store_card_payment import (
    StoreCardOrderPayment, is_card_principal_order, verified_original_card_payment, verify_order_card_return,
)
from common.canonical_json import digest as compute_digest
from .confirmation import aftersale_deadline, settlement_ready
from .default_funding_refunds import verified_sources, verify_default_principal_posting
from .funding_wallet import validate_order_funding_sources
from .invite_codes import SOURCE_VERSION, active_boss
from .models import InviteRewardReceipt, InviteRewardRuleVersion, PointLedger, RetirementAudit
from .selected_funding_precision import original_paid_rows, uses_precise_funding
from .services import change_points, locked_profile
from .store_card_confirmation import settled_card_payment
SCOPE = 'engagement.invite-reward'
POINT_KIND = 'INVITE_REWARD'
PAYMENT_CUTOFF = 'last_wallet_transaction_id'
CARD_PAYMENT_CUTOFF = 'last_store_card_order_payment_id'
RULE_SCOPE = 'engagement.invite-reward-rule'
class InviteRewardConflict(APIException):
    status_code = 409
    default_code = 'INVITE_REWARD_CONFLICT'
    default_detail = '邀请奖励操作编号或原发放凭证待核对'
@dataclass(frozen=True)
class InviteRewardDecision:
    state: str
    order_id: int | None = None
    receipt: InviteRewardReceipt | None = None
def _invitation_facts(invitation, store):
    evidence = invitation.response
    if not isinstance(evidence, dict) or set(evidence) != {
        'source', 'code_sha256', 'owner_account_id', 'owner_business_cycle',
    }:
        return None
    source = evidence['source']
    digest = evidence['code_sha256']
    if (not isinstance(source, dict) or set(source) != {
            'version', 'store_id', 'store_slug', 'inviter_account_id', 'inviter_business_cycle',
    } or (source['version'], source['store_id'], source['store_slug']) != (SOURCE_VERSION, store.pk, store.slug)
            or not isinstance(digest, str) or len(digest) != 64
            or any(c not in '0123456789abcdef' for c in digest)):
        return None
    ids = (evidence['owner_account_id'], evidence['owner_business_cycle'],
           source['inviter_account_id'], source['inviter_business_cycle'])
    if any(type(value) is not int or value <= 0 for value in ids) or ids[0] == ids[2]:
        return None
    fingerprint = compute_digest([invitation.request_id, invitation.account.business_cycle, evidence], compact=False)
    if invitation.request_fingerprint != fingerprint:
        return None
    audits = list(AdminAuditLog.objects.filter(
        resource=AUDIT_RESOURCE, object_id=str(ids[0]), status_code=200, method='PATCH',
    ).order_by('pk')[:2])
    if len(audits) != 1 or audits[0].operator_account_id != invitation.account_id:
        return None
    audit = audits[0]
    if audit.request_body != {**evidence, 'client_request_id': invitation.request_id, 'reference_id': invitation.pk}:
        return None
    return (*ids, audit.created_at)
def _original_buyer_debit(order, payment):
    if (payment is None or payment.amount >= 0 or payment.created_at < order.created_at
            or payment.wallet.account_id != order.customer_account_id or payment.wallet.user_id != order.customer_id
            or payment.reversal_of_id or payment.reversals.exists()
            or payment.balance_after != payment.balance_before + payment.amount):
        return False
    try:
        return -payment.amount == convert_coin_units(order.amount, LEGACY_COIN_UNITS, payment.coin_units_per_coin)
    except ValueError:
        return False
def _verified_wallet_posting_order(candidates):
    debits = [payment for _, _, _, payment in candidates]
    first, last = debits[0], debits[-1]
    if not all(_original_buyer_debit(order, payment) for _, _, order, payment in candidates):
        return False
    # Checkout inserts the PAY row while holding this wallet's row lock.
    # Confirm the ledger from the first to the last debit continues in those same units.
    ledger = Transaction.objects.filter(
        wallet_id=first.wallet_id, pk__range=(first.pk, last.pk),
    ).order_by('pk').values_list('status', 'coin_units_per_coin', 'balance_before', 'amount', 'balance_after')
    balance = first.balance_before
    for status, units, before, amount, after in ledger.iterator():
        if (status != Transaction.Status.SUCCESS or units != first.coin_units_per_coin
                or before != balance or after != before + amount):
            return False
        balance = after
    return balance == last.balance_after
def _wallet_reorder_blocks(candidates, positions):
    by_posting = sorted(positions, key=lambda position: candidates[position][1])
    start = 0
    rightmost = -1
    for index, position in enumerate(positions):
        rightmost = max(rightmost, by_posting[index])
        # Close a block when the two orders contain the same prefix of wallet payments.
        if rightmost != position:
            continue
        if start < index:
            yield positions[start], position, [candidates[i] for i in by_posting[start:index + 1]]
        start = index + 1
def _restore_wallet_payment_order(candidates):
    positions_by_wallet = defaultdict(list)
    for position, (_, _, _, payment) in enumerate(candidates):
        if isinstance(payment, Transaction):
            positions_by_wallet[payment.wallet_id].append(position)
    times = [paid_at or order.created_at for paid_at, _, order, _ in candidates]
    ordered = candidates.copy()
    review_orders = set()
    for wallet_id, positions in positions_by_wallet.items():
        for start, end, affected in _wallet_reorder_blocks(candidates, positions):
            # Include equal timestamps at either edge of the disputed block.
            first_at = bisect_left(times, times[start])
            stop = bisect_right(times, times[end])
            overlapping_orders = {
                order.pk for _, _, order, payment in candidates[first_at:stop]
                if not isinstance(payment, Transaction) or payment.wallet_id != wallet_id
            }
            if overlapping_orders or not _verified_wallet_posting_order(affected):
                review_orders.update(overlapping_orders)
                review_orders.update(order.pk for _, _, order, _ in affected)
                continue
            ordered[start:end + 1] = affected
    # Apply review by order after reordering so ties cannot overwrite a proven prefix.
    for index, (_, posting_id, order, payment) in enumerate(ordered):
        if order.pk in review_orders:
            ordered[index] = (None, posting_id, order, payment)
    return ordered
def _payment_candidates(orders, *, registered_at=None):
    payments = defaultdict(list)
    for row in Transaction.objects.filter(
        order_id__in=[order.pk for order in orders], tx_type='PAY', status='SUCCESS',
    ).select_related('wallet').order_by('created_at', 'pk'):
        payments[row.order_id].append(row)
    candidates = []
    for order in orders:
        rows = payments[order.pk]
        if is_card_principal_order(order):
            try:
                card_payment = verified_original_card_payment(order)
                if card_payment.created_at < max(order.created_at, card_payment.request.created_at):
                    raise ValueError('原卡扣款时间待核对')
            except ValueError:
                candidates.append((order.created_at, 0, order, None))
            else:
                if registered_at is None or card_payment.created_at >= registered_at:
                    candidates.append((card_payment.created_at, card_payment.pk, order, card_payment))
            continue
        if (not rows and order.payment_status == Order.PaymentStatus.UNPAID
                and order.funding_terms is None and not order.refunded_at
                and not (order.transactions.exists() or order.refund_records.exists()
                         or order.funding_allocations.exists() or order.point_allocations.exists()
                         or hasattr(order, 'default_points_snapshot') or needs_integrated_processing(order))):
            continue
        payment = rows[0] if len(rows) == 1 else None
        if (payment and registered_at is not None and payment.created_at < registered_at
                and _original_buyer_debit(order, payment)):
            continue
        # A paid order with insufficient proof may precede a later verified payment.
        candidates.append((payment.created_at if payment else order.created_at,
                           payment.pk if payment else 0, order, payment))
    # An order must exist before its original payment. This bounds review without assigning a payment time.
    candidates.sort(key=lambda candidate: (candidate[0] or candidate[2].created_at, candidate[1], candidate[2].pk))
    return _restore_wallet_payment_order(candidates)
def _verified_provider_debits(execution, buyer_wallet_id, as_of):
    refund = execution.refund
    if not refund.recovered_amount and not execution.shares.filter(wallet_transaction__isnull=False).exists():
        return set()
    units = terms_unit(execution.proposal.precise_basis)
    debits = set()
    for share in verified_shares(execution):
        debit = share.wallet_transaction
        if debit is None:
            continue
        if (debit.wallet_id == buyer_wallet_id or debit.coin_units_per_coin != units
                or share.coin_units_per_coin != units or refund.recovered_coin_units_per_coin != units
                or not refund.created_at <= debit.created_at <= as_of):
            raise ValidationError('协商退款的陪玩扣款凭证待核对')
        debits.add(debit.pk)
    return debits
def _wallet_amounts(order, payment, as_of):
    if (not _original_buyer_debit(order, payment) or payment.created_at > as_of
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or needs_integrated_processing(order)):
        return None
    try:
        paid = -convert_coin_units(payment.amount, payment.coin_units_per_coin, COIN_HUNDREDTHS)
        if order.funding_terms is None:
            snapshot = verify_default_principal_posting(order, payment.wallet)
            sources = verified_sources(order, snapshot, lock=False)
            source_units = snapshot.coin_units_per_coin
        elif uses_precise_funding(order):
            sources = original_paid_rows(order, payment)
            source_units = COIN_HUNDREDTHS
        else:
            sources = list(order.funding_allocations.select_related('lot'))
            validate_order_funding_sources(order, sources)
            source_units = LEGACY_COIN_UNITS
        if convert_coin_units(sum(row.amount for row in sources), source_units, COIN_HUNDREDTHS) != paid:
            return None
        credits = order.transactions.filter(tx_type='REFUND', status='SUCCESS')
        if order.payment_status == Order.PaymentStatus.PAID:
            if order.refunded_at or order.refund_records.exists() or credits.exists():
                return None
            refunded, refund_ids = 0, ()
        else:
            fact = verified_coin_refund(order, as_of=as_of)
            if fact is None:
                return None
            refunded = convert_coin_units(fact.refunded_units, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
            refund_ids = fact.refund_ids
            provider_debits = set()
            for refund in order.refund_records.select_related(
                'customer_transaction', 'negotiation_execution__customer_transaction',
            ):
                execution = getattr(refund, 'negotiation_execution', None)
                credit = refund.customer_transaction
                if (not execution and isinstance(refund.benefit_effects, dict)
                        and 'negotiation_execution_version' in refund.benefit_effects):
                    return None
                if execution:
                    if credit and credit.pk != execution.customer_transaction_id:
                        return None
                    credit = execution.customer_transaction
                    if credit is None:
                        return None
                    provider_debits.update(_verified_provider_debits(execution, payment.wallet_id, as_of))
                if credit and (credit.order_id != order.pk or credit.wallet_id != payment.wallet_id
                               or credit.status != 'SUCCESS' or credit.tx_type != 'REFUND'
                               or credit.operator_id != refund.operator_id
                               or credit.operator_account_id != refund.operator_account_id
                               or credit.created_at < refund.created_at or credit.created_at > as_of
                               or convert_coin_units(credit.amount, credit.coin_units_per_coin, LEGACY_COIN_UNITS) != refund.amount):
                    return None
            # Only positive postings to the original buyer wallet count toward the refund.
            other_postings = credits.exclude(wallet_id=payment.wallet_id, amount__gt=0)
            if set(other_postings.values_list('pk', flat=True)) != provider_debits:
                return None
        source_refunds = convert_coin_units(sum(row.refunded_amount for row in sources), source_units, COIN_HUNDREDTHS)
        if source_refunds != refunded:
            return None
        return paid, refunded, refund_ids
    except (SettlementError, ValidationError, ValueError):
        return None
def _card_amounts(order, payment, as_of):
    if (payment.created_at > as_of or order.amount != order.original_amount
            or order.addon_intents.filter(payment__isnull=False).exists()
            or order.status_logs.filter(action='TRANSFER').exists() or order.prestart_handoffs.exists()):
        return None
    paid = payment.debited_hundredths
    refunds = list(order.refund_records.order_by('pk')[:2])
    if order.payment_status == Order.PaymentStatus.PAID:
        if (refunds or order.refunded_at or hasattr(payment, 'principal_return')
                or order.transactions.filter(tx_type='REFUND').exists()):
            return None
        return paid, 0, ()
    if len(refunds) != 1 or not order.cancelled_at or order.in_service_at or order.completed_at:
        return None
    refund = refunds[0]
    if not (payment.created_at <= order.cancelled_at <= as_of and payment.created_at <= refund.created_at <= as_of):
        return None
    try:
        returned = verify_order_card_return(refund, order)
    except ValueError:
        return None
    return paid, returned.returned_hundredths, (refund.pk,)
def _card_settlement_verified(order, payment, as_of):
    if not payment.created_at <= order.completed_at <= order.settled_at <= as_of:
        return False
    try:
        if settled_card_payment(order, new_benefit=True).pk != payment.pk:
            return False
    except SettlementError:
        return False
    # Sales are settled independently of whether that order earned VIP growth.
    sale = getattr(order, 'consumption_confirmation', None)
    if sale is None:
        return order.consumption_confirmed_at is None
    return (sale.account_id == order.customer_account_id and sale.business_cycle == order.business_cycle
            and sale.amount == order.amount and not sale.refunded_amount
            and sale.reversed_at is None and sale.reversed_by_refund_id is None
            and sale.confirmed_at == order.consumption_confirmed_at
            and order.settled_at <= sale.confirmed_at <= as_of)
def _retired_cycle_cutoff(buyer, buyer_cycle, registered_at, now):
    if buyer.account_type != ClubAccount.AccountType.BOSS or buyer.business_cycle <= buyer_cycle:
        return None
    retirement = RetirementAudit.objects.filter(
        account=buyer, business_cycle=buyer_cycle, created_at__gte=registered_at, created_at__lte=now,
    ).first()
    if retirement is None or not isinstance(retirement.snapshot, dict):
        return None
    facts = retirement.snapshot
    if (facts.get('account_id') != buyer.pk or facts.get('business_cycle') != buyer_cycle
            or facts.get('blocking_reasons') != []
            or facts.get('wallet_balance') != 0 or facts.get('wallet_frozen') != 0):
        return None
    return retirement.created_at
def _closed_before_retirement(order, payment, fully_refunded, cutoff):
    if order.status == Order.Status.CANCELLED:
        if not (fully_refunded and order.cancelled_at and payment.created_at <= order.cancelled_at <= cutoff):
            return False
    elif order.status != Order.Status.COMPLETED or not order.completed_at:
        return False
    if order.completed_at:
        deadline = aftersale_deadline(order)
        if not deadline or not payment.created_at <= order.completed_at <= deadline <= cutoff:
            return False
        if not fully_refunded and not order.settled_at:
            return False
    if order.settled_at and not (order.completed_at or payment.created_at) <= order.settled_at <= cutoff:
        return False
    return all(
        case.account_id == order.customer_account_id
        and case.status in ('RESOLVED', 'REFUNDED', 'PARTIALLY_REFUNDED')
        and case.resolved_at is not None
        and payment.created_at <= case.created_at <= case.resolved_at <= cutoff
        for case in order.aftersales.all()
    )
def _grant_fingerprint(invitation_id):
    return fingerprint_for(SCOPE, {'invitation_id': invitation_id})
def rule_data(rule):
    if rule is None:
        return {'version': 0, 'effective_at': None, 'minimum_net_coin_hundredths': None, 'reward_point_hundredths': None}
    return {'version': rule.pk, 'effective_at': rule.effective_at.isoformat(),
            'minimum_net_coin_hundredths': rule.minimum_net_coin_hundredths,
            'reward_point_hundredths': rule.reward_point_hundredths}
def _published_cutoffs(version):
    request = version.request
    data = request.response
    if request.scope != RULE_SCOPE or not isinstance(data, dict):
        return None
    audit = list(AdminAuditLog.objects.filter(
        resource='invite-reward-rule', object_id=str(version.pk), method='PUT',
        status_code=200, operator_account_id=request.account_id,
    ).values_list('request_body', flat=True)[:2])
    saved = rule_data(version)
    if (len(audit) != 1 or not isinstance(audit[0], dict)
            or audit[0].get('client_request_id') != request.request_id or audit[0].get('after') != saved):
        return None
    cutoffs = {}
    for key in (PAYMENT_CUTOFF, CARD_PAYMENT_CUTOFF):
        if key == CARD_PAYMENT_CUTOFF and key not in data and key not in audit[0]:
            continue  # Historical versions have only a wallet boundary.
        cutoff = data.get(key)
        if (type(cutoff) is not int or cutoff < 0
                or type(audit[0].get(key)) is not int or audit[0][key] != cutoff):
            return None
        cutoffs[key] = cutoff
    return cutoffs if data == {**saved, **cutoffs} else None
def _existing_grant(invitation_id, request_id):
    receipt = InviteRewardReceipt.objects.filter(invitation_id=invitation_id).select_related(
        'request', 'rule', 'ledger', 'payment', 'card_payment',
    ).first()
    if receipt is None:
        return None
    ledger, request = receipt.ledger, receipt.request
    payment = receipt.payment if receipt.payment_id is not None else receipt.card_payment
    if ((receipt.payment_id is None) == (receipt.card_payment_id is None)
            or request.request_id != request_id or request.scope != SCOPE
            or request.request_fingerprint != _grant_fingerprint(invitation_id)
            or request.response != {'receipt_id': receipt.pk, 'ledger_id': receipt.ledger_id}
            or request.account_id != ledger.account_id or ledger.kind != POINT_KIND
            or ledger.event_key != f'invite-reward:{invitation_id}'
            or ledger.order_id != payment.order_id or ledger.amount != receipt.rule.reward_point_hundredths):
        raise InviteRewardConflict()
    return InviteRewardDecision('REPLAYED', ledger.order_id, receipt)
@transaction.atomic
def award_invite_reward(invitation_id, request_id):
    """Check a single original invitation and atomically post its first eligible award."""
    store = current_store()
    if store is None or transaction.get_connection().alias != store.database_alias:
        raise InviteRewardConflict('无法确定邀请奖励所属门店')
    if (not isinstance(request_id, str) or not 1 <= len(request_id) <= MAX_REQUEST_ID_LENGTH
            or request_id.strip() != request_id or not request_id.isprintable()):
        raise ValidationError('请填写有效的邀请奖励操作编号')
    previously_awarded = _existing_grant(invitation_id, request_id)
    if previously_awarded:
        return previously_awarded
    invitation = IdempotencyKey.objects.filter(pk=invitation_id, scope=INVITATION_SCOPE).select_related('account').first()
    facts = _invitation_facts(invitation, store) if invitation else None
    if facts is None:
        return InviteRewardDecision('REVIEW')
    buyer_id, buyer_cycle, inviter_id, inviter_cycle, registered_at = facts
    admit_wallet_write()
    candidates = Order.objects.filter(
        customer_account_id=buyer_id, business_cycle=buyer_cycle,
        amount__gt=0, is_gift_snapshot=False, source_order_id__isnull=True,
    )
    orders = list(candidates.select_for_update().order_by('pk').prefetch_related('store_card_payment'))
    if first_card := next((order for order in orders if is_card_principal_order(order)), None):
        try:
            lock_existing_order_money()
        except SettlementError:
            return InviteRewardDecision('REVIEW', first_card.pk)
    accounts = {row.pk: row for row in ClubAccount.objects.select_for_update().filter(
        pk__in=[buyer_id, inviter_id],
    ).order_by('pk')}
    invitation = IdempotencyKey.objects.select_for_update().get(pk=invitation.pk)
    previously_awarded = _existing_grant(invitation_id, request_id)
    if previously_awarded:
        return previously_awarded
    buyer, inviter = accounts.get(buyer_id), accounts.get(inviter_id)
    if (buyer is None or not active_boss(inviter) or inviter.business_cycle != inviter_cycle
            or _invitation_facts(invitation, store) != facts):
        return InviteRewardDecision('REVIEW')
    if list(candidates.order_by('pk').values_list('pk', flat=True)) != [order.pk for order in orders]:
        return InviteRewardDecision('WAITING')
    as_of = timezone.now()
    retired_at = None
    if buyer.business_cycle != buyer_cycle:
        retired_at = _retired_cycle_cutoff(buyer, buyer_cycle, registered_at, as_of)
        if retired_at is None:
            return InviteRewardDecision('REVIEW')
    elif not active_boss(buyer) or buyer.inviter_id != inviter_id or not _legacy_matches(buyer, inviter):
        return InviteRewardDecision('REVIEW')
    versions = InviteRewardRuleVersion.objects.select_related('request').order_by('-pk')
    cutoffs = {}
    earlier_payments = []
    payments = _payment_candidates(orders, registered_at=registered_at)
    # A payment under review can still share its original timestamp with a different source.
    card_times = {payment.created_at for _, _, _, payment in payments if isinstance(payment, StoreCardOrderPayment)}
    wallet_times = {payment.created_at for _, _, _, payment in payments if isinstance(payment, Transaction)}
    ambiguous_times = card_times & wallet_times
    for paid_at, _, order, payment in payments:
        card = isinstance(payment, StoreCardOrderPayment)
        if paid_at is None or paid_at in ambiguous_times or (card and paid_at == registered_at):
            return InviteRewardDecision('REVIEW', order.pk)
        before_binding = order.created_at < registered_at and not order.inviter_id and not order.inviter_account_id
        if not before_binding and order.inviter_account_id != inviter_id:
            return InviteRewardDecision('REVIEW', order.pk)
        cutoff_at = retired_at or as_of
        amounts = _card_amounts(order, payment, cutoff_at) if card else _wallet_amounts(order, payment, cutoff_at)
        if amounts is None:
            return InviteRewardDecision('REVIEW', order.pk)
        paid, refunded, refund_ids = amounts
        if retired_at is not None:
            if not _closed_before_retirement(order, payment, paid == refunded, retired_at):
                return InviteRewardDecision('REVIEW', order.pk)
            cancelled = order.status == Order.Status.CANCELLED
        else:
            completed_and_closed = (order.completed_at and order.completed_at <= as_of and settlement_ready(order))
            cancelled = (order.status == Order.Status.CANCELLED and paid == refunded and
                         (completed_and_closed or (not order.completed_at and not order.aftersales.filter(status='OPEN').exists())))
            if not cancelled and (order.status != Order.Status.COMPLETED or not completed_and_closed):
                return InviteRewardDecision('WAITING', order.pk)
        if card and not cancelled:
            if not order.settled_at:
                return InviteRewardDecision('WAITING', order.pk)
            if not _card_settlement_verified(order, payment, cutoff_at):
                return InviteRewardDecision('REVIEW', order.pk)
        rule = None
        for version in versions:
            if version.pk not in cutoffs:
                cutoffs[version.pk] = _published_cutoffs(version)
            published = cutoffs[version.pk]
            if published is None:
                return InviteRewardDecision('REVIEW', order.pk)
            if card and CARD_PAYMENT_CUTOFF not in published:
                if paid_at == version.effective_at:
                    return InviteRewardDecision('REVIEW', order.pk)
                applies = paid_at > version.effective_at
            else:
                applies = payment.pk > published[CARD_PAYMENT_CUTOFF if card else PAYMENT_CUTOFF]
            if applies:
                rule = version
                break
        reason = None
        if cancelled:
            reason = 'FULLY_REFUNDED_CANCELLATION'
        elif rule is None:
            reason = 'NO_RULE_AT_PAYMENT'
        elif paid - refunded < rule.minimum_net_coin_hundredths:
            reason = 'BELOW_MINIMUM'
        if reason:
            earlier_payments.append({
                'order_id': order.pk, ('card_payment_id' if card else 'payment_id'): payment.pk,
                'rule_id': rule.pk if rule else None,
                'paid_coin_hundredths': paid, 'refunded_coin_hundredths': refunded,
                'refund_ids': list(refund_ids), 'reason': reason,
            })
            continue
        admission, _ = check_new_benefits()
        if admission != 'ALLOW':
            return InviteRewardDecision('REVIEW', order.pk)
        event_key = f'invite-reward:{invitation.pk}'
        if PointLedger.objects.filter(event_key=event_key).exists():
            return InviteRewardDecision('REVIEW', order.pk)
        if not claim_idempotency_key(account=inviter, request_id=request_id, scope=SCOPE):
            raise InviteRewardConflict()
        request = IdempotencyKey.objects.get(account=inviter, request_id=request_id)
        ledger = change_points(locked_profile(inviter), rule.reward_point_hundredths, event_key,
                               POINT_KIND, '邀请好友首笔订单奖励', order=order)
        receipt = InviteRewardReceipt.objects.create(
            invitation=invitation, request=request, rule=rule, ledger=ledger,
            payment=None if card else payment, card_payment=payment if card else None,
            buyer_business_cycle=buyer_cycle, inviter_business_cycle=inviter_cycle,
            paid_coin_hundredths=paid, refunded_coin_hundredths=refunded, refund_ids=list(refund_ids),
            earlier_payments=earlier_payments,
        )
        request.request_fingerprint = _grant_fingerprint(invitation.pk)
        request.response = {'receipt_id': receipt.pk, 'ledger_id': ledger.pk}
        request.save(update_fields=['request_fingerprint', 'response'])
        return InviteRewardDecision('AWARDED', order.pk, receipt)
    return InviteRewardDecision('NOT_QUALIFIED')
