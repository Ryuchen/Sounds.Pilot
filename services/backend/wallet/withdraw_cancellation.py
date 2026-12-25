"""Owner cancellation before the store's initial review."""
from rest_framework.views import APIView
from django.conf import settings
from club_accounts.models import ClubAccount
from club_accounts.permissions import IsClubAccountAuthenticated
from stores.db import transaction
from .book_write_gate import admit_wallet_write
from .models import WithdrawRequest
from .money import LEGACY_COIN_UNITS
from .receipts import fund_success, recover_withdrawal_result
from .services import claim_fund_write, get_wallet
from common.api_envelope import error_from_status


class WithdrawCancelView(APIView):
    permission_classes = [IsClubAccountAuthenticated]
    throttle_scope = 'wallet_write'

    @recover_withdrawal_result('withdraw.cancel')
    def post(self, request, pk):
        if request.account.account_type != ClubAccount.AccountType.PROVIDER:
            return error_from_status(403, '仅陪玩本人可取消提现')
        key = request.data.get('client_request_id')
        if not isinstance(key, str) or not key.strip() or len(key) > 64:
            return error_from_status(400, '缺少有效的请求编号')
        with transaction.atomic():
            admit_wallet_write()
            if getattr(settings, 'PROVIDER_LIFECYCLE_INTEGRATION_ENABLED', False):
                from club_accounts.provider_lifecycle import ProviderLifecycleError, lock_provider_operation
                try:
                    lock_provider_operation(request.account)
                except ProviderLifecycleError:
                    return error_from_status(503, '陪玩账号状态暂不可核验，请联系客服')
                # Authentication may have completed before a concurrent
                # retirement acquired the exclusive lifecycle lock. Never
                # release an old request into a later membership cycle.
                if not ClubAccount.objects.filter(pk=request.account.pk,
                        account_type=ClubAccount.AccountType.PROVIDER,
                        license_membership_active=True,
                        business_cycle=request.account.business_cycle).exists():
                    return error_from_status(409, '陪玩账号周期已变化，请重新登录核对')
            row = WithdrawRequest.objects.select_for_update().filter(pk=pk, account=request.account).first()
            if row is None:
                return error_from_status(404, '提现申请不存在')
            from .withdraw_lifecycle import matches_cycle
            if not matches_cycle(row):
                return error_from_status(409, '提现申请账号周期待核对')
            if row.workflow_version != 2:
                return error_from_status(409, '历史提现须由工作人员核实付款状态后处理')
            if row.status != WithdrawRequest.Status.PENDING:
                return error_from_status(409, '已进入审核或已处理，请联系工作人员核实')
            # 初审认领后只能由工作人员核实未付再取消，本人取消须在写入资金前拦下。
            if row.claimed_by_account_id:
                return error_from_status(409, '提现已由客服认领初审，请由工作人员核实未付后取消')
            wallet = get_wallet(account_id=row.account_id, user_id=row.user_id, for_update=True, create=False)
            allowed, reason = claim_fund_write(account=request.account, request_id=key,
                scope='withdraw.cancel', fingerprint=str(row.pk))
            if not allowed:
                return error_from_status(409, reason)
            from .withdraw_release import release_locked
            try:
                release_locked(row, wallet, actor_kind='OWNER', actor_account=request.account, reason='陪玩本人取消')
            except ValueError as exc:
                transaction.set_rollback(True)
                return error_from_status(409, str(exc))
            row.status = WithdrawRequest.Status.CANCELLED
            row.save(update_fields=['status', 'updated_at'])
            result_data = {'id': row.pk, 'status': row.status, 'balance': wallet.balance}
            if wallet.coin_units_per_coin != LEGACY_COIN_UNITS:
                result_data['coin_units_per_coin'] = wallet.coin_units_per_coin
            result = fund_success(request, 'withdraw.cancel', msg='提现已取消，余额已解冻', data=result_data)
            from .withdraw_notifications import withdrawal_message
            withdrawal_message(row, 'owner_cancelled')
            from .notifier import notify_wallet_update, notify_withdraw_update
            transaction.on_commit(lambda: notify_wallet_update(wallet))
            transaction.on_commit(lambda: notify_withdraw_update(row))
        return result
