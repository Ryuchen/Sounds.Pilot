export type PlatformOverviewNotice = {
  tone: "info" | "warning" | "danger"
  message: string
  detail?: string
  retry?: boolean
}

export type PlatformOverviewWithdrawalRead = { status?: string }

export type PlatformOverviewStoreCounts = {
  orders: number
  bosses: number
  providers: number
  paid_withdrawals?: PlatformOverviewWithdrawalRead | null
}

export type PlatformOverviewStoreRead<
  Counts = { paid_withdrawals?: PlatformOverviewWithdrawalRead | null },
> = {
  status: string
  counts: Counts | null
}

export type PlatformOverviewStore =
  PlatformOverviewStoreRead<PlatformOverviewStoreCounts> & {
    slug: string
    name: string
    read_at: string | null
  }

export type PlatformOverviewAggregate = {
  complete: boolean
  generated_at: string
  partial_totals: { orders: number; bosses: number; providers: number } | null
  stores: PlatformOverviewStore[]
}

export function platformOverviewNotice(
  stores: readonly PlatformOverviewStoreRead[],
  complete: boolean,
): PlatformOverviewNotice | null {
  if (!stores.length) {
    return {
      tone: "info",
      message: "当前授权范围内暂无俱乐部。",
    }
  }
  const isReadable = (row: PlatformOverviewStoreRead) =>
    row.status === "OK" && row.counts != null
  const isNotActive = (row: PlatformOverviewStoreRead) =>
    row.status === "NOT_ACTIVE" || row.status === "NOT_INITIALIZED"
  const readable = stores.filter(isReadable)
  const unavailable = stores.filter(
    (row) => !isReadable(row) && !isNotActive(row),
  ).length
  const notActive = stores.filter(isNotActive).length
  if (!readable.length) {
    if (unavailable > 0) {
      return {
        tone: "danger",
        message:
          unavailable === stores.length
            ? "俱乐部数据暂不可用，暂时无法汇总，请稍后重试。"
            : "部分俱乐部未取得数据，且暂无可读取俱乐部，暂时无法汇总。",
        retry: true,
      }
    }
    return {
      tone: "info",
      message: "全部俱乐部未营业或未初始化，暂无业务数据可汇总。",
    }
  }
  if (!complete) {
    const allCoreReadable = stores.every(isReadable)
    if (allCoreReadable) {
      const withdrawalPending = stores.some(
        (row) => row.counts?.paid_withdrawals?.status !== "OK",
      )
      return {
        tone: "warning",
        message: withdrawalPending
          ? "各俱乐部业务数量已完整读取；部分提现明细待核对。"
          : "各俱乐部业务数量已完整读取；部分汇总状态待核对。",
      }
    }
    if (unavailable > 0) {
      return {
        tone: "warning",
        message: "部分俱乐部未取得数据，合计仅含已读取俱乐部。",
        ...(notActive > 0
          ? { detail: "另有俱乐部未营业或未初始化，不计入已读取合计。" }
          : {}),
        retry: true,
      }
    }
    return {
      tone: "info",
      message: "部分俱乐部未营业或未初始化，合计仅含已读取俱乐部。",
    }
  }
  return null
}
