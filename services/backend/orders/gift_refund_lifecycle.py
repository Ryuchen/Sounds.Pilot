"""Serialize ordinary and gift refund accounting with provider retirement."""
from functools import wraps

from django.conf import settings

from stores.db import transaction
from wallet import book_write_gate
from .financial_lock import lock_payroll_if_enabled
from .models import Order, OrderRefund
from common.api_envelope import error_from_status


def protect_gift_refund(kind, *, protect_book=False):
    def decorate(method):
        @wraps(method)
        def wrapped(self, request, *args, **kwargs):
            if not protect_book or not settings.WALLET_BOOK_WRITE_GATE_ENABLED:
                return protected(self, request, *args, **kwargs)
            from .direct_gift_refund import DirectGiftRefundReplayNeeded, DirectGiftRefundReview

            if kind == 'case':
                from .case_wallet_refund import recover_case_refund
                case_id = self.get_object().pk
                def recover():
                    return recover_case_refund(self, request, case_id, request.data.get('client_request_id'))
            else:
                from django.db import DatabaseError
                from .direct_gift_refund import recover_direct_refund
                order_id = (self.get_object().pk if kind == 'order'
                            else kwargs.get('order_id') or (args[0] if args else None))
                def recover():
                    try:
                        return recover_direct_refund(self, request, kind, order_id)
                    except (DatabaseError, ValueError) as exc:
                        raise book_write_gate.WalletBookGateUnavailable() from exc
            replay = recover()
            if replay is not None:
                return replay
            try:
                return protected(self, request, *args, **kwargs)
            except DirectGiftRefundReplayNeeded:
                replay = recover()
                if replay is None:
                    raise DirectGiftRefundReview()
                return replay
            except book_write_gate.WalletBookWritePaused:
                replay = recover()
                if replay is not None:
                    return replay
                raise

        def protected(self, request, *args, **kwargs):
            lifecycle_enabled = getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False)
            book_enabled = protect_book and settings.WALLET_BOOK_WRITE_GATE_ENABLED
            case_book = kind == 'case' and book_enabled
            if not lifecycle_enabled and not book_enabled:
                return method(self, request, *args, **kwargs)
            if kind == 'case':
                order_id = self.get_object().order_id
            elif kind == 'order':
                order_id = self.get_object().pk
            else:
                order_id = kwargs.get('order_id') or (args[0] if args else None)
            order = Order.objects.filter(pk=order_id).first()
            if not order:
                return method(self, request, *args, **kwargs)
            request_id = request.data.get('client_request_id')

            def original_exists():
                return isinstance(request_id, str) and 1 <= len(request_id) <= 64 and OrderRefund.objects.filter(
                    order_id=order_id, client_request_id=request_id).exists()

            existing = original_exists()
            if existing and not case_book:
                return method(self, request, *args, **kwargs)
            from club_accounts.models import ClubAccount
            from club_accounts.provider_lifecycle import ProviderLifecycleError
            from engagement.settlement_lifecycle import capture, lock, provider_ids, verify
            from .gift_wallet_evidence import gift_refund_uses_hundredths, legacy_immediate_referral_gift
            from .staff_assigned_refund import before_service
            preserve_referral = legacy_immediate_referral_gift(order) and gift_refund_uses_hundredths(order)
            historical_winners = kind == 'order' and before_service(order)
            if lifecycle_enabled and not existing:
                try:
                    accounts = capture(order_id, include_inviter=False) if preserve_referral else capture(order_id)
                except (ProviderLifecycleError, ValueError):
                    return error_from_status(409, '退款陪玩或推荐人来源周期待核对')
            with transaction.atomic():
                if book_enabled:
                    try:
                        book_write_gate.admit_wallet_write()
                    except book_write_gate.WalletBookWritePaused:
                        if not case_book and original_exists():
                            return method(self, request, *args, **kwargs)
                        raise
                    request._admin_refund_book_admitted = True
                if not lifecycle_enabled or existing:
                    return method(self, request, *args, **kwargs)
                try:
                    lock(accounts)
                    lock_payroll_if_enabled()
                    locked = Order.objects.select_for_update().get(pk=order_id)
                    if historical_winners:
                        if original_exists():
                            return method(self, request, *args, **kwargs)
                        if (not before_service(locked)
                                or provider_ids(order_id, lock=True) != {account.pk for account in accounts}):
                            raise ValueError('退款原胜出席位或履约状态已变化')
                        # The return writes only the buyer's wallet. Proof uses the
                        # winners' original cycles, while lifecycle locks serialize their status changes.
                        return method(self, request, *args, **kwargs)
                    if preserve_referral:
                        if not legacy_immediate_referral_gift(locked) or not gift_refund_uses_hundredths(locked):
                            raise ValueError('礼物退款原记账方式已变化')
                        verify(order_id, accounts, include_inviter=False)
                    else:
                        verify(order_id, accounts)
                    cycles = {account.pk: account.business_cycle for account in accounts}
                    if any(not ClubAccount.objects.filter(pk=account.pk,
                            account_type=ClubAccount.AccountType.PROVIDER, license_membership_active=True,
                            business_cycle=account.business_cycle).exists() for account in accounts):
                        raise ValueError('退款陪玩账号周期待核对')
                    if locked.is_gift_snapshot:
                        from .gift_wallet_evidence import gift_recipient_cycle
                        cycle = gift_recipient_cycle(locked)
                        if not cycle or cycles.get(locked.provider_account_id) != cycle:
                            raise ValueError('礼物收礼陪玩来源周期待核对')
                    from .models import OrderParticipationSegment
                    if (not locked.is_gift_snapshot and locked.provider_account_id
                            and not locked.providers.filter(provider_account_id=locked.provider_account_id).exists()
                            and not OrderParticipationSegment.objects.filter(attribution__order=locked,
                                provider_account_id=locked.provider_account_id).exists()):
                        raise ValueError('退款陪玩履约来源缺失')
                    if (not preserve_referral and locked.inviter_account_id and ClubAccount.objects.filter(
                            pk=locked.inviter_account_id, account_type=ClubAccount.AccountType.PROVIDER).exists()
                            and not hasattr(locked, 'referral_cycle_snapshot')):
                        raise ValueError('推荐人来源周期待核对')
                    from django.db.models import Q
                    from wallet.models import Transaction
                    provider_credits = Transaction.objects.filter(order=locked, status='SUCCESS',
                        reversal_of__isnull=True, amount__gt=0, tx_type__in=('INCOME', 'GIFT')).filter(
                            Q(wallet__account__account_type=ClubAccount.AccountType.PROVIDER)
                            | Q(wallet__account__isnull=True, wallet__user__role='PROVIDER'))
                    if preserve_referral:
                        provider_credits = provider_credits.exclude(tx_type='INCOME', wallet__account_id=locked.inviter_account_id,
                            amount=locked.inviter_commission, remark=f'礼物推荐分佣：{locked.order_no}')
                    if any(account_id not in cycles for account_id in provider_credits.values_list(
                            'wallet__account_id', flat=True)):
                        raise ValueError('退款原入账陪玩归属待核对')
                except (ProviderLifecycleError, ValueError):
                    return error_from_status(409, '退款陪玩或推荐人来源周期待核对')
                return method(self, request, *args, **kwargs)
        return wrapped
    return decorate
