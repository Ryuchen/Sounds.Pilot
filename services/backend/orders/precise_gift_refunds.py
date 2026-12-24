"""Recover precise gift payments while the original income is frozen."""
from dataclasses import replace
from datetime import timedelta

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.db.models import Sum
from stores.context import current_store
from wallet.deposit_amounts import deposit_pool_balance
from wallet.income import _require_freeze_clock, valid_freeze_transaction, valid_release_transaction
from wallet.models import IncomeHold, SettlementClockEvidence, Transaction, Wallet
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, coin_amount_limit, convert_coin_units
from wallet.settlement_clocks import SettlementClockError, receipt, sample, valid_evidence

from common.canonical_json import digest
from .gift_refund_deposit import CASH_DEPOSIT
from .gift_refund_rounding import ROUNDING, amount_in_hundredths
from .gift_wallet_evidence import (GIFT_REFUND_CUTOVER, GiftRecovery, gift_recipient_cycle, gift_source_evidence,
                                   gift_wallet_units, precise_gift_history, precise_gift_posting)
from .refund_math import proportional_targets
from .refunds import PLAN_SALT, RefundError, parse_refund_amount, request_fingerprint


def _original_amount(order):
    return convert_coin_units(order.amount, LEGACY_COIN_UNITS, COIN_HUNDREDTHS)


def original_order_amount(order, requested):
    """The refund intent is in hundredths and the order header retains tenths."""
    if requested is None:
        return None
    try:
        return convert_coin_units(parse_refund_amount(requested, _original_amount(order)),
                                  COIN_HUNDREDTHS, LEGACY_COIN_UNITS)
    except ValueError as exc:
        raise RefundError('礼物退款金额无法按原成交单位核对', code='REFUND_INVALID_AMOUNT') from exc


def _credit_deltas(credits, prior, amount):
    weights = {entry.pk: entry.amount for entry in credits}
    before, after = proportional_targets(weights, prior), proportional_targets(weights, prior + amount)
    return {key: after[key] - before[key] for key in weights}


def _prior_facts(recoveries, referral):
    from .case_wallet_refund import MARKER

    return [{
        'refund_id': item.refund.pk,
        'credit_id': item.refund.customer_transaction_id,
        'provider_amount': item.provider_amount,
        'shop_amount': item.shop_amount,
        'reversal_ids': list(item.refund.recovery_lines.order_by('pk').values_list('reversal_transaction_id', flat=True)),
        'case_receipt': item.refund.benefit_effects.get(MARKER),
        **({'direct_evidence': item.direct_evidence} if item.direct_evidence else {}),
        **({'referral_funding': _referral_facts(item.referral_funding, referral)} if item.referral_funding else {}),
    } for item in recoveries]


def _freeze_receipt(order, proof, hold):
    row = receipt(order, 'HOLD', hold.pk, 'FREEZE')
    if (not row or not valid_evidence(row.clock_evidence, row.observed_at) or row.deadline_at != hold.release_at
            or not order.completed_at <= order.created_at <= proof.payment.created_at <= proof.income.created_at
                   <= hold.created_at <= hold.freeze_transaction.created_at <= row.created_at):
        return None
    return row


def _case_episode(case):
    if not isinstance(case.history, list) or any(not isinstance(row, dict) for row in case.history):
        return []
    return [row for row in case.history if row.get('created_at') == case.created_at.isoformat()
            and row.get('client_request_id') == case.client_request_id and row.get('reason') == case.reason
            and not any(row.get(key) for key in ('addon_payment_id', 'affected_provider_account_ids', 'affected_segment_ids'))]


def _open_case(order, payment, *, lock=False):
    from engagement.confirmation import aftersale_deadline

    deadline = aftersale_deadline(order)
    if deadline is None:
        return None
    cases = order.aftersales.filter(status='OPEN', created_at__lt=deadline)
    case = (cases.select_for_update() if lock else cases).first()
    if case:
        episode = _case_episode(case)
        if (case.account_id != order.customer_account_id or case.addon_payment_id or case.resolved_at
                or case.affected_provider_account_ids or case.affected_segment_ids
                or payment.created_at > case.created_at
                or len(episode) != 1 or episode[0] != case.history[-1]
                or episode[0].get('status') != 'OPEN' or episode[0].get('resolved_at')):
            raise RefundError('原礼物售后开启凭证待核对', code='REFUND_LEDGER_INCOMPLETE')
    return case


def _has_hold_movements(order, *, deposit=None):
    movements = order.transactions.filter(tx_type__in=[
        Transaction.TxType.EARNINGS_FREEZE, Transaction.TxType.EARNINGS_RELEASE,
        Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME,
    ])
    if deposit:
        movements = movements.exclude(pk__in=(deposit.store_debit.pk, deposit.credit.pk))
    return (IncomeHold.objects.filter(income_transaction__order=order).exists()
            or SettlementClockEvidence.objects.filter(order=order, subject_type='HOLD').exists()
            or movements.exists())


