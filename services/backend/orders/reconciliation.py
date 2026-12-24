"""Store-local, read-only order evidence. All monetary output is in hundredths of a coin."""
from collections import Counter

from django.conf import settings
from django.db import transaction
from rest_framework.exceptions import ValidationError

from common.canonical_json import digest
from engagement.funding_wallet import validate_order_funding_sources
from stores.context import current_store
from wallet.models import IdempotencyKey
from wallet.store_card_payment import verified_original_card_payment

from .addon_payment_models import OrderAddonPayment
from .models import Order, OrderParticipationSegment
from .order_funds import OrderFunds
from .payment_calculation import Policy
from .payment_compare import Checks, compare_payment, money
from .payment_policy import frozen_policy
from .platform_service_fee import fee_hundredths
from .platform_service_fee_refunds import fee_after_refunds
from .settlement import SettlementError, compute_provider_income


def total(values):
    rows = list(values)
    return None if None in rows else sum(rows)


def _sources(key, allocations, units, paid, returned, checks, wallet_id):
    rows = []
    for row in allocations:
        allocation = getattr(row, 'allocation', row)
        rows.append(dict(id=row.pk, lot=allocation.lot_id, kind=row.kind,
                         amount=money(row.amount, units), returned=money(row.refunded_amount, units)))
        if row.kind == 'COMPENSATION':
            from wallet.adjustment_receipts import compensation_credit
            from .compensation import verified_award
            try:
                award = verified_award(allocation.lot, wallet_id)
            except ValidationError:
                checks.compare(key + '.compensation.pair', True, False)
                award = None
            credit = award.compensation_credit if award else compensation_credit(allocation.lot, wallet_id)
            if award:
                rows[-1].update(collection=award.adjustment_id, responsible_account=award.provider_account_id,
                                original_order=award.case.order_id, approval=award.pk)
            rows[-1]['adjustment'] = credit.pk if credit else None
            if credit:
                amount = money(credit.amount, credit.coin_units_per_coin)
                allocated = rows[-1]['amount']
                checks.compare(key + '.compensation.amount', True,
                               allocated <= amount if amount is not None and allocated is not None else None)
            else:
                checks.unknown.append(key + '.compensation.credit')
            if not award and row.amount != row.refunded_amount:
                checks.unknown.append(key + '.compensation.collection')
    checks.compare(f'{key}.allocated', paid, total(r['amount'] for r in rows) if rows else None)
    checks.compare(f'{key}.restored', returned, total(r['returned'] for r in rows) if rows else None)
    return rows


def _posting(tx, checks):
    from .referral_evidence import REFERRAL_REMARK_PREFIXES
    key = f'tx.{tx.pk}'
    checks.compare(key + '.status', 'SUCCESS', tx.status)
    checks.compare(key + '.balance', money(tx.balance_before + tx.amount, tx.coin_units_per_coin),
                   money(tx.balance_after, tx.coin_units_per_coin))
    amount = money(tx.amount, tx.coin_units_per_coin)
    if amount is None:
        checks.unknown.append(key + '.units')
    return dict(id=tx.pk, wallet=tx.wallet_id, account=tx.wallet.account_id, kind=tx.tx_type,
                referral=tx.remark.startswith(REFERRAL_REMARK_PREFIXES), amount=amount, source_units=tx.coin_units_per_coin, reversal_of=tx.reversal_of_id, at=tx.created_at, status=tx.status)


