export type ReportQueryAction = "change" | "reset-page" | "reload" | "ignore"

export function resolveReportQueryAction(input: {
  next: Record<string, unknown>
  current: Record<string, unknown>
  page: number
  loading: boolean
  reloadPending: boolean
}): ReportQueryAction {
  if (JSON.stringify(input.next) !== JSON.stringify(input.current))
    return "change"
  // 相同条件先回第一页，避免 reload 后再因翻页多发一次旧页请求。
  if (input.page !== 1) return "reset-page"
  if (input.loading || input.reloadPending) return "ignore"
  return "reload"
}