def _check_remainder_case(recoveries, case):
    from django.utils.dateparse import parse_datetime
    from .case_wallet_refund import MARKER

    if not recoveries:
        return
    old_cases = [row.refund.benefit_effects.get(MARKER) for row in recoveries]
    if any(receipt and (not case or receipt['case_id'] != case.pk) for receipt in old_cases):
        raise RefundError('请从原售后轮次办理跨单位余款', code='REFUND_CASE_REQUIRED')
    last_refund, last_case = recoveries[-1].refund, old_cases[-1]
    closed_at = parse_datetime(last_case['case_resolved_at']) if last_case else last_refund.customer_transaction.created_at
    if case and case.created_at < closed_at:
        raise RefundError('原礼物售后轮次先后待核对', code='REFUND_LEDGER_INCOMPLETE')


def immediate_referral_due(order, amount):
    """Verify a historical referral share before reserving its U10 funding."""
    proof = precise_gift_history(order, allow_legacy=True)
    if (not proof or not proof.referral or type(amount) is not int or amount <= 0
            or not gift_recipient_cycle(order) or _has_hold_movements(order)):
        raise RefundError('原即时礼物分账、整笔退款或及时工单待核对', code='REFUND_LEDGER_INCOMPLETE')
    case = _open_case(order, proof.payment)
    if not case:
        raise RefundError('原即时礼物须从及时开启的售后办理', code='REFUND_CASE_REQUIRED')
    _check_remainder_case(proof.recoveries, case)
    prior = sum(row.refund.amount for row in proof.recoveries)
    if amount != order.amount - prior:
        raise RefundError('旧礼物补资须按已核对的本金余款', code='REFUND_INVALID_AMOUNT')
    credits = [proof.income, *proof.referral] + ([proof.shop] if proof.shop else [])
    deltas = _credit_deltas(credits, prior, amount)
    return sum(deltas[row.pk] for row in proof.referral)


def _referral_facts(funding, referral):
    return {'allocation_id': funding.pk, 'receipt_id': funding.receipt_id, 'amount': funding.amount,
            'request_key': funding.request_key, 'credits': [[row.pk, row.amount, row.wallet_id] for row in referral]}


