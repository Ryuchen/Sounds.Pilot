/**
 * 审核类弹窗（提现处理、报单审核）提交失败后，是否属于「结果待核对」。
 *
 * 判定口径与 pages/orders/order-helpers.ts 的 isUnknownNetworkOrServerError 一致：
 * 没有状态码（网络中断）或 5xx 视为结果未知；另外把 408（超时）与 429（限流）也算作未知，
 * 因为这两种情况下服务端可能已经受理。400/403/404/409 等明确业务拒绝不算未知，
 * 用户修正后应能继续提交，不锁死按钮。
 */
export function isReviewOutcomeUnknown(error: unknown): boolean {
  const status = (error as { status?: number } | null | undefined)?.status
  if (!status || status >= 500) return true
  return status === 408 || status === 429
}
