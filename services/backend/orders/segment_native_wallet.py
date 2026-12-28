"""Keep a native payment's original split and prove its service transfer separately."""
from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from engagement.selected_funding_precision import fingerprint_rows, verify_principal_for_negotiation
from wallet.money import (COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units,
                          legacy_coin_units_to_hundredths)

from .fixed_wallet_commission import verified_fee
from .models import (OrderOriginalShareTransfer, OrderPlatformSubsidy, OrderSegmentSettlementManifest, OrderSegmentTransferBasis,
                     OrderStatusLog, Reservation)
from .precise_prestart_handoff import _sources
from .precise_settlement import _valid_credit, verify_plan
from .precise_settlement_models import OrderPreciseSettlement
from .settlement import SettlementError, compute_provider_income
from .state_machine import IllegalTransitionError
from .transfer_economics import allocate_same_rule_fixed_seat, allocate_two_party_fixed_commission
from .transfer_limit_models import OrderTransferSeatEvent


def _order_events(order):
    return OrderOriginalShareTransfer.objects.filter(previous_segment__attribution__order=order)


def has_transfer(order):
    return _order_events(order).filter(native_wallet_proof__isnull=False).exists()


def requires_transfer_proof(order):
    """Recognize service transfers even if the percentage-wallet proof was lost."""
    return (_order_events(order).exists()
            or order.status_logs.filter(action=OrderStatusLog.Action.TRANSFER, from_status=order.Status.IN_SERVICE,
                                        to_status=order.Status.IN_SERVICE).exists()
            or OrderSegmentSettlementManifest.objects.filter(order=order, plan__has_key='native_wallet_transfer').exists())


