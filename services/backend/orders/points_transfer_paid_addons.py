"""Preserve already-paid add-on segment credits across a later main refund."""
from rest_framework.exceptions import ValidationError

from . import segment_paid_evidence as paid_evidence
from .settlement import SettlementError


def snapshot_rows(manifest):
    return [paid_evidence.addon_snapshot(row)
            for row in manifest.addon_settlements.select_related('segment').order_by('pk')]


def verify(order, snapshot, *, cutoff):
    """Use current reads only; the caller controls order/receipt locking."""
    from django.db.models import Exists, OuterRef
    from .models import OrderAddonSettlement, OrderSegmentAddonSettlement, OrderSegmentSettlementManifest
    from .segment_settlement import _valid_tx
    from wallet.models import Transaction
    if not snapshot:
        return 0
    plan = snapshot.get('plan') if isinstance(snapshot, dict) else None
    recorded = snapshot.get('addon_people', []) if isinstance(snapshot, dict) else None
    if not isinstance(plan, dict) or not isinstance(recorded, list):
        raise ValidationError('已付加购原结算快照异常')
    manifest = OrderSegmentSettlementManifest.objects.filter(pk=snapshot.get('manifest_id'), order=order).first()
    if not manifest:
        raise ValidationError('已付加购结算清单缺失')
    people = {row['account_id']: row for row in snapshot.get('people', [])}
    parts = plan.get('points_funding', {}).get('addons', [])
    if not isinstance(parts, list) or len(people) != len(snapshot.get('people', [])):
        raise ValidationError('已付加购履约计划异常')
    expected = {(part['payment_id'], part['segment_id']): part for part in parts
                if part.get('provider_account_id') in people}
    if len(expected) != sum(part.get('provider_account_id') in people for part in parts):
        raise ValidationError('已付加购履约段重复')
    other = OrderAddonSettlement.objects.filter(payment_id=OuterRef('payment_id'), segment_id=OuterRef('segment_id'))
    rows = list(OrderSegmentAddonSettlement.objects.filter(manifest=manifest,
        segment__provider_account_id__in=people).annotate(also_settled=Exists(other)).select_related(
            'segment', 'payment__intent', 'report',
            'income_transaction__wallet').prefetch_related('income_transaction__reversals').order_by('pk'))
    if len(rows) != len(recorded) or len(rows) != len(expected):
        raise ValidationError('已付加购收益流水不完整')
    for row, saved in zip(rows, recorded):
        person = people.get(row.segment.provider_account_id)
        part = expected.get((row.payment_id, row.segment_id))
        actual = paid_evidence.addon_snapshot(row)
        if (actual != saved or not person or not part or row.payment.intent.order_id != order.pk
                or row.segment_id not in person['segment_ids'] or row.report.segment_id != row.segment_id
                or part.get('provider_income_units') != row.amount or not row.settled_at
                or row.settled_at.isoformat() != person['settled_at'] or row.settled_at > cutoff
                or row.also_settled):
            raise ValidationError('已付加购份额或结算时间异常')
        if row.amount:
            if (not _valid_tx(row.income_transaction, order=order, account_id=row.segment.provider_account_id,
                              amount=row.amount, kind=Transaction.TxType.INCOME)
                    or not row.income_transaction.created_at or row.income_transaction.created_at > row.settled_at):
                raise ValidationError('已付加购真实收益流水异常')
        elif row.income_transaction_id:
            raise ValidationError('零收益加购存在付款流水')
    return sum(row.amount for row in rows)


def unchanged(snapshot, addon_parts):
    """Require all previously credited segments to remain exactly unchanged."""
    if not snapshot:
        return
    paid = {row['account_id'] for row in snapshot['people']}
    old = [part for part in snapshot['plan'].get('points_funding', {}).get('addons', [])
           if part.get('provider_account_id') in paid]
    new = [part for part in addon_parts if part.get('provider_account_id') in paid]
    if sorted(old, key=lambda item: (item['payment_id'], item['segment_id'])) != sorted(
            new, key=lambda item: (item['payment_id'], item['segment_id'])):
        raise ValidationError('追加退款改变了已结算陪玩的加购收益')


def parts_before(order, addon_history, boundary):
    from .addon_handover import current_responsibilities
    from .models import OrderAddonPayment
    shares = []
    seen_payments = set()
    for expected in addon_history:
        if (not isinstance(expected, dict) or type(expected.get('payment_id')) is not int
                or expected['payment_id'] <= 0 or expected['payment_id'] in seen_payments):
            raise ValidationError('追加退款前加购付款重复或格式异常')
        seen_payments.add(expected.get('payment_id'))
        payment = OrderAddonPayment.objects.filter(pk=expected.get('payment_id'), intent__order=order).first()
        if not payment:
            raise ValidationError('追加退款前加购付款缺失')
        handover, parts = current_responsibilities(payment, before=boundary)
        if ((handover.pk if handover else None) != expected.get('handover_id')
                or sum(row['basis'] for row in parts) != expected.get('paid_units')
                or sum(row['income'] for row in parts) != expected.get('provider_units')):
            raise ValidationError('追加退款前加购履约份额异常')
        shares.extend((payment.pk, part) for part in parts)
    from .segment_addon_settlement import segment_earnings
    return segment_earnings(shares)


