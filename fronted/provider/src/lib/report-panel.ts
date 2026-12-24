const EXISTING_REPORT_REFUSAL =
  "订单已退款或未支付，无法创建报单；已有报单可在报单记录中查看"
const EXISTING_REPORT_CREATE_BLOCK = "订单已退款或未支付，无法创建报单"
const PARTIAL_REFUND_REPORT_EXISTING =
  "订单已部分退款，请在报单记录中查看已有报单"

export function getFocusedOrderReportEntryNotice({
  reportEntry,
  hasExistingReport,
}: {
  reportEntry?: { available: boolean; reason: string } | null
  hasExistingReport: boolean
}): string {
  if (!reportEntry || reportEntry.available) return ""
  if (
    hasExistingReport &&
    reportEntry.reason === PARTIAL_REFUND_REPORT_EXISTING
  ) {
    return ""
  }
  if (hasExistingReport && reportEntry.reason === EXISTING_REPORT_REFUSAL) {
    return EXISTING_REPORT_CREATE_BLOCK
  }
  return reportEntry.reason || "当前不可创建报单"
}

export function getFocusedOrderReportPanel({
  loading,
  error,
  reportEntry,
}: {
  loading: boolean
  error: string
  reportEntry?: { available: boolean; reason: string } | null
}): { kind: "loading" | "error" | "ready"; message: string; canCreate: boolean } {
  if (loading)
    return {
      kind: "loading",
      message: "正在核对本订单报单资格…",
      canCreate: false,
    }
  if (error) return { kind: "error", message: error, canCreate: false }
  if (!reportEntry)
    return {
      kind: "ready",
      message: "核对订单后可创建报单。",
      canCreate: false,
    }
  if (reportEntry.available)
    return {
      kind: "ready",
      message: "核对订单后可创建报单。",
      canCreate: true,
    }
  return {
    kind: "ready",
    message: reportEntry.reason || "当前不可创建报单。",
    canCreate: false,
  }
}