def _original_terms(order, plan, share):
    from engagement.models import OrderPointAllocation
    from wallet.models import Transaction
    from .negotiation_zero import marked_execution_id
    from .order_commission_override import OVERRIDE_SOURCE

    units = plan.coin_units_per_coin
    paid = convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    payment = plan.payment
    if (order.required_provider_count != 1 or order.escort_mode != order.EscortMode.SINGLE
            or order.dispatch_route != order.DispatchRoute.PUBLIC or order.requires_boss_selection
            or order.settlement_mode != order.SettlementMode.REPORT_APPROVAL
            or order.payment_status != order.PaymentStatus.PAID or order.amount != order.original_amount or paid <= 0
            or order.is_gift_snapshot or order.source_order_id or order.experience_kind or order.room_required_snapshot
            or (order.funding_terms is None and order.funding_allocations.exists())
            or order.game_commission_snapshot or order.commission_source == OVERRIDE_SOURCE
            or order.inviter_id or order.inviter_account_id or order.inviter_commission
            or order.prestart_handoffs.exists() or order.refund_records.exists() or marked_execution_id(order)
            or order.addon_intents.filter(payment__isnull=False).exists()
            or Reservation.objects.filter(order=order).exists()
            or OrderPlatformSubsidy.objects.filter(order=order).exists()
            or plan.finalized_at or plan.shop_transaction_id or plan.vip_discount_terms is not None
            or plan.discount_terms is not None
            or units != COIN_HUNDREDTHS or plan.paid_amount != paid
            or not _valid_credit(payment, order_id=order.pk, amount=-paid, kind=Transaction.TxType.PAY, units=units)
            or payment.wallet.user_id != order.customer_id or payment.wallet.account_id != order.customer_account_id
            or order.transactions.filter(tx_type=Transaction.TxType.PAY).exclude(pk=payment.pk).exists()
            or order.transactions.filter(Q(tx_type__in=(Transaction.TxType.REFUND, Transaction.TxType.EARNINGS_FREEZE,
                                                        Transaction.TxType.EARNINGS_RELEASE))
                                         | Q(reversal_of__isnull=False)).exists()
            or OrderPointAllocation.objects.filter(Q(refunded_amount__gt=0) | Q(released=True), order=order).exists()
            or share.version != 0 or share.handoff_id or share.transfer_event_id
            or share.commission_type not in ('PERCENT', 'FIXED') or order.commission_type != share.commission_type
            or not 0 <= share.commission_rate <= 100
            or share.posted_at or share.income_transaction_id
            or share.settlement_base != paid
            or share.provider_income != compute_provider_income(
                paid, share.commission_type, share.commission_rate, share.commission_fixed)
            or plan.shop_income != paid - share.provider_income):
        raise SettlementError('服务中转单的原百分位分账或原付款待核对')
    terms = {'plan_id': plan.pk, 'payment_id': payment.pk, 'payment_at': payment.created_at.isoformat(),
             'paid_amount': paid, 'buyer_account_id': order.customer_account_id, 'buyer_cycle': order.business_cycle,
             'share': [share.pk, share.assignment_id, share.provider_id, share.provider_account_id,
                       share.provider_business_cycle, share.commission_rate, share.provider_income]}
    if share.commission_type == 'FIXED':
        fee = verified_fee(order, share.fixed_rule, source=order.commission_source,
                           original_price=order.original_amount, observed_at=payment.created_at)
        if (order.commission_source not in ('service', 'global') or share.commission_rate or order.commission_rate
                or order.commission_fixed != fee or share.commission_fixed != legacy_coin_units_to_hundredths(fee)):
            raise SettlementError('服务中转单的固定抽成原分账待核对')
        terms['fixed_rule'] = share.fixed_rule
    elif share.commission_fixed or share.fixed_rule:
        raise SettlementError('服务中转单的比例抽成原分账待核对')
    if order.funding_terms is None:
        terms['sources'] = _sources(order, plan)
    else:
        # The order and store funding mutex protect the immutable selection
        # during writes. A replay uses its own consistent read snapshot.
        snapshot = order.funding_terms
        if (not isinstance(snapshot, dict)
                or any(type(snapshot.get(field)) is not bool for field in ('vip_enabled', 'points_enabled'))
                or type(snapshot.get('points_rate')) is not int or not 0 <= snapshot['points_rate'] <= 1000
                or type(snapshot.get('birthday_multiplier')) is not int or not 1 <= snapshot['birthday_multiplier'] <= 10):
            raise SettlementError('服务中转单的原付款权益快照待核对')
        try:
            sources = verify_principal_for_negotiation(order, payment, returned=0)
        except (ValidationError, ValueError) as exc:
            raise SettlementError('服务中转单的原选择式本金待核对') from exc
        assignments = list(order.status_logs.filter(action=OrderStatusLog.Action.ASSIGN,
            operator_account_id=order.customer_account_id, from_status=order.Status.PENDING,
            to_status=order.Status.GRABBED, reason='老板指定陪玩').order_by('pk')[:2])
        if (len(assignments) != 1 or not order.in_service_at
                or not payment.created_at <= assignments[0].created_at <= order.in_service_at):
            raise SettlementError('选择式本金转单的原老板指定凭证待核对')
        terms['sources'] = fingerprint_rows(sources)
        terms['selected_funding'] = {key: value for key, value in snapshot.items() if key != 'sources'}
        terms['buyer_assignment_log'] = assignments[0].pk
    return terms