def build_plan(order, requested, *, lock=False, draft_refund_id=None, gift_case_id=None):
    from django.utils import timezone
    from club_accounts.models import ClubAccount
    from engagement.confirmation import refund_within_aftersale_window
    from users.models import EscortProfile
    from wallet.refund_deposit import enabled as deposit_enabled
    from .models import Order

    # A transition may already have set CANCELLED on its in-memory instance.
    original = Order.objects.get(pk=order.pk) if draft_refund_id else order
    original_units = gift_wallet_units(original)
    legacy = original_units == LEGACY_COIN_UNITS
    proof = precise_gift_history(original, draft_refund_id=draft_refund_id, allow_legacy=legacy)
    if legacy and requested is not None:
        requested = convert_coin_units(parse_refund_amount(requested, original.amount), LEGACY_COIN_UNITS, COIN_HUNDREDTHS)
    if (not proof or not current_store() or proof.income.amount <= 0
            or original.transactions.filter(status=Transaction.Status.SUCCESS,
                tx_type__in=[Transaction.TxType.EARNINGS_RELEASE, Transaction.TxType.DEPOSIT,
                            Transaction.TxType.DEPOSIT_INCOME]).exists()):
        raise RefundError('原礼物分账或收益冻结待核对', code='REFUND_LEDGER_INCOMPLETE')
    immediate = proof.immediate_legacy
    if immediate and _has_hold_movements(original):
        raise RefundError('原即时礼物退款或冻结流水待核对', code='REFUND_LEDGER_INCOMPLETE')
    paid = _original_amount(original)
    original_prior = convert_coin_units(sum(row.refund.amount for row in proof.recoveries), LEGACY_COIN_UNITS, original_units)
    prior = convert_coin_units(original_prior, original_units, COIN_HUNDREDTHS)
    remaining = paid - prior
    amount = parse_refund_amount(requested, remaining)
    if legacy and amount != remaining:
        raise RefundError('跨单位旧礼物目前须按原凭证退清余款', code='REFUND_INVALID_AMOUNT')
    if not amount or (amount < remaining and amount % COIN_HUNDREDTHS):
        raise RefundError('礼物部分退款须按整数店币，最后全退补齐原付款', code='REFUND_INVALID_AMOUNT')
    # Keep the existing refund lock order: owner wallet, profile, provider
    # wallet, store wallet and then the original income hold.
    credits = [proof.income] + ([proof.shop] if proof.shop else [])
    original_amount = convert_coin_units(amount, COIN_HUNDREDTHS, original_units)
    original_deltas = _credit_deltas([*credits, *proof.referral], original_prior, original_amount)
    deltas = {key: convert_coin_units(delta, original_units, COIN_HUNDREDTHS) for key, delta in original_deltas.items()}
    referral_funding = None
    referral_amount = sum(original_deltas[row.pk] for row in proof.referral)
    if referral_amount:
        from .referral_refund_funding import checked_allocation
        as_of = (original.refund_records.values_list('created_at', flat=True).get(pk=draft_refund_id)
                 if draft_refund_id else timezone.now())
        try:
            referral_funding = checked_allocation(original, refund_amount=original_amount,
                referral_amount=referral_amount, lock=lock, read_only=not lock, as_of=as_of)
        except ValidationError as exc:
            raise RefundError('已发推荐佣金的门店到账补资待核对',
                              code='REFUND_REFERRAL_STORE_FUNDING_REQUIRED') from exc
    elif immediate and original.referral_refund_funding.filter(refund__isnull=True, release__isnull=True).exists():
        raise RefundError('旧礼物已有未核对的推荐佣金补资', code='REFUND_REFERRAL_STORE_FUNDING_REQUIRED')
    wallet_ids = [proof.payment.wallet_id, *[entry.wallet_id for entry in credits]]
    system_wallet = Wallet.objects.filter(user__username=settings.PLATFORM_SYSTEM_USERNAME, account__isnull=True)
    rounding = amount_in_hundredths(original_deltas[proof.income.pk]) if immediate else 0
    store_id = proof.shop.wallet_id if proof.shop else None
    if rounding and store_id is None:
        store_id = system_wallet.values_list('pk', flat=True).first()
    rounding_store_id = store_id if rounding else None
    if rounding and not rounding_store_id:
        raise RefundError('门店取整差额钱包待核对', code='REFUND_LEDGER_INCOMPLETE')
    if rounding_store_id and not proof.shop:
        wallet_ids.append(rounding_store_id)
    if len(set(wallet_ids)) != len(wallet_ids):
        raise RefundError('原礼物收付款钱包归属待核对', code='REFUND_LEDGER_INCOMPLETE')
    wallets = {}
    profile = None
    cash_enabled = immediate and deposit_enabled()
    queryset = Wallet.objects.select_for_update() if lock else Wallet.objects.all()
    for key in wallet_ids:
        if key == proof.income.wallet_id and (lock or cash_enabled):
            profiles = EscortProfile.objects.select_for_update() if lock else EscortProfile.objects.all()
            profile = profiles.filter(account_id=original.provider_account_id, user_id=original.provider_id).first()
            if not profile:
                raise RefundError('收礼陪玩资料归属待核对', code='REFUND_LEDGER_INCOMPLETE')
        wallets[key] = queryset.get(pk=key)
    if any(row.coin_units_per_coin != COIN_HUNDREDTHS or (immediate and not row.is_active) for row in wallets.values()):
        raise RefundError('原礼物收付款钱包单位待核对', code='REFUND_LEDGER_INCOMPLETE')
    cutover = None
    if legacy:
        from engagement.models import PointFundingLot

        buyer = wallets[proof.payment.wallet_id]
        accounts = ClubAccount.objects.select_for_update() if lock else ClubAccount.objects.all()
        if (not buyer.is_active or not accounts.filter(pk=original.customer_account_id,
                account_type=ClubAccount.AccountType.BOSS, business_cycle=original.business_cycle,
                is_active=True, license_membership_active=True).exists()):
            raise RefundError('原送礼老板的业务周期待核对', code='REFUND_LEDGER_INCOMPLETE')
        sources = (list(original.point_allocations.order_by('lot_id').select_for_update().select_related('lot'))
                   if lock else proof.sources)
        source_evidence = gift_source_evidence(sources)
        lots = PointFundingLot.objects.filter(account_id=original.customer_account_id, remaining__gt=0)
        if (source_evidence != gift_source_evidence(proof.sources)
                or any(row.lot.coin_units_per_coin != COIN_HUNDREDTHS for row in sources)
                or lots.exclude(coin_units_per_coin=COIN_HUNDREDTHS).exists()
                or (lots.aggregate(total=Sum('remaining'))['total'] or 0) != buyer.balance):
            raise RefundError('原礼物本金分配或当前批次余额待核对', code='REFUND_LEDGER_INCOMPLETE')
        case = _open_case(original, proof.payment, lock=lock)
        if immediate and not case:
            raise RefundError('原即时礼物须从及时开启的售后办理', code='REFUND_CASE_REQUIRED')
        if lock and gift_case_id != (case.pk if case else None):
            raise RefundError('请从该礼物的原售后工单办理退款', code='REFUND_CASE_REQUIRED')
        cutover = {'original_coin_units_per_coin': LEGACY_COIN_UNITS, 'sources': source_evidence,
                   'case': [case.pk, case.created_at.isoformat(), case.client_request_id] if case else None}
        if referral_funding:
            cutover['referral_funding'] = _referral_facts(referral_funding, proof.referral)
        if proof.recoveries:
            _check_remainder_case(proof.recoveries, case)
            cutover['prior'] = _prior_facts(proof.recoveries, proof.referral)
            if not case:
                cutover['direct'] = True
    recipient_cycle = gift_recipient_cycle(original)
    if not recipient_cycle or not ClubAccount.objects.filter(pk=original.provider_account_id,
            account_type=ClubAccount.AccountType.PROVIDER, license_membership_active=True, business_cycle=recipient_cycle).exists():
        raise RefundError('收礼陪玩业务周期待核对', code='REFUND_INCOME_CYCLE_REVIEW')
    holds = IncomeHold.objects.filter(income_transaction=proof.income).select_related('freeze_transaction', 'income_transaction')
    hold = (holds.select_for_update() if lock else holds).first()
    hours = max(original.gift_aftersale_hours or 0, original.gift_freeze_hours or 0)
    provider_wallet = wallets[proof.income.wallet_id]
    if not immediate and (not hold or not hours or hold.wallet_id != provider_wallet.pk or hold.amount != proof.income.amount
            or (legacy and (hold.deposit_amount or hold.initial_deposit_debit_id or hold.initial_deposit_credit_id))
            or hold.account_business_cycle != original.gift_provider_business_cycle
            or hold.recovered_amount != proof.income.amount - proof.provider_net
            or (hold.cancelled_at and proof.provider_net) or hold.released_at or hold.release_transaction_id
            or hold.release_at != original.completed_at + timedelta(hours=hours)
            or provider_wallet.frozen_amount < convert_coin_units(hold.amount - hold.recovered_amount,
                                                                  proof.income.coin_units_per_coin, COIN_HUNDREDTHS)
            or not valid_freeze_transaction(hold)
            or not _freeze_receipt(original, proof, hold)):
        raise RefundError('须核对本笔礼物剩余冻结的原凭证', code='REFUND_LEDGER_INCOMPLETE')
    try:
        clock = sample(fresh=lock)
        if hold:
            _require_freeze_clock(hold, clock)
    except SettlementClockError as exc:
        raise RefundError(str(exc), code='REFUND_LEDGER_INCOMPLETE') from exc

    cash_amount = 0
    cash_shortfall = deltas[proof.income.pk] + rounding - provider_wallet.balance
    if cash_enabled and cash_shortfall > 0 and profile.deposit_mode == 'CASH' and profile.deposit_paid_hundredths:
        from wallet.cash_deposits import verify_cash_deposit_balance

        if store_id is None:
            store = queryset.filter(pk=system_wallet.values('pk')[:1]).first()
            if not store:
                raise RefundError('门店押金钱包待核对', code='REFUND_DEPOSIT_SOURCE_REVIEW')
            store_id = store.pk
            wallets[store_id] = store
        store = wallets[store_id]
        if profile.deposit_business_cycle != recipient_cycle:
            raise RefundError('礼物退款押金账号周期待核对', code='REFUND_DEPOSIT_CYCLE_REVIEW')
        try:
            if (store.account_id or not store.user_id or store.user.username != settings.PLATFORM_SYSTEM_USERNAME
                    or not store.is_active or store.coin_units_per_coin != COIN_HUNDREDTHS):
                raise ValueError('门店押金钱包待核对')
            pool = deposit_pool_balance(store)
            if pool < profile.deposit_paid_hundredths or store.balance < pool:
                raise ValueError('门店押金池余额待核对')
            verify_cash_deposit_balance(profile, provider_wallet, store, now=clock.at)
        except ValueError as exc:
            raise RefundError(str(exc), code='REFUND_DEPOSIT_SOURCE_REVIEW') from exc
        cash_amount = min(cash_shortfall, profile.deposit_paid_hundredths)
        cutover[CASH_DEPOSIT] = {'amount': cash_amount, 'coin_units_per_coin': COIN_HUNDREDTHS,
            'profile_id': profile.pk, 'business_cycle': recipient_cycle,
            'provider_wallet_id': provider_wallet.pk, 'store_wallet_id': store_id}
    if rounding_store_id:
        rounding_wallet = wallets[rounding_store_id]
        shop_recovery = deltas[proof.shop.pk] if proof.shop else 0
        if (rounding_wallet.account_id is not None or not rounding_wallet.user_id
                or rounding_wallet.user.username != settings.PLATFORM_SYSTEM_USERNAME
                or rounding_wallet.balance - cash_amount - shop_recovery + rounding > coin_amount_limit(COIN_HUNDREDTHS)):
            raise RefundError('门店取整差额钱包待核对', code='REFUND_LEDGER_INCOMPLETE')
        cutover[ROUNDING] = {'amount': rounding, 'coin_units_per_coin': COIN_HUNDREDTHS,
                           'provider_wallet_id': proof.income.wallet_id, 'store_wallet_id': rounding_store_id}
    deposit_pool = max(0, deposit_pool_balance(wallets[proof.shop.wallet_id])) if proof.shop else 0
    recoveries = []
    shortfalls = []
    for credit in credits:
        due = deltas[credit.pk]
        if not due:
            continue
        wallet = wallets[credit.wallet_id]
        provider_credit = credit.pk == proof.income.pk
        held = due if provider_credit and hold else 0
        protected = deposit_pool if credit.pk != proof.income.pk else 0
        deposit = cash_amount if provider_credit else 0
        required = due - held + (rounding if provider_credit else 0) - deposit
        available = max(0, wallet.balance - protected)
        item = {'wallet_id': wallet.pk, 'account_id': wallet.account_id, 'role': 'PROVIDER' if provider_credit else 'PLATFORM',
                'income_amount': due, 'held_amount': held, 'deposit_amount': deposit,
                'available_required': required, 'available_balance': available, 'protected_deposit_amount': protected,
                'shortfall': max(0, required - available), 'original_transaction_ids': [credit.pk],
                'source_safe': True, 'explanation': ''}
        if provider_credit and rounding:
            item['rounding_to_store_amount'] = rounding
        recoveries.append(item)
        if item['shortfall']:
            shortfalls.append({'wallet_id': wallet.pk, 'account_id': wallet.account_id, 'required': required,
                               'available': available, 'shortfall': item['shortfall']})
    if wallets[proof.payment.wallet_id].balance + amount > coin_amount_limit(COIN_HUNDREDTHS):
        raise RefundError('退款后老板钱包超过余额范围', code='REFUND_LEDGER_INCOMPLETE')
    eligible = refund_within_aftersale_window(original, now=clock.at) and not shortfalls
    facts = {'store': current_store().slug, 'order': original.pk, 'amount': amount, 'units': COIN_HUNDREDTHS,
             'buyer': (original.customer_account_id, original.business_cycle),
             'recipient': (original.provider_account_id, recipient_cycle),
             'terms': (original.unit_price_snapshot, original.game_rounds, original.commission_rate,
                       original.completed_at, original.gift_aftersale_hours, original.gift_freeze_hours),
             'payment': proof.payment.pk, 'credits': [(entry.pk, entry.amount) for entry in credits],
             'wallets': [(item.pk, item.balance, item.frozen_amount) for item in wallets.values()],
             'hold': (hold.pk, hold.freeze_transaction_id, hold.amount, hold.release_at) if hold else None,
             'recoveries': recoveries}
    if prior or amount != paid:
        facts['prior'] = [(item.refund.pk, item.refund.customer_transaction_id, item.provider_amount, item.shop_amount)
                          for item in proof.recoveries]
    if cutover:
        facts[GIFT_REFUND_CUTOVER] = cutover
    if cash_amount:
        facts['deposit_paid_hundredths'] = profile.deposit_paid_hundredths
    fingerprint = digest(facts, compact=False, stringify_unknown=True)
    signed = {'order_id': order.pk, 'store': current_store().slug, 'coin_units_per_coin': COIN_HUNDREDTHS,
              'refund_amount': amount, 'fingerprint': fingerprint}
    funded_amount = convert_coin_units(referral_amount, original_units, COIN_HUNDREDTHS)
    public = {'order_id': order.pk, 'coin_units_per_coin': COIN_HUNDREDTHS, 'is_settled': True, 'eligible': eligible,
              'original_amount': paid, 'refunded_amount': prior, 'remaining_amount': remaining, 'refund_amount': amount,
              'remaining_after_refund': remaining - amount, 'full_refund': amount == remaining,
              'recovery_total': amount - funded_amount, 'referral_store_funding': funded_amount,
              'recoveries': recoveries, 'shortfalls': shortfalls,
              'gift_wallet_refund': {'full_refund_only': legacy,
                                     'aftersale_id': cutover['case'][0] if cutover and cutover['case'] else None},
              'plan_token': signing.dumps(signed, salt=PLAN_SALT, compress=True)}
    if rounding:
        public['rounding_to_store_amount'] = rounding
    held = deltas[proof.income.pk]
    return public, {'wallets': wallets, 'credits': credits, 'deltas': deltas,
                    'hold_freezes': [(hold, hold.freeze_transaction, held)] if hold and held else [], 'deposit_pairs': [],
                    'referral_funding': referral_funding, 'fingerprint': fingerprint, 'signed': signed,
                    'gift_cutover': cutover, 'gift_cash_profile': profile if cash_amount else None}


