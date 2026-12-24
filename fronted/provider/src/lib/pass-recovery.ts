import {
  ApiError, fundRequest, getSession, getStoreSlug, listCoordinatedPendingFundRequests,
  sessionChangedError, updateFundMarker, type PendingFundRequest,
} from "@pilot/shared"
import { client } from "./api"

export const passPath = "/users/provider-pass/"
const refundPath = /^\/users\/provider-pass\/([1-9]\d*)\/refund\/$/
const pendingChanged = () => new ApiError("原请求号已变化，请重新读取待核记录。", 409)

export const readPendingPassRequests = () =>
  listCoordinatedPendingFundRequests("provider", path => path === passPath || refundPath.test(path))

function currentLogin() {
  const store = getStoreSlug(), revision = getSession("provider").revision
  return () => {
    if (getStoreSlug() !== store || getSession("provider").revision !== revision) throw sessionChangedError()
  }
}

export async function submitPass(payload: Record<string, unknown>, purchaseId?: number) {
  const checkLogin = currentLogin()
  const pending = await readPendingPassRequests()
  checkLogin()
  if (pending.length) throw new ApiError("原操作结果待核对，请按原请求号查回。", 409)
  const path = purchaseId === undefined ? passPath : `${passPath}${purchaseId}/refund/`
  await fundRequest<{
    purchase_id?: number; refund_id?: number; active_tier?: string; expires_at?: string;
    history?: { id: number; tier: string; expires_at: string }[]
  }>("provider", path, payload, {
    coordinateAcrossTabs: true, rejectExistingRequest: true,
    acceptsResult: data => purchaseId === undefined
      ? data?.active_tier === payload.tier && !!data?.expires_at && Array.isArray(data.history)
        && data.history.some(row => row.tier === payload.tier && row.expires_at === data.expires_at && row.id > 0)
      : data?.purchase_id === purchaseId && Number.isSafeInteger(data.refund_id) && data.refund_id! > 0,
  })
}

export async function resolvePassRequest(original: PendingFundRequest) {
  const checkLogin = currentLogin()
  const pending = await readPendingPassRequests()
  checkLogin()
  if (!pending.some(item => item.key === original.key && item.requestId === original.requestId)) throw pendingChanged()
  const match = refundPath.exec(original.path)
  const operation = match ? "refund" : "purchase"
  const result = await client.post<{
    status: string; operation: string; client_request_id: string; purchase_id?: number
  }>(passPath + "resolve/", {
    operation, client_request_id: original.requestId,
    ...(match ? { purchase_id: Number(match[1]) } : {}),
    payload: { ...original.payload, client_request_id: original.requestId },
  })
  if (result?.status !== "COMMITTED" || result.operation !== operation || result.client_request_id !== original.requestId
      || !Number.isSafeInteger(result.purchase_id) || result.purchase_id! <= 0
      || (match && result.purchase_id !== Number(match[1]))) return null

  await updateFundMarker(original.key, canonical => {
    checkLogin()
    const mirror = localStorage.getItem(original.key)
    if ((canonical && canonical !== original.requestId) || (mirror && mirror !== original.requestId)) throw pendingChanged()
    if (mirror === original.requestId) localStorage.removeItem(original.key)
    return { id: null, value: undefined }
  })
  checkLogin()
  return result.purchase_id!
}
