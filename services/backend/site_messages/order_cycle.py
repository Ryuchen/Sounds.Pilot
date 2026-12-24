"""Read recipient cycle only from the order's persisted business facts."""


def recipient_cycle(order, account_id):
    return recipient_cycles(order, [account_id]).get(account_id)


def recipient_cycles(order, account_ids):
    """一次读取指定账号在本单的全部席位和履约段，任一缺失或冲突均不向该账号推送。"""
    from orders.models import OrderParticipationSegment, OrderProvider

    ids = {pk for pk in account_ids if pk}
    result = {}
    if order.customer_account_id in ids:
        ids.remove(order.customer_account_id)
        result[order.customer_account_id] = order.business_cycle or None
    if not ids:
        return result
    by_account = {pk: [] for pk in ids}
    fields = ('provider_account_id', 'provider_business_cycle')
    seats = OrderProvider.objects.filter(order=order, provider_account_id__in=ids).order_by().values_list(*fields)
    segments = OrderParticipationSegment.objects.filter(attribution__order=order,
        provider_account_id__in=ids).order_by().values_list(*fields)
    for pk, cycle in seats.union(segments, all=True):
        by_account[pk].append(cycle)
    for pk, cycles in by_account.items():
        result[pk] = _resolve(order, pk, cycles)
    return result


def _resolve(order, account_id, cycles):
    if order.is_gift_snapshot and account_id == order.provider_account_id:
        from orders.gift_wallet_evidence import gift_recipient_cycle
        cycles.append(gift_recipient_cycle(order))
    if account_id == order.inviter_account_id:
        snapshot = getattr(order, 'referral_cycle_snapshot', None)
        if snapshot and snapshot.inviter_id == account_id:
            cycles.append(snapshot.business_cycle)
        else:
            from orders.gift_wallet_evidence import legacy_immediate_referral_gift
            if account_id != order.provider_account_id or not legacy_immediate_referral_gift(order):
                cycles.append(None)
    if not cycles or any(not cycle for cycle in cycles) or len(set(cycles)) != 1:
        return None
    return cycles[0]