def settlement_addons_locked(order, plan, history, postings, *, boundary=None, net_income=None):
    """按退款时的资金版本还原每笔加购。第三轮起，当前份额已扣除主单追缴。"""
    from .addon_completion import verify_accepted
    from .addon_handover import assert_no_pending_handover, current_responsibilities
    from .addon_main_segment_deduction import verified_deductions
    from .addon_payment import verify_order_debit_links, verified_receipt_rows
    from .models import OrderAddonPayment
    from .segment_addon_settlement import segment_earnings

    first = len(postings) == 1
    ids = {row['payment_id'] for row in history}
    if len(ids) != len(history) or (net_income is not None and ids != net_income.keys()):
        raise SettlementError('积分转单加购付款历史不完整')
    verify_order_debit_links(order, table_exists=True, lock=True)
    payments = OrderAddonPayment.objects.select_for_update().filter(intent__order=order)
    if net_income is None:
        payments = payments.select_related('intent', 'buyer_transaction__wallet')
        # 首轮核对截止前的全量付款，追加退款以已核定的版本为准。
        payments = payments.filter(buyer_transaction__created_at__lt=boundary) if first else payments.filter(pk__in=ids)
    else:
        payments = payments.select_related('intent__order', 'buyer_transaction__wallet')
    by_id = {row.pk: row for row in payments.order_by('pk')}
    if ids != by_id.keys():
        raise SettlementError('积分转单加购付款历史不完整')

    eligible = {(segment, person.account_id) for person in plan.persons for segment in person.segment_ids}
    totals = dict.fromkeys(('paid_units', 'principal_units', 'gift_units', 'compensation_units',
                            'provider_units', 'inviter_units', 'recovery_units'), 0)
    shares, refund_ids = [], []
    for expected in history:
        payment = by_id[expected['payment_id']]
        sources, refunds = verified_receipt_rows(payment)
        if net_income is not None and (payment.intent.buyer_id != order.customer_account_id
                or expected['paid_units'] != payment.intent.amount - sum(row.amount for row in refunds)
                or expected['principal_units'] != sum(row.amount - row.refunded_amount for row in sources if row.kind == 'PREPAID')):
            raise SettlementError('加购净付款或本金与原付款不一致')
        assert_no_pending_handover(payment)
        if net_income is None:
            handover, parts = current_responsibilities(payment, lock=True)
        else:
            from .points_third_addon_responsibilities import current
            handover, parts = current(payment, lock=True, with_share_id=True)
        refunds.sort(key=lambda row: (row.created_at, row.pk))
        if boundary is not None and any(row.created_at >= boundary for row in refunds):
            raise SettlementError('积分转单加购退款时序待核对')
        net = expected['provider_units'] if net_income is None else net_income[payment.pk]
        if ((not first and [row.pk for row in refunds] != expected['refund_ids'])
                or net < 0 or sum(part['income'] for part in parts) != net
                or sum(part['basis'] for part in parts) != expected['paid_units']
                or (handover.pk if handover else None) != expected['handover_id']
                or (net_income is None and not parts and sum(row.amount for row in refunds) != payment.intent.amount)):
            raise SettlementError('积分转单加购收益与资金版本不一致')
        refund_ids.extend(row.pk for row in refunds)
        for part in parts:
            if part['income'] < 0 or (part['segment_id'], part['provider_id']) not in eligible:
                raise SettlementError('积分转单加购不属于可结算履约段')
            endings = [event for event in postings if part['provider_id'] in event.proposal.affected_accounts
                       and (not event.proposal.affected_segment_ids or part['segment_id'] in event.proposal.affected_segment_ids)]
            if len(endings) > 1:
                raise SettlementError('加购履约段存在重复协商终止')
            if endings and part['is_current']:
                verify_accepted(order, payment, endings[0], part)
            shares.append((payment.pk, part))
        for key in totals:
            totals[key] += net if key == 'provider_units' else expected[key]
    if len(refund_ids) != len(set(refund_ids)):
        raise SettlementError('加购退款清单重复')
    main = verified_deductions(order, before=boundary)
    return {'addons': segment_earnings(shares), 'addon_totals': totals, 'addon_refund_ids': refund_ids,
            'main_segment_deductions': [[key, value] for key, value in sorted(main.items())]}


