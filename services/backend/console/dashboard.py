"""陪玩看板按订单分账快照归属收入，兼容没有成员明细的旧单。"""
from contextlib import nullcontext

from django.db.models import Count, Exists, OuterRef, Q, Sum
from rest_framework import serializers

from club_accounts.models import ClubAccount, LegacyAccountMap
from orders.amount_contract import order_amount_units
from orders.models import OrderProvider
from stores.db import connection
from users.models import EscortProfile
from wallet.book_snapshot import read_wallet_book
from wallet.money import COIN_HUNDREDTHS, LEGACY_COIN_UNITS, convert_coin_units


class DashboardRangeSerializer(serializers.Serializer):
    start_date = serializers.DateField(required=False)
    end_date = serializers.DateField(required=False)

    def validate(self, attrs):
        if attrs.get('start_date') and attrs.get('end_date') and attrs['start_date'] > attrs['end_date']:
            raise serializers.ValidationError('开始日期不能晚于结束日期')
        return attrs


def _precise_income_orders(order_qs):
    from orders.gift_wallet_evidence import gift_has_precise_flow
    from orders.legacy_negotiation_wallet import EVIDENCE_KEY
    from orders.models import OrderPlatformSubsidyShare, OrderRefund
    from wallet.models import Transaction

    wallet_flows = Transaction.objects.filter(order_id=OuterRef('pk'), coin_units_per_coin=COIN_HUNDREDTHS,
        tx_type__in=(Transaction.TxType.PAY, Transaction.TxType.REFUND))
    refunds = OrderRefund.objects.filter(order_id=OuterRef('pk')).filter(
        Q(negotiation_execution__proposal__precise_basis__isnull=False) | Q(benefit_effects__has_key=EVIDENCE_KEY))
    subsidies = OrderPlatformSubsidyShare.objects.filter(subsidy__order_id=OuterRef('pk')).filter(
        Q(precise_entitlement__isnull=False) | Q(payout_coin_units_per_coin=COIN_HUNDREDTHS))
    return order_qs.annotate(precise_wallet_flow=Exists(wallet_flows), precise_refund=Exists(refunds),
        precise_subsidy=Exists(subsidies), precise_gift_flow=gift_has_precise_flow()).filter(
        Q(precise_wallet_flow=True) | Q(precise_refund=True) | Q(precise_settlement__isnull=False)
        | Q(precise_subsidy=True) | Q(is_gift_snapshot=True, gift_points_snapshot__has_key='coin_units_per_coin')
        | Q(is_gift_snapshot=True, precise_gift_flow=True))


def _precise_income_rows(orders):
    from orders.analytics import provider_share_entries
    from orders.gift_wallet_evidence import precise_gift_history
    from wallet.settlement_display import precise_provider_income

    for order in orders:
        members = [row for row in order.providers.all()
                   if not row.released_at or row.settlement_base > 0 or row.provider_income > 0]
        gift = precise_gift_history(order) if order.is_gift_snapshot else None
        for account_id, user_id, amount, _, _accepted_at in provider_share_entries(order, members):
            if not (account_id or user_id) and order.status == order.Status.PENDING:
                continue
            if order.is_gift_snapshot:
                credit = gift.income if gift else None
                known = bool(credit and (account_id, user_id) == (credit.wallet.account_id, credit.wallet.user_id))
                income = gift.provider_net if known else None
                units = credit.coin_units_per_coin if known else COIN_HUNDREDTHS
            else:
                proof = precise_provider_income(order, account_id, user_id, include_addons=False)
                known = proof is not None and proof['expected_income'] is not None
                income = proof['posted_income'] if known else None
                units = proof['coin_units_per_coin'] if known else COIN_HUNDREDTHS
            yield {'provider_account_id': account_id, 'provider_id': user_id, 'amount': amount, 'count': 1,
                   'income': income, 'income_units': units, 'is_gift': order.is_gift_snapshot,
                   'income_review_order_id': None if known else order.pk}


def _order_metric_rows(order_qs):
    from orders.analytics import partial_shares_by_order, with_net_amount

    kpi = dict.fromkeys(('total_amount', 'game_amount', 'gift_amount', 'male_game',
                         'female_game', 'male_gift', 'female_gift'), 0)
    for row in with_net_amount(order_qs).values('is_gift_snapshot').annotate(amount=Sum('_net_paid_amount')):
        amount = row['amount'] or 0
        kpi['total_amount'] += amount
        kpi['gift_amount' if row['is_gift_snapshot'] else 'game_amount'] += amount

    # Legacy rows can still be aggregated directly from their original snapshots.
    precise_orders = _precise_income_orders(order_qs)
    legacy_orders = order_qs.exclude(pk__in=precise_orders.values('pk'))
    snapshots = legacy_orders.exclude(payment_status='PARTIALLY_REFUNDED')
    shares = OrderProvider.objects.filter(order__in=snapshots).filter(
        Q(released_at__isnull=True) | Q(settlement_base__gt=0) | Q(provider_income__gt=0),
    )
    rows = []
    for row in shares.values('provider_account_id', 'provider_id', 'order__is_gift_snapshot').annotate(
        amount=Sum('settlement_base'), income=Sum('provider_income'), count=Count('order_id', distinct=True),
    ):
        rows.append({**row, 'is_gift': row['order__is_gift_snapshot']})
    for row in snapshots.filter(providers__isnull=True).values(
        'provider_account_id', 'provider_id', 'is_gift_snapshot',
    ).annotate(amount=Sum('amount'), income=Sum('provider_income'), count=Count('id')):
        rows.append({**row, 'is_gift': row['is_gift_snapshot']})
    for shares in partial_shares_by_order(legacy_orders).values():
        rows.extend(shares)
    precise = list(with_net_amount(precise_orders).prefetch_related('providers').iterator(chunk_size=100))
    return kpi, rows, precise