def prepare(order, plan, assignments, commands, profiles, *, penalty_units):
    from .segment_reports import enabled as reports_enabled
    from .segment_settlement import enabled as settlement_enabled
    from wallet.deposit_amounts import precise_cash_deposit_ready
    from wallet.models import RefundDepositDeficit, RefundDepositRecoveryPermit, Wallet, new_wallet_coin_units
    from wallet.services import WalletAddressingError, get_wallet

    if (len(commands) != 1 or len(assignments) != 1
            or not reports_enabled() or not settlement_enabled(order)
            or not getattr(settings, 'WALLET_HUNDREDTHS_API_ENABLED', False)
            or new_wallet_coin_units() != COIN_HUNDREDTHS
            or _order_events(order).exists()):
        raise IllegalTransitionError('当前订单的百分位逐段分账条件待核对')
    cmd, assignment = commands[0], assignments[0]
    if (cmd['old_provider_account_id'] != assignment.provider_account_id
            or cmd['split_value'] or not isinstance(cmd.get('original_share'), dict)
            or assignment.settled_at or assignment.released_at
            or cmd['new_provider_account'].pk == assignment.provider_account_id):
        raise IllegalTransitionError('百分位转单须使用原未结席位和双方确认的原价份额')
    if cmd['penalty'] and penalty_units != COIN_HUNDREDTHS:
        from .transfer_penalties import TransferPenaltyUnitChanged
        raise TransferPenaltyUnitChanged('转单罚款须按当前钱包百分位重新确认')
    try:
        incoming = cmd.get('_segment_commission_plan')
        if not incoming or incoming['commission_type'] not in ('FIXED', 'PERCENT'):
            raise SettlementError('接替陪玩的原抽成待核对')
        if plan is None:
            from .original_share_rules import agreed_transfer
            from .points_native_transfer import original_terms, remaining_principal
            if incoming['commission_type'] != 'PERCENT' or cmd['penalty']:
                raise SettlementError('积分转单的固定抽成或罚款待核对')
            terms = original_terms(order, assignment)
            retained, transferred = (cmd['original_share'].get(field) for field in ('retained', 'transferred'))
            agreed_transfer(order.original_amount, ((1, retained), (2, transferred)))
            remaining_principal(terms, retained, transferred, incoming['commission_rate'])
        else:
            shares = verify_plan(order, plan, assignments)
            terms = _original_terms(order, plan, shares[assignment.pk])
        incoming_fixed = incoming['commission_type'] == 'FIXED'
        if incoming_fixed:
            rule = incoming.get('entry_fixed_rule')
            if not rule:
                raise SettlementError('接替陪玩的固定规则缺失')
            incoming['same_fixed_rule'] = rule == terms.get('fixed_rule')
        needs_cash = 'selected_funding' in terms or 'fixed_rule' in terms or incoming_fixed
        recipients = {assignment.provider_account_id: assignment.provider_id,
                      cmd['new_provider_account'].pk: cmd['new_provider'].pk}
        if (RefundDepositDeficit.objects.filter(account_id__in=recipients, remaining__gt=0).exists()
                or RefundDepositRecoveryPermit.objects.filter(account_id__in=recipients, closed_at__isnull=True).exists()):
            raise SettlementError('转单陪玩钱包或押金补差待核对')
        for account_id, user_id in sorted(recipients.items()):
            profile = profiles.get(user_id)
            wallet = get_wallet(account_id=account_id, user_id=user_id, create=False, bind_missing=False, for_update=True)
            if (not profile or profile.account_id != account_id or not wallet or not wallet.is_active
                    or (wallet.account_id, wallet.user_id, wallet.coin_units_per_coin) != (account_id, user_id, COIN_HUNDREDTHS)
                    or (needs_cash and not precise_cash_deposit_ready(profile))
                    or (profile.deposit_mode != 'EARNINGS'
                        and profile.deposit_paid_hundredths < legacy_coin_units_to_hundredths(profile.effective_deposit_required))):
                raise SettlementError('转单陪玩钱包或现金押金待核对')
        if not Wallet.objects.select_for_update().filter(user__username=settings.PLATFORM_SYSTEM_USERNAME,
                account__isnull=True, is_active=True, coin_units_per_coin=COIN_HUNDREDTHS).exists():
            raise SettlementError('转单门店钱包归属或单位待核对')
        return terms
    except (SettlementError, WalletAddressingError, ValueError) as exc:
        raise IllegalTransitionError(str(exc)) from exc


def _fixed_terms(order, event, old, new, funding, basis):
    original_rule = funding.get('fixed_rule')
    incoming_rule = new.entry_fixed_rule
    original_price = order.original_amount
    old_fixed, new_fixed = old.commission_type == 'FIXED', new.commission_type == 'FIXED'
    if (old_fixed != (original_rule is not None) or new_fixed != (incoming_rule is not None)
            or old.entry_fixed_rule is not None
            or any(snap.commission_fixed or snap.fixed_rule_total is not None
                   for snap in (old, new) if snap.commission_type == 'PERCENT')):
        raise SettlementError('原段与接替段的抽成类型待核对')
    if not old_fixed and not new_fixed:
        if basis.fixed_fee_store_shortfall is not None:
            raise SettlementError('比例转单存在未归属的固定尾差')
        return None
    old_total = order.commission_fixed if old_fixed else 0
    if old_fixed and (old.commission_rate or old.commission_source != original_rule['source']
            or (old.commission_fixed, old.fixed_rule_total) != (old_total, old_total)):
        raise SettlementError('转出段的原固定抽成待核对')
    new_total = 0
    if new_fixed:
        new_total = verified_fee(order, incoming_rule, source=new.commission_source,
                                 original_price=original_price, observed_at=event.created_at)
        if new.commission_rate or new.fixed_rule_total != new_total:
            raise SettlementError('接替段的固定抽成待核对')
    same_rule = old_fixed and new_fixed and original_rule == incoming_rule
    shortfall = None
    try:
        if same_rule:
            _, incoming_fee, shortfall = allocate_same_rule_fixed_seat(
                original_price, old_total, old.commission_fixed, event.retained_share, event.transferred_share)
        else:
            amounts = allocate_two_party_fixed_commission(
                original_price, event.retained_share, event.transferred_share, old_total, new_total)
            incoming_fee = amounts.incoming
    except ValueError as exc:
        raise SettlementError('固定抽成逐段分摊待核对') from exc
    if new.commission_fixed != incoming_fee or basis.fixed_fee_store_shortfall != shortfall:
        raise SettlementError('转单固定抽成份额或尾差待核对')
    return {'incoming_rule': incoming_rule, 'same_rule': same_rule,
            'incoming_fee': incoming_fee, 'shortfall': shortfall}