def _refunds(funds, ledger, checks, rules, card, pending_shop):
    order = funds.order
    refunds, linked, reversed_amounts = [], [], Counter()
    for refund in funds.refunds:
        key = f'refund.{refund.pk}'
        amount = money(refund.amount)
        point_return = getattr(refund, 'points_refund', None)
        credit_id = point_return.coin_transaction_id if point_return else refund.customer_transaction_id
        credit = ledger.get(credit_id)
        if point_return:
            amount = money(point_return.coin_units)
            checks.compare(key + '.redemption', order.pk, point_return.redemption.order_id)
            if point_return.points_hundredths and not point_return.points_ledger_id:
                checks.unknown.append(key + '.points_ledger')
        returned = getattr(refund, 'store_card_return', None)
        if card:
            checks.compare(key + '.card', card.pk, returned.payment_id if returned else None)
            actual = returned.returned_hundredths if returned else None
            if returned:
                checks.compare(key + '.principal', returned.principal_before_hundredths + actual,
                               returned.principal_after_hundredths)
        else:
            actual = credit['amount'] if credit else 0 if point_return and not amount and not credit_id else None
            if credit:
                linked.append(credit['id'])
                checks.compare(key + '.owner', order.customer_account_id, credit['account'])
                checks.compare(key + '.type', 'REFUND', credit['kind'])
        checks.compare(key + '.credit', amount, actual)
        lines = []
        for line in refund.recovery_lines.all():
            original = ledger.get(line.original_transaction_id)
            debit = ledger.get(line.reversal_transaction_id)
            path = f'{key}.line.{line.pk}'
            if not original or not debit:
                checks.unknown.append(path)
                continue
            linked.append(debit['id'])
            checks.compare(path + '.original', original['id'], debit['reversal_of'])
            checks.compare(path + '.wallet', [line.wallet_id] * 2, [original['wallet'], debit['wallet']])
            checks.compare(path + '.kind', original['kind'], debit['kind'])
            checks.compare(path + '.amount', money(line.amount, debit['source_units']), debit['amount'])
            if debit['amount'] is not None and original['amount'] is not None:
                checks.compare(path + '.direction', True, original['amount'] * debit['amount'] < 0)
                reversed_amounts[original['id']] += abs(debit['amount'])
            lines.append(dict(debit, source=line.source))
        if refund.approved_recovery_id:
            row = funds.adjustments.get(refund.approved_recovery_id) or refund.approved_recovery
            checks.compare(key + '.approval', [order.pk, order.provider_account_id, refund.client_request_id,
                                               'APPROVED', amount],
                           [row.case.order_id, row.provider_account_id, row.refund_request_id,
                            row.status, row.refund_amount_hundredths or row.amount_hundredths])
            if row.adjustment_id:
                lines.append(dict(id=row.adjustment_id, source='LIABILITY', account=row.provider_account_id,
                                  amount=money(row.adjustment.amount, row.adjustment.coin_units_per_coin)))
            else:
                checks.unknown.append(key + '.debit')
        recoveries = [r for r in lines if r['source'] in ('INCOME', 'COMMISSION', 'LIABILITY')]
        recovered = total(-r['amount'] if r['amount'] is not None else None for r in recoveries)
        if len(recoveries) != len(lines) or refund.negotiated_allocation:
            checks.unknown.append(key + '.adjustments')
            rules.unknown.append(key + '.responsibility')
        elif lines:
            checks.compare(key + '.recovered', money(refund.recovered_amount, refund.recovered_coin_units_per_coin),
                           recovered)
            checks.compare(key + '.funded', amount, recovered)
            if order.required_provider_count == 1 and not card:
                expected = row.amount_hundredths if refund.approved_recovery_id else amount
                rules.compare(key + '.provider_responsibility', expected,
                              total(-r['amount'] if r['amount'] is not None else None
                                    for r in lines if r['account'] == order.provider_account_id))
        elif refund.recovered_amount or order.settled_at:
            checks.unknown.append(key + '.recovery')
            rules.unknown.append(key + '.responsibility')
        refunds.append(dict(id=refund.pk, at=refund.created_at, amount=amount, credited=actual,
                            credit=credit_id, points_hundredths=point_return.points_hundredths if point_return else None,
                            points_ledger=point_return.points_ledger_id if point_return else None,
                            card_return=returned.pk if returned else None,
                            approved_recovery=refund.approved_recovery_id,
                            reversals=[r['id'] for r in lines if r['source'] != 'LIABILITY']))
    for pk, amount in reversed_amounts.items():
        limit = ledger[pk]['amount']
        if limit is not None and amount > abs(limit):
            checks.compare(f'tx.{pk}.recovery_limit', abs(limit), amount)
    linked.extend(pending_shop)
    checks.compare('refund.links', sorted(t['id'] for t in ledger.values()
                                          if t['kind'] == 'REFUND' or t['reversal_of']), sorted(linked))
    return refunds