def player_order_metrics(order_qs):
    snapshot = (read_wallet_book() if connection.vendor == 'mysql' and not connection.in_atomic_block
                and connection.get_autocommit() else nullcontext())
    with snapshot:
        kpi, rows, precise_orders = _order_metric_rows(order_qs)
        amount_units = order_amount_units()
    # Refund verification can lock a single order and its money. Run it after
    # the read-only snapshot and avoid holding locks across different orders.
    rows.extend(_precise_income_rows(precise_orders))
    income_units = COIN_HUNDREDTHS if precise_orders else amount_units

    legacy_ids = {row['provider_id'] for row in rows if row['provider_id']}
    mappings = dict(LegacyAccountMap.objects.filter(legacy_user_id__in=legacy_ids).values_list('legacy_user_id', 'account_id'))
    account_ids = {row['provider_account_id'] or mappings.get(row['provider_id']) for row in rows}
    accounts = ClubAccount.objects.in_bulk(account_ids - {None})
    profiles = list(EscortProfile.objects.filter(Q(account_id__in=account_ids - {None}) | Q(user_id__in=legacy_ids)).select_related('user'))
    by_account = {profile.account_id: profile for profile in profiles if profile.account_id}
    by_legacy = {profile.user_id: profile for profile in profiles}
    providers = {}
    income_review_orders = set()
    income_review_unidentified = 0
    for row in rows:
        account_id = row['provider_account_id'] or mappings.get(row['provider_id'])
        if row.get('income_review_order_id'):
            income_review_orders.add(row['income_review_order_id'])
        if not account_id and not row['provider_id']:
            if row.get('income_review_order_id'):
                income_review_unidentified += 1
            continue
        account = accounts.get(account_id)
        profile = by_account.get(account_id) or by_legacy.get(row['provider_id'])
        key = ('account', account_id) if account_id else ('legacy', row['provider_id'])
        gender = profile.gender if profile else EscortProfile.Gender.UNKNOWN
        nickname = (profile.display_name if profile else '') or (account.nickname or account.username if account else '')
        if not nickname and profile:
            nickname = profile.user.nickname or profile.user.username
        item = providers.setdefault(key, {
            'nickname': nickname or '历史陪玩',
            'escort_no': profile.escort_no if profile else (account.account_no if account else ''),
            'gender': gender, 'amount': 0, 'income': 0, 'count': 0, 'income_known': False, 'income_incomplete': False,
        })
        if row.get('income_review_order_id'):
            item['income_incomplete'] = True
        for metric in ('amount', 'count'):
            item[metric] += row[metric] or 0
        if row['income'] is not None:
            item['income'] += convert_coin_units(row['income'], row.get('income_units', LEGACY_COIN_UNITS), income_units)
            item['income_known'] = True
        if gender in (EscortProfile.Gender.MALE, EscortProfile.Gender.FEMALE):
            kpi[f'{gender.lower()}_{"gift" if row["is_gift"] else "game"}'] += row['amount'] or 0

    rank = {}
    for metric in ('amount', 'income', 'count'):
        eligible = (item for item in providers.values()
                    if metric != 'income' or (item['income_known'] and not item['income_incomplete']))
        ranked = sorted(eligible, key=lambda item: (-item[metric], item['escort_no'], item['nickname']))[:10]
        rank[metric] = [{name: item[name] for name in ('nickname', 'escort_no', 'gender')} | {'value': item[metric]} for item in ranked]
    income_review = {'order_count': len(income_review_orders),
                     'provider_count': sum(item['income_incomplete'] for item in providers.values()),
                     'unidentified_count': income_review_unidentified}
    kpi = {key: convert_coin_units(value, LEGACY_COIN_UNITS, amount_units) for key, value in kpi.items()}
    kpi['coin_units_per_coin'] = amount_units
    for row in rank['amount']:
        row['value'] = convert_coin_units(row['value'], LEGACY_COIN_UNITS, amount_units)
    return kpi, rank, income_review, income_units
