"""Protect a new staff refund execution before its order/financial scope."""
from functools import wraps

from django.conf import settings
from django.db import DatabaseError, InterfaceError
from django.db.models import Q
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework_simplejwt.exceptions import TokenError

from club_accounts.authentication import ClubAccountAuthentication, ClubAccountAuthenticationUnavailable
from club_accounts.tokens import account_for_claims
from stores.db import transaction
from wallet.book_write_gate import WalletBookGateUnavailable, WalletBookWritePaused, admit_wallet_write
from wallet.money import LEGACY_COIN_UNITS
from .financial_lock import lock_payroll_if_enabled
from .refunds import current_refund_staff


def recheck_ordinary_receipt_staff(order, receipt, request):
    """Revalidate the session only for the approved original principal refund."""
    from .legacy_negotiation_wallet import supports_original_order

    if (receipt.proposal.precise_basis is not None or not receipt.customer_transaction_id
            or not 0 < receipt.refund.amount < order.amount or not supports_original_order(order)
            or set(order.funding_allocations.values_list('kind', flat=True)) != {'PREPAID'}
            or list(order.refund_records.values_list('pk', flat=True)[:2]) != [receipt.refund_id]
            or not _single_pending_refund_share(receipt, receipt.refund.amount)):
        return False
    actor = request.account
    try:
        if isinstance(request.successful_authenticator, ClubAccountAuthentication):
            current = account_for_claims(request.auth)
            if (current.pk, current.business_cycle) != (actor.pk, actor.business_cycle):
                raise PermissionDenied('账号状态已变化，请重新登录')
        current_refund_staff(actor)
    except TokenError as exc:
        raise PermissionDenied('账号状态已变化，请重新登录') from exc
    except (DatabaseError, InterfaceError) as exc:
        raise ClubAccountAuthenticationUnavailable() from exc
    return True


def _single_pending_refund_share(receipt, amount, *, lock=False):
    shares = receipt.shares.all()
    if lock:
        shares = shares.select_for_update()
    return (not receipt.rounding_to_store_units and list(shares.values_list(
        'pending_deduction', 'wallet_deduction', 'deposit_deduction')[:2]) == [(amount, 0, 0)])


def _recover_signed_principal(case_id, proposal_id, request_id, request):
    """Reconcile a principal refund funded by original pending earnings."""
    from .financial_lock import lock_existing_order_money
    from .legacy_negotiation_wallet import supports_original_order
    from .models import NegotiationExecution, NegotiationFollowupLink
    from .negotiation_execution import execution_response, verify_execution
    from .negotiation_followup_accounting import verify_followup_accounting, verify_followup_termination
    from .negotiation_proposals import _lock_case
    from .negotiation_termination import verify_termination_evidence
    from .precise_team_negotiation import staff_team_basis
    from .settlement import SettlementError
    from .staff_grab_funding import marked

    receipts = NegotiationExecution.objects.filter(proposal_id=proposal_id, proposal__case_id=case_id,
        refund_id__isnull=False, termination_processed_at__isnull=False).filter(
            Q(proposal__precise_basis__isnull=True) | Q(proposal__precise_basis__vip_renewal__version=1)
            | Q(proposal__precise_basis__ordinary_discount__version=1)
            | Q(proposal__precise_basis__team__version__in=(1, 2, 3, 4)))
    try:
        if not receipts.exists():
            return None
        with transaction.atomic():
            order, case = _lock_case(case_id)
            if case.addon_payment_id:
                return None
            lock_existing_order_money()
            receipt = receipts.select_for_update().first()
            if not receipt:
                return None
            basis = receipt.proposal.precise_basis
            team = (basis or {}).get('team')
            link = NegotiationFollowupLink.objects.select_for_update().filter(order=order).first()
            if link and not team:
                return None
            if order.funding_allocations.exclude(kind='PREPAID').exists():
                staff_team = staff_team_basis(basis) and marked(order)
                if not staff_team and not (isinstance(basis, dict) and basis.get('ordinary_discount')):
                    return None
                selected = basis.get('selected_principal')
                version = selected.get('version') if isinstance(selected, dict) else None
                if staff_team and (version != 2 or not basis.get('partial_refund')):
                    raise ValidationError('原客服双陪混合退款凭证待核对')
                if not staff_team and not ((version in (2, 4) and basis.get('partial_refund'))
                        or (version == 3 and basis.get('commissioned_full_refund'))):
                    raise ValidationError('原混合资金优惠协商退款凭证待核对')
            legacy = receipt.proposal.precise_basis is None and not receipt.store_card_return_id
            if legacy and not supports_original_order(order):
                return None
            refund = receipt.refund
            if (receipt.operator_id != request.account.pk or refund.client_request_id != request_id
                    or refund.operator_id != getattr(request.legacy_user, 'pk', None)):
                raise ValidationError('退款操作凭证不匹配，请联系原经办人核对')
            if legacy and not _verify_legacy_principal(order, receipt, refund):
                return None
            if link:
                if receipt.pk not in (link.previous_id, link.execution_id):
                    raise ValidationError('追加协商原执行凭证待核对')
                verify_followup_accounting(link)
                verify_followup_termination(link)
            else:
                verify_execution(receipt)
                verify_termination_evidence(receipt)
            response = execution_response(receipt)
            session_checked = legacy and recheck_ordinary_receipt_staff(order, receipt, request)
    except (SettlementError, ValueError) as exc:
        raise ValidationError('协商退款凭证待核对') from exc
    except DatabaseError as exc:
        raise WalletBookGateUnavailable() from exc
    if not session_checked:
        current_refund_staff(request.account)
    request._request._business_audit_recorded = True
    return response


