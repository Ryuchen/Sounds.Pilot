/** Pending markers contain no tokens or form contents. Only a verified receipt
 * can release an uncertain write; closing a dialog is never a failed receipt. */
export type SaasPending = { id: string; operation: string }
export type SaasReceipt = {
  client_request_id: string
  store_slug: string
  status: "APPLIED" | "REJECTED" | "PROCESSING" | "NOT_FOUND"
  message?: string
}
export function readSaasPending(key: string): SaasPending | null {
  try {
    const raw = sessionStorage.getItem(key)
    if (!raw) return null
    const value = JSON.parse(raw)
    if (typeof value.id !== "string" || typeof value.operation !== "string")
      throw new Error("invalid")
    return value
  } catch {
    return { id: "unreadable", operation: "需联系平台核对" }
  }
}
export function rememberSaasPending(key: string, value: SaasPending) {
  try {
    sessionStorage.setItem(key, JSON.stringify(value))
  } catch {
    throw Object.assign(
      new Error("浏览器无法保存请求核对标记，本次未发送，请允许会话存储后重试"),
      { status: 400 }
    )
  }
}
export function clearSaasPending(key: string) {
  sessionStorage.removeItem(key)
}
export function verifySaasReceipt(
  receipt: SaasReceipt,
  store: string,
  id: string
): boolean {
  if (receipt.store_slug !== store || receipt.client_request_id !== id)
    throw new Error("操作回执与当前俱乐部或请求不一致，请联系平台核对")
  return receipt.status === "APPLIED" || receipt.status === "REJECTED"
}

export type ModuleRequestKind = "PURCHASE" | "CUSTOMIZATION"

export type ModuleRequestAvailabilityInput = {
  kind: ModuleRequestKind
  allowedActions?: readonly string[]
  canEdit: boolean
  supported: boolean
  loading: boolean
  error: boolean
  hasContract: boolean
}

export type ModuleRequestAvailability = {
  purchaseEnabled: boolean
  customizationEnabled: boolean
  canSubmit: boolean
  customizationNote: string
  notice: string
}

export function moduleRequestAvailability({
  kind,
  allowedActions,
  canEdit,
  supported,
  loading,
  error,
  hasContract,
}: ModuleRequestAvailabilityInput): ModuleRequestAvailability {
  const ready = hasContract && supported && !loading && !error
  const actions = allowedActions ?? []
  const purchaseAction = actions.includes("REQUEST_PURCHASE")
  const customizationAction = actions.includes("REQUEST_CUSTOMIZATION")
  const purchaseEnabled = canEdit && ready && purchaseAction
  const customizationEnabled = canEdit && ready && customizationAction
  const canSubmit = kind === "PURCHASE" ? purchaseEnabled : customizationEnabled
  const customizationNote =
    canEdit && ready && !customizationAction
      ? "私人定制由平台通过合同办理。"
      : ""
  let notice = ""
  if (ready) {
    if (!canEdit) notice = "当前身份仅可查看，请由俱乐部管理员处理。"
    else if (!purchaseAction && !customizationAction)
      notice = "当前没有可提交的需求类型。"
    else if (!canSubmit)
      notice = "当前所选需求类型不可提交，请选择可用的类型。"
  }
  return {
    purchaseEnabled,
    customizationEnabled,
    canSubmit,
    customizationNote,
    notice,
  }
}