def _event_terms(order, event, old, new, seat, log, funding):
    previous, following = event.previous_segment, event.next_segment
    assignment = seat.seat
    basis = OrderSegmentTransferBasis.objects.filter(transfer=event).first()
    if (event.retained_share <= 0 or event.transferred_share <= 0
            or old.commission_type not in ('FIXED', 'PERCENT') or new.commission_type not in ('FIXED', 'PERCENT')
            or not previous.started_at
            or previous.started_at > event.created_at or not event.agreement
            or previous.released_at != event.created_at or following.accepted_at != event.created_at
            or previous.slot != following.slot
            or (previous.original_share, following.original_share) != (event.retained_share, event.transferred_share)
            or event.original_share_before != old.incoming_basis
            or (seat.old_account_id, seat.new_account_id, seat.sequence, seat.seat.slot) != (
                event.previous_segment.provider_account_id, event.next_segment.provider_account_id, 1, event.previous_segment.slot)
            or (assignment.initial_account_id, assignment.current_account_id, assignment.transfer_count) != (
                seat.old_account_id, seat.new_account_id, 1)
            or seat.created_at > event.created_at or event.created_at > log.created_at
            or log.operator_account_id != event.operator_id or log.action != OrderStatusLog.Action.TRANSFER
            or not basis or (basis.basis_before, basis.retained_basis, basis.transferred_basis,
                             basis.remainder_numerator) != (
                                event.original_share_before, event.retained_share, event.transferred_share, 0)
            or (old.retained_basis, new.incoming_basis) != (event.retained_share, event.transferred_share)):
        raise SettlementError('百分位转单的双方履约及抽成待核对')
    fixed = _fixed_terms(order, event, old, new, funding, basis)
    terms = {'event_id': event.pk, 'seat_event_id': seat.pk, 'status_log_id': log.pk, 'basis_id': basis.pk,
            'operator_id': event.operator_id, 'agreement': event.agreement, 'reason': log.reason,
            'transferred_at': event.created_at.isoformat(),
            'segments': [[segment.pk, segment.provider_account_id, segment.provider_business_cycle,
                          snap.pk, snap.commission_source, snap.commission_rate, basis]
                         for segment, snap, basis in (
                             (event.previous_segment, old, event.retained_share),
                             (event.next_segment, new, event.transferred_share))]}
    if fixed:
        terms['fixed_commission'] = fixed
    if 'points_payment' in funding:
        from .points_native_transfer import remaining_principal
        if (fixed or old.commission_rate != funding['original_split']['commission_rate']
                or legacy_coin_units_to_hundredths(event.original_share_before) != funding['original_split']['original_share']):
            raise SettlementError('积分转单的原比例和份额待核对')
        terms['remaining_principal'] = remaining_principal(funding, event.retained_share, event.transferred_share,
                                                           new.commission_rate)
    return terms


def record(order, original, at, seat, log, *, penalty=None):
    events = list(_order_events(order).select_related('previous_segment__financial_snapshot',
                                                      'next_segment__financial_snapshot')[:2])
    try:
        if len(events) != 1 or events[0].created_at != at:
            raise SettlementError('百分位转单的原事务凭证缺失')
        event = events[0]
        transfer = _event_terms(order, event, event.previous_segment.financial_snapshot,
                                event.next_segment.financial_snapshot, seat, log, original)
        if penalty is not None:
            transfer['penalty'] = penalty
        event.native_wallet_proof = {'version': 1, 'funding': original, 'transfer': transfer}
        event.save(update_fields=['native_wallet_proof'])
        verify(order, events)
        return event
    except (SettlementError, AttributeError) as exc:
        raise IllegalTransitionError('百分位转单的原价与抽成凭证待核对') from exc