def _verify_legacy_principal(order, receipt, refund):
    from wallet.models import Transaction

    if not _single_pending_refund_share(receipt, refund.amount, lock=True):
        return False
    credit = receipt.customer_transaction
    payments = list(order.transactions.filter(tx_type=Transaction.TxType.PAY)[:2])
    if (not credit or len(payments) != 1 or not 0 < refund.amount < order.amount
            or list(order.refund_records.values_list('pk', flat=True)) != [refund.pk]
            or list(order.transactions.filter(tx_type=Transaction.TxType.REFUND, status=Transaction.Status.SUCCESS)
                .values_list('pk', flat=True)) != [credit.pk]
            or refund.customer_transaction_id not in (None, credit.pk)
            or not receipt.accepted_at <= refund.created_at <= credit.created_at <= receipt.created_at):
        raise ValidationError('协商退款资金凭证待核对')
    payment = payments[0]
    if (payment.wallet_id != credit.wallet_id or payment.status != Transaction.Status.SUCCESS
            or payment.coin_units_per_coin != LEGACY_COIN_UNITS or payment.amount != -order.amount
            or payment.balance_after != payment.balance_before + payment.amount
            or payment.reversal_of_id or payment.reversals.exists() or payment.created_at > receipt.accepted_at):
        raise ValidationError('协商退款原付款凭证待核对')
    return True


def _recover_points_transfer(case_id, proposal_id, request_id, request):
    from wallet.money import COIN_HUNDREDTHS
    from .models import PointsNegotiationPosting
    from .negotiation_proposals import _lock_case
    from .points_native_transfer_refund import KEY, NativeRefundRequestConflict, verify_requested_amount
    from .points_negotiation_termination import execution_response, verify_termination_locked
    from .points_transfer_refund_access import after_transfer, verification_scope
    from .points_transfer_wallet_refund import MARKER
    from .settlement import SettlementError

    receipts = PointsNegotiationPosting.objects.filter(proposal__case_id=case_id,
        termination_processed_at__isnull=False).filter(
            Q(proposal_id=proposal_id) | Q(proposal__precise_basis__has_key=KEY,
                                          points_refund__refund__client_request_id=request_id)).filter(
            Q(proposal__precise_basis__has_key=KEY) | Q(points_refund__refund__benefit_effects__has_key=MARKER)
            | Q(points_refund__coin_transaction__coin_units_per_coin=COIN_HUNDREDTHS))
    try:
        order_id = receipts.values_list('proposal__case__order_id', flat=True).first()
        if order_id is None:
            return None
        with (transaction.atomic(),
              after_transfer(order_id, phase='report', read_only=True) as order,
              verification_scope(order)):
            locked, _ = _lock_case(case_id)
            if locked.pk != order.pk:
                raise ValidationError('退款操作所属订单待核对')
            posting = receipts.select_for_update().first()
            if not posting:
                return None
            refund = posting.points_refund.refund
            if (posting.operator_id != request.account.pk or refund.client_request_id != request_id
                    or refund.operator_id != getattr(request.legacy_user, 'pk', None)):
                raise ValidationError('退款操作凭证不匹配，请联系原经办人核对')
            if posting.proposal_id != proposal_id:
                raise NativeRefundRequestConflict('该请求编号已用于原退款方案，请使用原内容重试。')
            verify_requested_amount(posting.proposal, request.data, recorded_request_id=refund.client_request_id)
            response = execution_response(verify_termination_locked(posting, allow_verified_later_final=True))
    except (SettlementError, ValueError) as exc:
        raise ValidationError('积分转单退款凭证待核对') from exc
    except DatabaseError as exc:
        raise WalletBookGateUnavailable() from exc
    current_refund_staff(request.account)
    request._request._business_audit_recorded = True
    return response