def _legacy_refund_closed_at(order, refund, cutoff, *, earliest, full, cutover):
    from django.urls import reverse
    from django.utils import timezone
    from django.utils.dateparse import parse_datetime
    from .case_wallet_refund import MARKER, audits_for

    marker = refund.benefit_effects.get(MARKER)
    if MARKER not in refund.benefit_effects:
        if (refund.created_at < cutoff and (cutover is None or cutover['case'] is None)
                and not audits_for(refund).exists()):
            return refund.customer_transaction.created_at
        return None
    if not isinstance(marker, dict):
        return None
    identity = [marker.get('case_id'), marker.get('case_opened_at'), marker.get('case_request_id')]
    resolved_at = marker.get('case_resolved_at')
    if (type(identity[0]) is not int or identity[0] <= 0
            or not all(isinstance(value, str) for value in (*identity[1:], resolved_at))
            or type(marker.get('operator_cycle')) is not int or marker['operator_cycle'] <= 0
            or not isinstance(marker.get('request_fingerprint'), str) or not marker['request_fingerprint']
            or 'original_sources' not in marker or marker['original_sources'] is not None
            or not refund.operator_account_id
            or (cutover is not None and cutover['case'] != identity)
            or (marker.get('order_id'), marker.get('refund_id'), marker.get('client_request_id'),
                marker.get('credit_id'), marker.get('credit_units')) != (order.pk, refund.pk, refund.client_request_id,
                    refund.customer_transaction_id, refund.customer_transaction.coin_units_per_coin)):
        return None
    try:
        opened, closed = (parse_datetime(value) for value in (identity[1], resolved_at))
    except ValueError:
        return None
    if (not opened or not closed or timezone.is_naive(opened) or timezone.is_naive(closed)
            or not earliest <= opened < cutoff
            or not opened <= refund.created_at <= refund.customer_transaction.created_at <= closed):
        return None
    case = order.aftersales.filter(pk=identity[0], account_id=order.customer_account_id, addon_payment__isnull=True).first()
    if not case or not isinstance(case.history, list) or any(not isinstance(row, dict) for row in case.history):
        return None
    if full and (case.status != 'REFUNDED' or case.created_at != opened or case.resolved_at != closed
                 or case.client_request_id != identity[2] or case.operator_id != refund.operator_account_id
                 or case.resolution != refund.reason or case.affected_provider_account_ids or case.affected_segment_ids):
        return None
    episode = [row for row in case.history if row.get('created_at') == identity[1]
               and row.get('client_request_id') == identity[2]]
    if len(episode) != 2 or any(any(row.get(key) for key in ('addon_payment_id', 'affected_provider_account_ids',
                                                           'affected_segment_ids')) for row in episode):
        return None
    before, after = episode
    if (before.get('status') != 'OPEN' or before.get('resolved_at') or before.get('reason') != after.get('reason')
            or after.get('status') != ('REFUNDED' if full else 'PARTIALLY_REFUNDED')
            or after.get('resolved_at') != resolved_at or after.get('operator_id') != refund.operator_account_id
            or after.get('resolution') != refund.reason):
        return None
    audit_path = reverse('aftersale-refund', kwargs={'pk': case.pk})
    audits = list(audits_for(refund).values_list('operator_id', 'operator_account_id', 'path', 'method',
                                              'status_code', 'request_body')[:2])
    if audits == [(refund.operator_id, refund.operator_account_id, audit_path, 'POST', 200, marker)]:
        return closed
    return None