def _settlement(funds, ledger, segments, checks, rules):
    order = funds.order
    manifest = getattr(order, 'segment_settlement_manifest', None)
    precise = getattr(order, 'precise_settlement', None)
    points = getattr(order, 'points_settlement', None)
    providers = funds.providers
    rows = []

    def person(account, due, tx_id, segment_ids, version, posted):
        tx = ledger.get(tx_id)
        key = f'settlement.{account}.{version}'
        actual = tx['amount'] if tx else None
        if due or tx_id:
            checks.compare(key + '.income', due, actual)
            if tx:
                checks.compare(key + '.owner', account, tx['account'])
                checks.compare(key + '.type', 'INCOME', tx['kind'])
        if not posted:
            checks.unknown.append(key + '.posted')
        rows.append(dict(account=account, segments=segment_ids, version=version, due=due,
                         income=tx_id, posted_at=posted, actual=actual))

    def ids(account):
        return [s['id'] for s in segments if s['provider_account_id'] == account]

    if manifest:
        kind, version = 'segments', manifest.plan_hash
        plan = manifest.plan if isinstance(manifest.plan, dict) else {}
        checks.compare('manifest.hash', manifest.plan_hash, digest(plan))
        units = 100 if 'native_wallet_transfer' in plan else 10
        by_id = {s['id']: s for s in segments}
        items = plan.get('segments')
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            checks.unknown.append('manifest.plan')
            items = []
        for item in items:
            segment = by_id.get(item.get('segment_id'))
            if not segment:
                checks.unknown.append('manifest.segment')
                continue
            checks.compare(f"segment.{segment['id']}.account", segment['provider_account_id'], item.get('account_id'))
            segment.update(basis=money(item.get('basis'), units), due=money(item.get('income'), units),
                           commission=money(item.get('fee'), units))
        for row in manifest.people.order_by('pk'):
            checks.compare(f'segments.{row.account_id}', ids(row.account_id), sorted(row.segment_ids))
            due = total(by_id.get(pk, {}).get('due') for pk in row.segment_ids)
            checks.compare(f'segments.{row.account_id}.due', due, money(row.amount, units))
            person(row.account_id, money(row.amount, units), row.income_transaction_id,
                   row.segment_ids, row.report_versions, row.settled_at)
    elif points:
        kind, version = 'points', points.pk
        for row in points.persons.select_related('segment__financial_snapshot').order_by('pk'):
            person(row.segment.provider_account_id, money(row.amount), row.income_transaction_id,
                   [row.segment_id], row.pk, row.settled_at)
            snapshot = getattr(row.segment, 'financial_snapshot', None)
            rows[-1]['recorded_base'] = money(snapshot.incoming_basis) if snapshot else None
            if not snapshot:
                checks.unknown.append('provider.basis')
    elif precise:
        kind, version = 'precise', precise.pk
        shares = list(precise.shares.order_by('pk'))
        if (not precise.finalized_at or any(row.version for row in shares)
                or any(r.created_at <= precise.finalized_at for r in funds.refunds)):
            checks.unknown.append('precise.pending_or_adjusted')
            shares = []
        for row in shares:
            if len(segments) == len(shares) == 1:
                segments[0].update(basis=money(row.settlement_base, precise.coin_units_per_coin),
                                   due=money(row.provider_income, precise.coin_units_per_coin))
                checks.compare('precise.account', segments[0]['provider_account_id'], row.provider_account_id)
            person(row.provider_account_id, money(row.provider_income, precise.coin_units_per_coin),
                   row.income_transaction_id, ids(row.provider_account_id), row.version, row.posted_at)
    else:
        kind, version = 'legacy', None
        for row in providers:
            txs = [t['id'] for t in ledger.values() if t['kind'] == 'INCOME' and not t['reversal_of']
                   and not t['referral'] and t['account'] == row.provider_account_id]
            person(row.provider_account_id, money(row.provider_income), txs[0] if len(txs) == 1 else None,
                   ids(row.provider_account_id), None, row.settled_at)
    if segments and not all(s['started_at'] for s in segments):
        checks.unknown.append('segments.start')
    if not segments or not order.completed_at or not order.in_service_at:
        checks.unknown.append('service.evidence')
    if not order.settled_at or not rows:
        checks.unknown.append('settlement.final')
    if segments and rows and order.settled_at:
        checks.compare('segments.coverage', [s['id'] for s in segments],
                       sorted(pk for row in rows for pk in row['segments']))
    gross = total(r['actual'] for r in rows) if rows else None
    if order.settled_at and not order.inviter_commission and rows:
        checks.compare('provider.credits', sorted(r['income'] for r in rows if r['income']),
                       sorted(t['id'] for t in ledger.values() if t['kind'] == 'INCOME' and not t['reversal_of']))
    if len(providers) == len(rows) == order.required_provider_count == 1 and len(segments) <= 1:
        provider = providers[0]
        checks.compare('provider.identity', provider.provider_account_id, rows[0]['account'])
        rows[0].update(commission_type=provider.commission_type, rate_percent=provider.commission_rate,
                       recorded_base=rows[0].get('recorded_base', money(provider.settlement_base)))
        if (provider.commission_type == 'PERCENT' and provider.commission_rate is not None
                and order.original_amount and not order.is_gift_snapshot):
            expected = compute_provider_income(money(order.original_amount), 'PERCENT', provider.commission_rate)
            rules.compare('provider.original_share', expected, gross)
        else:
            rules.unknown.append('provider.terms')
    else:
        rules.unknown.append('provider.split')
    return dict(kind=kind, version=version, people=rows, gross=gross)