def verify_first_refund_receipt(order, posting, snapshot, *, before=None, receipt_id=None):
    """Verify credits predating the first main refund without taking order locks."""
    from .models import OrderSegmentSettlementManifest, OrderSegmentSettlementRevision
    from .segment_settlement import _hash
    if (not isinstance(snapshot, dict) or not isinstance(snapshot.get('plan'), dict)
            or snapshot.get('plan_hash') != _hash(snapshot['plan']) or not isinstance(snapshot.get('people'), list)
            or not snapshot['people']):
        raise ValidationError('首次退款前已结算凭证异常')
    manifest = OrderSegmentSettlementManifest.objects.filter(pk=snapshot.get('manifest_id'), order=order).first()
    if not manifest or manifest.plan_hash != _hash(manifest.plan):
        raise ValidationError('首次退款前结算清单异常')
    if manifest.plan_hash != snapshot['plan_hash'] or before is not None:
        query = OrderSegmentSettlementRevision.objects.filter(manifest=manifest)
        if before is not None:
            if query.filter(created_at=before).exists():
                raise ValidationError('结算版本与资金事件时间无法区分')
            query = query.filter(created_at__lt=before)
        versions = list(query.select_related('posting__proposal__case').order_by('pk'))
        paid_accounts = {item['account_id'] for item in snapshot['people']}
        current_hash = snapshot['plan_hash']
        for index, version in enumerate(versions):
            if version.before_plan_hash != current_hash and (manifest.addon_revisions.exists()
                                                              or manifest.voluntary_payment_revisions.exists()):
                if not receipt_id:
                    raise ValidationError('交错结算历史缺少到账见证')
                from .points_voluntary_paid_evidence import verify_revisions_current_read
                from django.core.exceptions import ValidationError as DjangoValidationError
                try:
                    _, current_hash = verify_revisions_current_read(manifest,
                        start_plan=versions[index - 1].after_plan if index else snapshot['plan'],
                        start_hash=current_hash, receipt_id=receipt_id,
                        after=versions[index - 1].created_at if index else None,
                        before=version.created_at)
                except DjangoValidationError as exc:
                    raise ValidationError('交错加购结算历史异常') from exc
            if (version.before_plan_hash != current_hash or version.after_plan_hash != _hash(version.after_plan)
                    or version.posting.proposal.case.order_id != order.pk
                    or (index == 0 and version.posting_id != posting.pk)
                    or paid_accounts.intersection(version.posting.proposal.affected_accounts)):
                raise ValidationError('首次退款后结算版本异常')
            unchanged(snapshot, version.after_plan.get('points_funding', {}).get('addons', []))
            after_people = {item['account_id']: item for item in version.after_plan.get('people', [])}
            if any(after_people.get(item['account_id']) != {'account_id': item['account_id'],
                    'segment_ids': item['segment_ids'], 'income': item['amount']} for item in snapshot['people']):
                raise ValidationError('退款后的结算版本改变已付收益')
            current_hash = version.after_plan_hash
        from .models import PointsTransferZeroSettlementRevision
        zero_query = PointsTransferZeroSettlementRevision.objects.filter(manifest=manifest)
        if before is not None:
            if zero_query.filter(created_at=before).exists():
                raise ValidationError('零退款结算版本与资金事件时间无法区分')
            zero_query = zero_query.filter(created_at__lt=before)
        zero_revision = zero_query.select_related(
            'termination__proposal__case', 'termination__prior_posting', 'termination__assignment',
            'termination__segment', 'termination__operator', 'manifest').first()
        if zero_revision:
            from .points_transfer_zero_settlement import verify_revision
            current_hash = verify_revision(zero_revision, before_hash=current_hash)
            unchanged(snapshot, zero_revision.after_plan.get('points_funding', {}).get('addons', []))
        if not zero_revision and versions and (manifest.addon_revisions.exists()
                                                or manifest.voluntary_payment_revisions.exists()):
            if not receipt_id:
                raise ValidationError('已付加购结算历史缺少到账见证')
            from .points_voluntary_paid_evidence import verify_revisions_current_read
            from django.core.exceptions import ValidationError as DjangoValidationError
            try:
                _, current_hash = verify_revisions_current_read(manifest,
                    start_plan=versions[-1].after_plan, start_hash=current_hash,
                    receipt_id=receipt_id, before=before, after=versions[-1].created_at)
            except DjangoValidationError as exc:
                raise ValidationError('已付加购结算历史异常') from exc
        if before is None:
            if zero_revision and manifest.addon_revisions.exists():
                if not receipt_id:
                    raise ValidationError('加购结算历史缺少到账见证')
                from .points_transfer_zero_addon_settlement import verify_revisions_current_read
                from django.core.exceptions import ValidationError as DjangoValidationError
                try:
                    current_hash = verify_revisions_current_read(manifest, zero_revision, receipt_id=receipt_id)
                except DjangoValidationError as exc:
                    raise ValidationError('加购结算历史异常') from exc
            if (not versions or current_hash != manifest.plan_hash
                    or (not manifest.addon_revisions.exists() and not manifest.voluntary_payment_revisions.exists()
                        and (zero_revision.after_plan if zero_revision else versions[-1].after_plan) != manifest.plan)):
                raise ValidationError('首次退款后结算版本异常')
    rows = paid_evidence.verify_historical_people(order, snapshot, posting.created_at,
        label='首次退款前', start_for=lambda row: order.completed_at, affected=posting.proposal.affected_accounts)
    addon_units = verify(order, snapshot, cutoff=posting.created_at)
    return {'people': snapshot['people'], 'addon_people': snapshot.get('addon_people', []),
            'paid_units': sum(row.amount for row in rows) + addon_units}