def _verify_penalty(order, penalty, event, seat, log, provider_id):
    from wallet.models import Transaction
    from .transfer_penalties import matches_posted_penalty

    debits = order.transactions.filter(tx_type=Transaction.TxType.PENALTY)
    if penalty is None:
        if debits.exists():
            raise SettlementError('百分位转单存在未归属的罚款流水')
        return
    if not isinstance(penalty, dict) or set(penalty) != {'line', 'reason'}:
        raise SettlementError('百分位转单的原罚款凭证待核对')
    line = penalty['line']
    if (not matches_posted_penalty(order, line, seat, log, reason=penalty['reason'], provider_id=provider_id,
                                   transferred_at=event.created_at)
            or debits.exclude(pk=line['transaction_id']).exists()):
        raise SettlementError('百分位转单的原罚单及实扣流水待核对')


def verify(order, events=None, *, refund=None):
    from .points_service_payment import uses_native_payment

    if events is None:
        events = list(_order_events(order).select_related('previous_segment__financial_snapshot',
                                                         'next_segment__financial_snapshot')[:2])
    plan = OrderPreciseSettlement.objects.filter(order=order).select_related('payment__wallet').first()
    points = uses_native_payment(order)
    if not plan and not points:
        if any(event.native_wallet_proof is not None for event in events):
            raise SettlementError('百分位转单的原付款分账缺失')
        return None
    if len(events) != 1:
        raise SettlementError('百分位转单的原履约事件待核对')
    event = events[0]
    if points:
        if plan:
            raise SettlementError('积分转单存在多余原付款分账')
        shares = list(order.providers.filter(provider_account_id=event.previous_segment.provider_account_id)[:2])
    else:
        shares = list(plan.shares.all()[:2])
    if len(shares) != 1:
        raise SettlementError('百分位转单的原分账席位待核对')
    share = shares[0]
    if points:
        from .points_native_transfer import original_terms
        funding = original_terms(order, share, original_segment=event.previous_segment, refund=refund)
        payment_at = order.points_redemption.payment.created_at
    else:
        funding = _original_terms(order, plan, share)
        payment_at = plan.payment.created_at
    try:
        old, new = event.previous_segment.financial_snapshot, event.next_segment.financial_snapshot
    except AttributeError as exc:
        raise SettlementError('百分位转单的抽成快照缺失') from exc
    proof = event.native_wallet_proof
    saved_event = proof.get('transfer') if isinstance(proof, dict) else None
    if (not isinstance(saved_event, dict)
            or event.previous_segment.provider_account_id != share.provider_account_id
            or event.previous_segment.provider_business_cycle != share.provider_business_cycle
            or not event.previous_segment.started_at or payment_at > event.previous_segment.started_at
            or old.commission_rate != share.commission_rate
            or order.provider_account_id != event.next_segment.provider_account_id):
        raise SettlementError('百分位转单的原陪玩或抽成待核对')
    if any(type(saved_event.get(field)) is not int for field in ('seat_event_id', 'status_log_id')):
        raise SettlementError('百分位转单的席位或操作审计待核对')
    seat = OrderTransferSeatEvent.objects.filter(pk=saved_event['seat_event_id'], seat__order=order).select_related('seat').first()
    log = OrderStatusLog.objects.filter(pk=saved_event['status_log_id'], order=order, from_status=order.Status.IN_SERVICE,
                                        to_status=order.Status.IN_SERVICE).first()
    if not seat or not log:
        raise SettlementError('百分位转单的席位或操作审计待核对')
    transfer = _event_terms(order, event, old, new, seat, log, funding)
    penalty = saved_event.get('penalty')
    _verify_penalty(order, penalty, event, seat, log, share.provider_id)
    if penalty is not None:
        transfer['penalty'] = penalty
    terms = {'version': 1, 'funding': funding, 'transfer': transfer}
    if terms != proof:
        raise SettlementError('百分位转单的原始凭证已变化')
    return terms
