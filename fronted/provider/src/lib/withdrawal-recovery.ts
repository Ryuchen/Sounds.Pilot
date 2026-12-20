import { COIN_UNIT, HUNDREDTH_COIN_UNIT, fundRequest, listCoordinatedPendingFundRequests,
  retryPendingFundRequest, type CoinUnitsPerCoin, type PendingFundRequest } from "@pilot/shared"

const applyPath = "/wallet/withdraw/"
const cancelPath = /^\/wallet\/withdraw\/([1-9]\d*)\/cancel\/$/

type WithdrawalResult = {
  id?: number
  status?: string
  request?: { id: number; amount: number; actual_amount: number; coin_units_per_coin?: CoinUnitsPerCoin;
    payout_fen?: number; retained_hundredths?: number }
}

export type PendingWithdrawal = { original: PendingFundRequest } & (
  { kind: "apply"; amount: number; payoutFen: number; units: CoinUnitsPerCoin }
  | { kind: "cancel"; rowId: number }
)

const positiveInteger = (value: unknown): value is number =>
  typeof value === "number" && Number.isSafeInteger(value) && value > 0

const coordinated = { keepOriginalOnFailure: true, coordinateAcrossTabs: true }

function acceptsApplication(data: WithdrawalResult, payload: Record<string, unknown>) {
  const request = data?.request
  return positiveInteger(request?.id) && request?.amount === payload.amount
    && request.actual_amount === payload.expected_actual_amount
    && (request.coin_units_per_coin ?? COIN_UNIT) === (payload.coin_units_per_coin ?? COIN_UNIT)
    && (payload.coin_units_per_coin !== HUNDREDTH_COIN_UNIT
      || (request.payout_fen === payload.expected_payout_fen
        && request.retained_hundredths === payload.expected_retained_hundredths))
}

function acceptsCancellation(data: WithdrawalResult, rowId: number) {
  return data?.id === rowId && data.status === "CANCELLED"
}

export function submitWithdrawal(payload: Record<string, unknown>) {
  return fundRequest<WithdrawalResult>("provider", applyPath, payload, {
    ...coordinated, acceptsResult: data => acceptsApplication(data, payload),
  })
}

export function cancelWithdrawal(rowId: number) {
  return fundRequest<WithdrawalResult>("provider", `${applyPath}${rowId}/cancel/`, {}, {
    ...coordinated, acceptsResult: data => acceptsCancellation(data, rowId),
  })
}

export async function readPendingWithdrawals(): Promise<PendingWithdrawal[]> {
  const pending = await listCoordinatedPendingFundRequests("provider", path => path === applyPath || cancelPath.test(path))
  return pending.flatMap((original): PendingWithdrawal[] => {
    const { path, payload } = original
    const fields = Object.keys(payload)
    if (path === applyPath) {
      const { amount, withdrawal_account_id, expected_payee_version, expected_tax_rate,
        expected_tax_amount, expected_actual_amount, expected_config_version, coin_units_per_coin,
        expected_payout_fen, expected_retained_hundredths } = payload
      const precise = coin_units_per_coin === HUNDREDTH_COIN_UNIT
      const units = precise ? HUNDREDTH_COIN_UNIT : COIN_UNIT
      if ((!precise && coin_units_per_coin !== undefined) || fields.length !== (precise ? 10 : 7)
        || !positiveInteger(amount) || amount > (precise ? 21_474_836_470 : 2_147_483_647)
        || !positiveInteger(withdrawal_account_id) || !positiveInteger(expected_payee_version)
        || typeof expected_tax_rate !== "number" || !Number.isInteger(expected_tax_rate) || expected_tax_rate < 0 || expected_tax_rate > 100
        || typeof expected_tax_amount !== "number" || !Number.isInteger(expected_tax_amount) || expected_tax_amount < 0
        || !positiveInteger(expected_actual_amount) || expected_tax_amount + expected_actual_amount !== amount
        || typeof expected_config_version !== "string" || !/^[a-f0-9]{64}$/.test(expected_config_version)) return []
      const payoutFen = precise ? expected_payout_fen : expected_actual_amount
      if (!positiveInteger(payoutFen)) return []
      if (precise && (typeof expected_retained_hundredths !== "number"
        || !Number.isInteger(expected_retained_hundredths) || expected_retained_hundredths < 0
        || expected_retained_hundredths > 9 || expected_actual_amount !== payoutFen * 10 + expected_retained_hundredths)) return []
      return [{ kind: "apply", amount, payoutFen, units, original }]
    }
    const rowId = Number(cancelPath.exec(path)?.[1])
    return fields.length === 0 && positiveInteger(rowId) ? [{ kind: "cancel", rowId, original }] : []
  })
}

export async function retryPendingWithdrawal(pending: PendingWithdrawal): Promise<number> {
  const result = await retryPendingFundRequest<WithdrawalResult>("provider", pending.original, data =>
    pending.kind === "apply"
      ? acceptsApplication(data, pending.original.payload)
      : acceptsCancellation(data, pending.rowId), coordinated)
  return pending.kind === "apply" ? result.request!.id : pending.rowId
}