def _referral(funds, sources, ledger, settlement, addons, checks, rules):
    from .referral import original, terms
    from .referral_evidence import paid_referral_credits

    order = funds.order
    if not (order.inviter_commission or order.inviter_id or order.inviter_account_id):
        return
    key = 'inviter.net_store_income'
    if not order.settled_at or not sources or funds.refunds or addons or settlement['kind'] in ('segments', 'precise'):
        rules.unknown.append(key)
        return
    try:
        frozen = terms(order, payment=funds.payment)
        if not frozen or settlement['gross'] is None:
            rules.unknown.append(key)
            return
        for kind in ('gift', 'compensation'):
            checks.compare('inviter.' + kind, money(frozen[kind]),
                           total(row['amount'] for row in sources if row['kind'] == kind.upper()))
        if settlement['gross'] % 10:
            rules.unknown.append(key)
            return
        expected = original(order, income=settlement['gross'] // 10)
        rules.compare(key, money(expected), money(order.inviter_commission))
        credits = paid_referral_credits(order, funds.transactions)
        checks.compare('inviter.credits', int(bool(expected)), len(credits))
        checks.compare('inviter.posted', money(expected), total(ledger[row.pk]['amount'] for row in credits))
    except (ValidationError, ValueError, SettlementError):
        checks.compare('inviter.evidence', True, False)


def _fees(funds, payment, card, addons, checks):
    order = funds.order
    result = []
    main_found = False
    addon_debits = {a['debit']['id'] for a in addons}
    by_id = {tx.pk: tx for tx in funds.transactions}
    for fee in order.platform_service_fees.prefetch_related('reversals').order_by('pk'):
        if fee.payment_id in by_id:
            fee.payment = by_id[fee.payment_id]
        try:
            retained, reason = fee_after_refunds(fee, funds=funds)
        except (ValueError, ValidationError):
            retained, reason = None, 'INVALID_EVIDENCE'
        key = f'fee.{fee.pk}'
        if retained is None or reason:
            checks.unknown.append(key + '.evidence')
        if fee.payment_id in addon_debits:
            addon_debits.remove(fee.payment_id)
        elif (card and card.pk == fee.card_payment_id) or (payment and payment == fee.payment_id):
            main_found = True
            checks.compare(key + '.basis', money(order.original_amount), fee.original_coin_hundredths)
        else:
            checks.unknown.append(key + '.payment')
        fields = ('id', 'order_refund_id', 'addon_refund_id', 'refund_transaction_id',
                  'reversed_fee_coin_hundredths', 'retained_fee_coin_hundredths')
        reversals = [{key: getattr(row, key) for key in fields}
                     for row in sorted(fee.reversals.all(), key=lambda row: row.pk)]
        if fee.status == 'ACCRUED':
            try:
                basis = fee.net_original_coin_hundredths
                charge = fee_hundredths(basis, fee.rate_bps) if basis is not None else None
            except ValueError:
                charge = None
            checks.compare(key + '.charge', charge, fee.fee_coin_hundredths)
        result.append(dict(id=fee.pk, status=fee.status, payment=fee.payment_id, card_payment=fee.card_payment_id,
                           addon_settlement=fee.addon_settlement_id, version=fee.policy_version,
                           basis=fee.original_coin_hundredths, rate_bps=fee.rate_bps,
                           charge=fee.fee_coin_hundredths, retained=retained, reversals=reversals))
    if not main_found:
        checks.unknown.append('fee.evidence')
    for pk in sorted(addon_debits):
        checks.unknown.append(f'fee.addon_debit.{pk}')
    return result


def _addons(order, checks):
    result = []
    for payment in OrderAddonPayment.objects.filter(intent__order=order).select_related(
            'intent', 'buyer_transaction__wallet').order_by('pk'):
        key = f'addon.{payment.pk}'
        debit = _posting(payment.buyer_transaction, checks)
        paid = money(payment.intent.amount)
        checks.compare(key + '.debit', -paid, debit['amount'])
        checks.compare(key + '.buyer', payment.intent.buyer_id, debit['account'])
        refunds = []
        for refund in payment.refund_records.select_related('buyer_transaction__wallet').order_by('pk'):
            credit = _posting(refund.buyer_transaction, checks)
            checks.compare(key + '.credit', money(refund.amount), credit['amount'])
            checks.compare(key + '.owner', debit['wallet'], credit['wallet'])
            checks.compare(key + '.type', 'REFUND', credit['kind'])
            credit['refund_id'] = refund.pk
            checks.compare(key + '.order', order.pk, refund.order_id)
            refunds.append(credit)
        returned = total(r['amount'] for r in refunds)
        if returned is not None:
            checks.compare(key + '.limit', True, 0 <= returned <= paid)
        allocations = list(payment.allocations.select_related('lot').order_by('pk'))
        for row in allocations:
            allowed = {'PREPAID', 'GIFT'} if row.lot.kind == 'RECHARGE' else {row.lot.kind}
            checks.compare(f'{key}.lot.{row.pk}.owner', payment.intent.buyer_id, row.lot.account_id)
            checks.compare(f'{key}.lot.{row.pk}.kind', True, row.kind in allowed)
        sources = _sources(key, allocations, payment.coin_units_per_coin,
                           paid, returned, checks, debit['wallet'])
        result.append(dict(id=payment.pk, debit=debit, sources=sources, refunds=refunds))
        checks.unknown.append(key + '.earnings')
    return result


def _adjustments(funds, ledger, checks, refunds):
    """Approved offline adjustments have a separate wallet posting, never an order reversal."""
    from .aftersale_income_adjustment import AdjustmentConflict, verify_adjustment_transaction

    result = []
    used = {r['approved_recovery']: r['id'] for r in refunds if r['approved_recovery']}
    for row in funds.adjustments.values():
        collected = None
        if row.status == 'APPROVED':
            credit = ledger.get(row.original_income_id)
            try:
                verify_adjustment_transaction(row)
                if (not credit or credit['kind'] != 'INCOME' or credit['referral'] or credit['reversal_of']
                        or credit['account'] != row.provider_account_id or not row.platform_reviewer_id):
                    raise ValueError
                collected = row.amount_hundredths
            except (ValueError, AdjustmentConflict):
                checks.compare(f'adjustment.{row.pk}.evidence', True, False)
        if row.refund_request_id and row.status == 'APPROVED' and row.pk not in used:
            checks.unknown.append(f'adjustment.{row.pk}.refund_pending')
        result.append(dict(id=row.pk, case=row.case_id, account=row.provider_account_id, status=row.status,
                           refund=used.get(row.pk), shop_reversal=row.shop_reversal_id,
                           refund_amount=row.refund_amount_hundredths,
                           income=row.original_income_id, debit=row.adjustment_id, collected=collected))
        if row.compensation_customer_id:
            result[-1].update(compensation_credit=row.compensation_credit_id, compensation_lot=row.compensation_lot_id)
    return result


def _points_funding(order, checks):
    from .points_funding_evidence import read_allocations, release_timeline
    # 两次对账都重新读取原件，不能沿用同一事务内的业务快照。
    allocations = read_allocations(order)
    timeline = release_timeline({row.pk for row in allocations})
    result = []
    for row in allocations:
        units = row.coin_units_per_coin
        releases = [dict(id=r.pk, kind=r.kind, source_id=r.source_id, refund=r.refund_id, amount=money(r.amount, units))
                    for r in timeline[row.pk]]
        allocated = money(row.amount, units)
        released = total(item['amount'] for item in releases)
        remaining = allocated - released if allocated is not None and released is not None else None
        checks.compare(f'funding.{row.pk}.remaining', True, remaining >= 0 if remaining is not None else None)
        result.append(dict(allocation=row.pk, receipt=row.receipt_id, allocated=allocated, released=released,
                           remaining=remaining, releases=releases))
    return result


def _read(order, slug, draft):
    checks, rules, summary = Checks(), Checks(), Checks()
    ledger = {}
    funds = OrderFunds(order, checks=checks)
    for tx in funds.transactions:
        ledger[tx.pk] = _posting(tx, checks)
        if tx.tx_type == 'SHOP_INCOME':
            checks.compare(f'tx.{tx.pk}.shop_wallet', True,
                           bool(tx.wallet.user_id and tx.wallet.user.username == settings.PLATFORM_SYSTEM_USERNAME))
    history = list(order.status_logs.order_by('pk').values(
        'id', 'action', 'operator_account_id', 'from_status', 'to_status', 'created_at'))
    if not history:
        checks.unknown.append('order.history')
    card = getattr(order, 'store_card_payment', None)
    pending_shop = set()
    if order.has_wallet_split:
        used = {r.approved_recovery_id for r in funds.refunds}
        pending_shop = {row.shop_reversal_id for row in funds.adjustments.values()
                        if row.status == 'APPROVED' and row.shop_reversal_id and row.pk not in used}
    refunds = _refunds(funds, ledger, checks, rules, card, pending_shop)
    returned = total(r['credited'] for r in refunds)
    debits = [tx for tx in ledger.values() if tx['kind'] == 'PAY']
    paid, payment, sources = None, None, []
    if card:
        try:
            verified_original_card_payment(order)
        except ValueError:
            checks.unknown.append('card.original_evidence')
        paid = card.debited_hundredths
        checks.compare('card.principal', card.principal_before_hundredths - paid, card.principal_after_hundredths)
        checks.compare('card.wallet_debits', 0, len(debits))
        sources.append(dict(card=card.card_id, opening_credit=card.opening_credit_id, payment=card.pk, amount=paid))
        rules.unknown.append('card.terms')
    elif len(debits) == 1:
        debit = debits[0]
        payment = debit['id']
        paid = -debit['amount'] if debit['amount'] is not None else None
        checks.compare('payment.owner', order.customer_account_id, debit['account'])
        if paid is not None:
            checks.compare('payment.direction', True, paid > 0)
        snapshot = getattr(order, 'default_points_snapshot', None)
        if snapshot:
            try:
                allocations = funds.sources
            except ValidationError:
                checks.compare('payment.source_evidence', True, False)
                allocations = snapshot.sources.select_related('allocation').order_by('pk')
            units = snapshot.coin_units_per_coin
            if order.funding_allocations.exists():
                checks.unknown.append('payment.multiple_sources')
        else:
            allocations = list(order.funding_allocations.select_related('lot').order_by('pk'))
            try:
                validate_order_funding_sources(order, allocations)
            except ValidationError:
                checks.compare('payment.source_evidence', True, False)
            units = debit['source_units']
        sources = _sources('payment', allocations, units, paid, returned, checks, debit['wallet'])
    elif debits:
        checks.compare('payment.count', 1, len(debits))
    else:
        checks.unknown.append('payment.debit')
    redemption = getattr(order, 'points_redemption', None)
    if not order.original_amount:
        checks.unknown.append('order.original')
    elif not card:
        expected = order.original_amount - order.boss_discount - order.promo_discount - order.coupon_discount
        checks.compare('quote.deal', money(expected), money(redemption.deal_units if redemption else order.amount))
    checks.compare('payment.amount', money(redemption.paid_units if redemption else order.amount), paid)
    if paid is not None and returned is not None:
        checks.compare('refund.limit', True, 0 <= returned <= paid)
        status = 'REFUNDED' if returned == paid else 'PARTIALLY_REFUNDED' if returned else 'PAID'
        if redemption:
            checks.unknown.append('points.release')
        else:
            checks.compare('payment.status', status, order.payment_status)
    segments = list(OrderParticipationSegment.objects.filter(attribution__order=order).order_by('pk').values(
        'id', 'slot', 'provider_account_id', 'accepted_at', 'started_at', 'released_at',
        'completion_fact__completed_at', 'segment_report__version', 'segment_report__status', 'original_share'))
    for segment in segments:
        segment['original_share'] = money(segment['original_share'])
    reports = list(order.provider_reports.order_by('pk').values('id', 'provider_account_id', 'status'))
    if order.settled_at and order.settlement_mode == 'REPORT_APPROVAL':
        approved = {r['provider_account_id'] for r in reports if r['status'] == 'APPROVED'}
        approved.update(s['provider_account_id'] for s in segments if s['segment_report__status'] == 'APPROVED')
        involved = {s['provider_account_id'] for s in segments} or {order.provider_account_id}
        if not involved.issubset(approved):
            checks.unknown.append('service.approval')
    settlement = _settlement(funds, ledger, segments, checks, rules)
    shop = total(t['amount'] for t in ledger.values() if t['kind'] == 'SHOP_INCOME' and not t['reversal_of'])
    addons = _addons(order, checks)
    if settlement['kind'] == 'points' and not addons and not funds.refunds:
        # 订单字段记录付款时的分配，结算单才包含门店补资后的应得。
        posted = order.points_settlement
        summary.compare('settlement.provider_units', settlement['gross'], money(posted.provider_units))
        summary.compare('settlement.store_units', shop if order.settled_at else None, money(posted.store_units))
        assigned = sum(row.provider_income for row in funds.providers)
        summary.compare('order.provider_income', money(min(assigned, order.amount)), money(order.provider_income))
        summary.compare('order.shop_income', money(max(0, order.amount - assigned - order.inviter_commission)),
                        money(order.shop_income))
    else:
        summary.compare('order.provider_income', settlement['gross'], money(order.provider_income))
        summary.compare('order.shop_income', shop if order.settled_at else None, money(order.shop_income))
    if order.settlement_store_funding or order.settlement_addon_contribution or redemption:
        checks.unknown.append('settlement.funding')
    elif order.settled_at:
        if card or any(t['kind'] not in ('PAY', 'REFUND', 'INCOME', 'SHOP_INCOME') for t in ledger.values()):
            checks.unknown.append('ledger.additional_postings')
        else:
            external = [(funds.adjustments.get(r.approved_recovery_id) or r.approved_recovery).adjustment
                        for r in funds.refunds if r.approved_recovery_id]
            checks.compare('ledger.net', 0, total([t['amount'] for t in ledger.values() if t['id'] not in pending_shop] +
                          [money(t.amount, t.coin_units_per_coin) if t else None for t in external]))
    _referral(funds, sources, ledger, settlement, addons, checks, rules)
    fees = _fees(funds, payment, card, addons, checks)
    report = dict(store=slug, order=order.pk, order_no=order.order_no, coin_units_per_coin=100,
                status=order.status, created=order.created_at, original=money(order.original_amount or None),
                discounts=dict(member=money(order.boss_discount), promotion=money(order.promo_discount),
                               coupon=money(order.coupon_discount)),
                deal=money(redemption.deal_units if redemption else order.amount),
                points_hundredths=redemption.points_hundredths if redemption else None,
                points_ledger=redemption.ledger_id if redemption else None,
                net_paid=paid - returned if paid is not None and returned is not None else None,
                history=history, reports=reports, payment_status=order.payment_status, payment=payment,
                paid=paid, returned=returned, sources=sources, addons=addons, segments=segments,
                started=order.in_service_at, completed=order.completed_at, settled=order.settled_at,
                settlement=settlement, refunds=refunds, postings=list(ledger.values()), fees=fees,
                adjustments=_adjustments(funds, ledger, checks, refunds), points_funding=_points_funding(order, checks),
                ledger=checks.result(), rules=rules.result(), summary=summary.result())

    precise = getattr(order, 'precise_settlement', None)
    if precise and (precise.calculation_snapshot or precise.calculation_applied):
        report['calculation_applied'] = precise.calculation_applied
        try:
            snapshot = frozen_policy(order, precise)
            report['frozen'] = compare_payment(funds, report, snapshot)
        except (ValueError, SettlementError):
            report['frozen'] = {'status': 'UNKNOWN', 'unknown': ['snapshot.invalid']}
    if order.has_wallet_split:
        from .wallet_split import refund_approval
        report['calculation_applied'] = bool(order.settled_at)
        try:
            if len(debits) != 1:
                raise SettlementError('原付款不唯一')
            saved, policy = funds.wallet_split
            if order.settled_at and (refunds or pending_shop):
                refund_approval(funds, 0, writing=False)
            report['frozen'] = compare_payment(funds, report, policy)
            report['checkout_split'] = {
                name: dict(previous=money(old), current=money(new), delta=money(new - old))
                for name, old, new in zip(('provider', 'referral', 'shop'), saved['original'], saved['split'], strict=True)
            }
        except (ValueError, SettlementError):
            report['frozen'] = {'status': 'UNKNOWN', 'unknown': ['snapshot.invalid']}
    if draft is not None:
        report['draft'] = compare_payment(funds, report, Policy.parse(draft))
    return report


def reconcile_order(slug, *, order_id=None, request_id=None, account_id=None, draft=None):
    store = current_store()
    if not store or not slug or store.slug != slug or not store.is_active:
        raise ValueError('须在目标门店上下文内核对')
    if settings.ISOLATED_CONTROL_PLANE and store.database_alias == 'default':
        raise ValueError('控制库不能用作门店库')
    with transaction.atomic(using=store.database_alias):
        if request_id and account_id and account_id > 0 and order_id is None:
            receipt = IdempotencyKey.objects.get(scope='order.create', account_id=account_id, request_id=request_id)
            body = receipt.response
            data = body.get('data') if isinstance(body, dict) else None
            if (not isinstance(data, dict) or type(data.get('id')) is not int
                    or type(body.get('code')) is not int or body['code'] != 0 or not receipt.request_fingerprint):
                raise ValueError('缺少成功下单回执')
            order_id = data['id']
        elif not order_id or order_id < 1 or request_id is not None or account_id is not None:
            raise ValueError('请指定订单 ID，或同时指定下单账号和请求号')
        order = Order.objects.get(pk=order_id)
        if account_id and (account_id != order.customer_account_id
                           or data.get('order_no') != order.order_no):
            raise ValueError('下单回执与付款账号不符')
        if order._state.db != store.database_alias:
            raise ValueError('门店路由不一致')
        report = _read(order, slug, draft)
        # READ COMMITTED can see a refund committed between two evidence queries.
        if report != _read(Order.objects.get(pk=order_id), slug, draft):
            raise ValueError('核对期间凭证发生变化，请重试')
        return report
