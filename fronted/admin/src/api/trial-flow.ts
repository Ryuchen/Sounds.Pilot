import { reviewedFundRequest, request } from "./request"
import { TRIAL_ADMIN_WALLET_PATHS, type TrialAdminGiftDecision, type TrialAdminWalletAdjust } from "@pilot/shared"

export function adjustWallet(walletId: number | string, payload: TrialAdminWalletAdjust) {
  return reviewedFundRequest(`/admin${TRIAL_ADMIN_WALLET_PATHS.adjust(walletId)}`, {
    amount: payload.amount,
    balance_kind: payload.balance_kind,
    remark: payload.remark,
    ...(payload.coin_units_per_coin != null ? { coin_units_per_coin: payload.coin_units_per_coin } : {}),
    client_request_id: payload.client_request_id,
  }, "capture")
}

export function giftDecision(recordId: number | string, payload: TrialAdminGiftDecision) {
  return request({
    url: TRIAL_ADMIN_WALLET_PATHS.giftDecision(recordId),
    method: "POST",
    data: {
      decision: payload.decision,
      ...(payload.reason ? { reason: payload.reason } : {}),
    },
  })
}