def _completed(case_id, proposal_id, request_id, operator_id):
    from .models import NegotiationExecution, PointsNegotiationPosting, PointsZeroFollowupTermination
    if NegotiationExecution.objects.filter(proposal_id=proposal_id, proposal__case_id=case_id,
            operator_id=operator_id, termination_processed_at__isnull=False).filter(
            Q(refund__client_request_id=request_id) | Q(zero_request_id=request_id)).exists():
        return True
    if PointsNegotiationPosting.objects.filter(proposal_id=proposal_id, proposal__case_id=case_id,
            operator_id=operator_id, termination_processed_at__isnull=False,
            points_refund__refund__client_request_id=request_id).exists():
        return True
    return PointsZeroFollowupTermination.objects.filter(proposal_id=proposal_id, proposal__case_id=case_id,
        operator_id=operator_id, request_id=request_id, terminated_at__isnull=False).exists()


def protect_execution(method):
    @wraps(method)
    def wrapped(self, request, *args, **kwargs):
        if request.method != 'POST':
            return method(self, request, *args, **kwargs)
        from .negotiation_proposals import enabled
        if (not settings.WALLET_BOOK_WRITE_GATE_ENABLED or not enabled()
                or not getattr(settings, 'NEGOTIATION_REFUND_EXECUTION_ENABLED', False)):
            return protected(self, request, *args, **kwargs)
        from .negotiation_execution import parse_execution_request
        from .points_native_transfer_refund import applies
        try:
            current_refund_staff(request.account)
        except (DatabaseError, InterfaceError) as exc:
            raise ClubAccountAuthenticationUnavailable() from exc
        case = self.get_object()
        proposal_id, request_id = parse_execution_request(request.data, post=True, amount_confirmation=applies(case.order))
        def recover():
            return (_recover_signed_principal(case.pk, proposal_id, request_id, request)
                    or _recover_points_transfer(case.pk, proposal_id, request_id, request))

        response = recover()
        if response is not None:
            return response
        try:
            return protected(self, request, *args, book_enabled=True, **kwargs)
        except WalletBookWritePaused:
            response = recover()
            if response is not None:
                return response
            raise

    def protected(self, request, *args, book_enabled=False, **kwargs):
        lifecycle = getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False)
        if not lifecycle:
            if not book_enabled:
                return method(self, request, *args, **kwargs)
            with transaction.atomic():
                admit_wallet_write()
                current_refund_staff(request.account)
                return method(self, request, *args, **kwargs)
        case = self.get_object()
        proposal_id = request.data.get('proposal_id')
        request_id = request.data.get('client_request_id')
        if not isinstance(proposal_id, int) or not isinstance(request_id, str):
            return method(self, request, *args, **kwargs)
        completed = _completed(case.pk, proposal_id, request_id, request.account.pk)
        if completed and not book_enabled:
            return method(self, request, *args, **kwargs)
        from club_accounts.provider_lifecycle import ProviderLifecycleError
        from engagement.settlement_lifecycle import capture, lock, verify
        from .models import Order
        try:
            accounts = [] if completed else capture(case.order_id)
            with transaction.atomic():
                if book_enabled:
                    admit_wallet_write()
                    current_refund_staff(request.account)
                if completed:
                    return method(self, request, *args, **kwargs)
                lock(accounts)
                lock_payroll_if_enabled()
                Order.objects.select_for_update().get(pk=case.order_id)
                if not _completed(case.pk, proposal_id, request_id, request.account.pk):
                    from .financial_lock import lock_order_money
                    lock_order_money()
                    verify(case.order_id, accounts)
                    from .models import OrderProvider
                    seats = list(OrderProvider.objects.select_for_update().filter(order_id=case.order_id)
                                 .values_list('provider_account_id', 'provider_business_cycle'))
                    cycles = {account.pk: account.business_cycle for account in accounts}
                    order = Order.objects.get(pk=case.order_id)
                    if ((order.provider_account_id and not seats)
                            or any(not account_id or not cycle or cycles.get(account_id) != cycle
                                   for account_id, cycle in seats)):
                        raise ValueError('订单陪玩席位来源周期缺失或已变化')
                return method(self, request, *args, **kwargs)
        except (ProviderLifecycleError, ValueError) as exc:
            raise ValidationError('结算陪玩或推荐人周期已变化，请核对后重试') from exc
    return wrapped