def verify_refunds(order, refunds):
    from .case_wallet_refund import MARKER
    from .direct_gift_refund import RECEIPT, legacy_admin_evidence, verify_remainder

    source_units = gift_wallet_units(order)
    legacy = source_units == LEGACY_COIN_UNITS
    proof = precise_gift_posting(order, posted_refunds=refunds, allow_legacy=legacy)
    if not proof:
        return None
    immediate = proof.immediate_legacy
    hold = IncomeHold.objects.filter(income_transaction=proof.income).select_related(
        'freeze_transaction', 'income_transaction', 'release_transaction').first()
    hours = max(order.gift_aftersale_hours or 0, order.gift_freeze_hours or 0)
    if not immediate and (not hold or hold.wallet_id != proof.income.wallet_id or hold.amount != proof.income.amount
            or (legacy and (hold.deposit_amount or hold.initial_deposit_debit_id or hold.initial_deposit_credit_id))
            or hold.account_business_cycle != order.gift_provider_business_cycle or not hours
            or hold.release_at != order.completed_at + timedelta(hours=hours) or not valid_freeze_transaction(hold)):
        return None
    credits = [proof.income] + ([proof.shop] if proof.shop else [])
    all_credits = [*credits, *proof.referral]
    original_ids = [entry.pk for entry in all_credits]
    freeze_receipt = None
    funding_by_refund = {}
    if immediate:
        from .referral_refund_funding import verify_referral_history
        if _has_hold_movements(order, deposit=proof.deposit):
            return None
        try:
            funding_by_refund = verify_referral_history(order, all_credits, proof.referral, refunds, read_only=True)
        except ValidationError:
            return None
    else:
        if list(order.transactions.filter(tx_type=Transaction.TxType.EARNINGS_FREEZE, reversal_of__isnull=True,
                                          status=Transaction.Status.SUCCESS).values_list('pk', flat=True)) != [hold.freeze_transaction_id]:
            return None
        freeze_receipt = _freeze_receipt(order, proof, hold)
        if not freeze_receipt:
            return None
        original_ids.append(hold.freeze_transaction_id)
    accounted_reversals = set()
    prior = provider_total = 0
    reports = []
    exhausted = None
    previous = max(row.created_at for row in [proof.payment, *all_credits]) if immediate else max(
        proof.payment.created_at, hold.freeze_transaction.created_at)
    earliest_opening = proof.payment.created_at
    from engagement.confirmation import aftersale_deadline
    cutoff = aftersale_deadline(order) if legacy else None
    paid = -proof.payment.amount
    for refund in refunds:
        effects, payment = refund.benefit_effects, refund.customer_transaction
        amount = convert_coin_units(refund.amount, LEGACY_COIN_UNITS, source_units)
        units = payment.coin_units_per_coin if payment else None
        historical = legacy and units == LEGACY_COIN_UNITS
        full = prior + amount == paid
        direct_evidence = None
        funding = funding_by_refund.get(refund.pk)
        recovered_amount = refund.amount - (funding.amount if funding else 0)
        if (refund.order_id != order.pk or not refund.plan_fingerprint or refund.recovered_amount != recovered_amount
                or refund.recovered_coin_units_per_coin != LEGACY_COIN_UNITS
                or not 0 < amount <= paid - prior
                or (not legacy and not full and amount % COIN_HUNDREDTHS)
                or not isinstance(effects, dict) or (not historical and units != COIN_HUNDREDTHS)
                or effects.get('wallet_coin_units_per_coin', LEGACY_COIN_UNITS) != units
                or not payment or payment.order_id != order.pk or payment.wallet_id != proof.payment.wallet_id
                or payment.tx_type != Transaction.TxType.REFUND or payment.status != Transaction.Status.SUCCESS
                or payment.amount != convert_coin_units(amount, source_units, units)
                or payment.balance_before + payment.amount != payment.balance_after
                or payment.reversal_of_id or payment.reversals.exists()
                or not previous <= refund.created_at <= payment.created_at
                or (payment.operator_account_id, payment.operator_id) != (refund.operator_account_id, refund.operator_id)):
            return None
        if legacy:
            cutover = effects.get(GIFT_REFUND_CUTOVER)
            if (not cutoff or refund.negotiated_allocation or (refund.client_request_id
                    and refund.request_fingerprint != request_fingerprint(refund.amount, refund.reason))
                    or (historical and GIFT_REFUND_CUTOVER in effects)
                    or (not historical and (not full or not isinstance(cutover, dict)
                        or cutover.get('original_coin_units_per_coin') != LEGACY_COIN_UNITS or 'case' not in cutover
                        or cutover.get('sources') != gift_source_evidence(proof.sources)
                        or (immediate and (cutover['case'] is None
                            or ('referral_funding' in cutover) != bool(funding)
                            or (funding and cutover['referral_funding'] != _referral_facts(funding, proof.referral))))
                        or (not immediate and any(key in cutover for key in ('referral_funding', ROUNDING, CASH_DEPOSIT)))
                        or cutover.get('prior', []) != _prior_facts(reports, proof.referral)))):
                return None
            if historical and MARKER not in effects:
                direct_evidence = legacy_admin_evidence(order, refund, full=full)
                if direct_evidence is None:
                    return None
            if not historical:
                direct = bool(reports and cutover['case'] is None)
                if (direct != (cutover.get('direct') is True)
                        or (direct and (any(not row.direct_evidence for row in reports) or not verify_remainder(order, refund)))
                        or (not direct and RECEIPT in effects)):
                    return None
            if refund.created_at < earliest_opening:
                return None
            earliest_opening = _legacy_refund_closed_at(
                order, refund, cutoff, earliest=earliest_opening, full=full, cutover=cutover)
            if earliest_opening is None:
                return None
        deltas = _credit_deltas(all_credits, prior, amount)
        provider, shop = deltas[proof.income.pk], deltas[proof.shop.pk] if proof.shop else 0
        rounding = proof.rounding if proof.rounding and proof.rounding.refund_id == refund.pk else None
        deposit = proof.deposit if proof.deposit and proof.deposit.deficit.refund_id == refund.pk else None
        rounding_amount = rounding.credit.amount if rounding else 0
        if immediate and not historical and rounding_amount != amount_in_hundredths(provider):
            return None
        expected = {}
        if provider:
            expected[proof.income.pk] = (proof.income, -provider, 'INCOME')
            if hold:
                expected[hold.freeze_transaction_id] = (hold.freeze_transaction, provider, 'HOLD')
        if shop:
            expected[proof.shop.pk] = (proof.shop, -shop, 'COMMISSION')
        lines = list(refund.recovery_lines.select_related('reversal_transaction'))
        if len(lines) != len(expected) or set(expected) != {line.original_transaction_id for line in lines}:
            return None
        for line in lines:
            original, delta, source = expected[line.original_transaction_id]
            delta = convert_coin_units(delta, source_units, units)
            tx = line.reversal_transaction
            if (line.amount != delta or line.source != source or line.wallet_id != original.wallet_id
                    or tx.order_id != order.pk or tx.wallet_id != original.wallet_id
                    or tx.reversal_of_id != original.pk or tx.tx_type != original.tx_type
                    or tx.status != Transaction.Status.SUCCESS or tx.coin_units_per_coin != units
                    or tx.amount != delta or tx.balance_before + tx.amount != tx.balance_after
                    or not refund.created_at <= tx.created_at <= payment.created_at
                    or (tx.operator_account_id, tx.operator_id) != (refund.operator_account_id, refund.operator_id)
                    or tx.reversals.exists() or tx.pk in accounted_reversals):
                return None
            accounted_reversals.add(tx.pk)
        if rounding or deposit:
            recovered = {line.original_transaction_id: line.reversal_transaction for line in lines}
            provider_reversal = recovered[proof.income.pk]
            store_reversal = recovered.get(proof.shop.pk) if proof.shop else None
        if rounding:
            debit, credit = rounding.debit, rounding.credit
            if (provider_reversal.balance_after != debit.balance_before
                    or (store_reversal and store_reversal.balance_after != credit.balance_before)
                    or any(tx.pk >= debit.pk or tx.created_at > debit.created_at for tx in recovered.values())):
                return None
        if deposit:
            final_debit = rounding.debit if rounding else provider_reversal
            first_store_entry = store_reversal or (rounding.credit if rounding else None)
            if (deposit.credit.wallet_id != provider_reversal.wallet_id
                    or deposit.credit.balance_after != provider_reversal.balance_before
                    or deposit.credit.balance_after != -provider_reversal.amount + rounding_amount
                    or final_debit.balance_after
                    or any(tx.pk <= deposit.credit.pk or tx.created_at < deposit.credit.created_at for tx in recovered.values())
                    or (first_store_entry and (deposit.store_debit.wallet_id != first_store_entry.wallet_id
                        or deposit.store_debit.balance_after != first_store_entry.balance_before))):
                return None
        prior += amount
        provider_total += provider
        if hold and provider and provider_total == hold.amount:
            exhausted = refund
        reports.append(GiftRecovery(refund, provider, shop, direct_evidence, funding))
        previous = payment.created_at
    if set(Transaction.objects.filter(reversal_of_id__in=original_ids).values_list('pk', flat=True)) != accounted_reversals:
        return None
    if immediate:
        return replace(proof, recoveries=tuple(reports))
    if (provider_total != hold.recovered_amount
            or (hold.cancelled_by_refund_id, bool(hold.cancelled_at)) != (exhausted.pk if exhausted else None, bool(exhausted))
            or (exhausted and not exhausted.created_at <= hold.cancelled_at <= exhausted.customer_transaction.created_at)):
        return None
    releases = list(order.transactions.filter(tx_type=Transaction.TxType.EARNINGS_RELEASE,
                                               status=Transaction.Status.SUCCESS).values_list('pk', flat=True))
    deposits = set(order.transactions.filter(status=Transaction.Status.SUCCESS, tx_type__in=(
        Transaction.TxType.DEPOSIT, Transaction.TxType.DEPOSIT_INCOME)).values_list('pk', flat=True))
    release_receipt = receipt(order, 'HOLD', hold.pk, 'RELEASE')
    if hold.released_at:
        release_tx = hold.release_transaction
        if (exhausted or releases != [hold.release_transaction_id] or not valid_release_transaction(hold)
                or not release_receipt or not valid_evidence(release_receipt.clock_evidence, release_receipt.observed_at)
                or release_receipt.clock_evidence['database_identity'] != freeze_receipt.clock_evidence['database_identity']
                or release_receipt.deadline_at != hold.release_at or release_receipt.observed_at != hold.released_at
                or release_tx.coin_units_per_coin < source_units or hold.released_at < hold.release_at
                or (legacy and not earliest_opening <= hold.released_at <= release_tx.created_at <= release_receipt.created_at)
                or (not legacy and release_tx.created_at != hold.released_at)
                or release_tx.created_at < previous):
            return None
        from wallet.refund_deposit import verify_gift_release_repayment

        try:
            if deposits != verify_gift_release_repayment(hold):
                return None
        except ValueError:
            return None
    elif hold.release_transaction_id or releases or release_receipt or deposits:
        return None
    return replace(proof, recoveries=tuple(reports))


def posted_gift_refund(order, refund):
    proof = precise_gift_history(order)
    if proof and any(row.refund.pk == refund.pk for row in proof.recoveries):
        return proof
    return None
