import {
  mutateAndReload,
  OrderSyncBar,
  schedulePendingOrderRefresh,
  updateProviderStatus,
  useCurrentStore,
  useRealtime,
  useSession,
} from "@pilot/shared"
import { RefreshCw } from "lucide-react"
import { useCallback, useEffect, useRef, useState } from "react"
import { Link, useSearchParams } from "react-router"
import { SearchField } from "@/components/SearchField"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import {
  FilterBar,
  LoadState,
  Notice,
  PageHeader,
  Pager,
  SnapshotGate,
} from "@/components/provider-ui"
import {
  api,
  message,
  uncertain,
  useLoad,
  useRefresh,
  useViewGuard,
} from "@/lib/provider"
import { OrderActionConfirmDialog } from "./OrderActionConfirmDialog"
import { OrdersSidebar } from "./OrdersSidebar"
import { ProviderOrderCard } from "./ProviderOrderCard"
import { ProviderOrderDetail } from "./ProviderOrderDetail"
import { ProviderWorkbenchOverview } from "./ProviderWorkbenchOverview"
import {
  buildOrderListRequest,
  filterPendingPoolOrders,
  ORDER_TABS,
  resolveOrderTab,
} from "./order-helpers"
import type { Order, OrderPage, Reservation, Stats } from "./order-types"
import { useProviderOrderActions } from "./useProviderOrderActions"

export function OrdersPage() {
  const store = useCurrentStore()
  const guardView = useViewGuard()
  const session = useSession("provider")
  const [params, setParams] = useSearchParams()
  const [tab, setTab] = useState("pending")
  // 订单标签可能来自地址栏而不是有效标签：直接按有效标签读取和展示，不需要 effect 回写 state。
  const activeTab = resolveOrderTab(tab)
  const [page, setPage] = useState(1)
  const [search, setSearch] = useState("")
  const [query, setQuery] = useState("")
  const [backgroundLoads, setBackgroundLoads] = useState(0)
  const [manualRefreshing, setManualRefreshing] = useState(false)
  const [detailId, setDetailId] = useState<number | null>(null)
  const detailReturnFocusRef = useRef<HTMLElement | null>(null)
  const pendingDetailFocusRef = useRef(false)
  const focus = params.get("order")
  const addonPaymentId = Number(params.get("addon_payment_id")) || null
  const addonProposalId = Number(params.get("addon_proposal_id")) || null
  const [availabilityBusy, setAvailabilityBusy] = useState(false)
  const [notice, setNotice] = useState("")

  const data = useLoad(async (): Promise<OrderPage> => {
    const req = buildOrderListRequest({ focus, activeTab, page, query })
    if (req.kind === "focus") {
      return {
        list: [await api<Order>(req.path)],
        total: 1,
        page: 1,
        page_size: 20,
      }
    }
    if (req.kind === "pool") {
      return {
        list: await api<Order[]>(req.path),
        total: 0,
        page: 1,
        page_size: 20,
      }
    }
    return api<OrderPage>(req.path)
  }, [focus, activeTab, page, query, store.slug, session.revision])

  // 首屏是否已读到订单：直接由读取结果派生（一读到就不再回落），不需要 effect 回写。
  const pageReady = data.data != null
  const { reload: reloadData } = data
  const reloadOrderList = useCallback(async () => {
    setBackgroundLoads((count) => count + 1)
    try {
      await reloadData()
    } finally {
      setBackgroundLoads((count) => Math.max(0, count - 1))
    }
  }, [reloadData])

  const stats = useLoad(() => api<Stats>("/users/provider-stats/"))
  const providerProfile = useLoad(() =>
    api<{ is_verified: boolean }>("/users/escorts/me/"),
  )

  const {
    action,
    file,
    setFile,
    recording,
    setRecording,
    recordingBusy,
    setRecordingBusy,
    partner,
    setPartner,
    teammates,
    teammateLoading,
    teammateError,
    busy,
    recovery,
    open,
    submit,
    reverify,
    close,
  } = useProviderOrderActions({
    availabilityBusy,
    dataLoading: data.loading,
    dataError: data.error,
    reloadAll: () => Promise.all([data.reload(), stats.reload()]),
    guardView,
    setDetailId,
    setNotice,
  })

  useEffect(() => {
    if (focus || activeTab === "pending") return
    const timer = window.setTimeout(() => {
      setPage(1)
      setQuery(search.trim())
    }, 250)
    return () => window.clearTimeout(timer)
  }, [search, activeTab, focus])

  useEffect(() => {
    if (detailId != null || !pendingDetailFocusRef.current) return
    pendingDetailFocusRef.current = false
    const target = detailReturnFocusRef.current
    detailReturnFocusRef.current = null
    if (!target) return
    const timer = window.setTimeout(() => {
      if (target.isConnected) target.focus()
    }, 0)
    return () => window.clearTimeout(timer)
  }, [detailId])

  function selectOrderDetail(orderId: number) {
    if (detailId == null && typeof document !== "undefined") {
      detailReturnFocusRef.current =
        document.activeElement instanceof HTMLElement
          ? document.activeElement
          : null
    }
    setDetailId(orderId)
  }

  function closeOrderDetail() {
    pendingDetailFocusRef.current = true
    setDetailId(null)
  }

  const visibleOrders =
    activeTab === "pending" && !focus
      ? filterPendingPoolOrders(data.data?.list || [], search)
      : data.data?.list || []
  const hasOrderSearch =
    !focus && Boolean((activeTab === "pending" ? search : query).trim())
  const inPool = !focus && activeTab === "pending"

  function selectOrderTab(value: string) {
    setParams({})
    setSearch("")
    setQuery("")
    setPage(1)
    setTab(resolveOrderTab(value))
  }

  async function setAvailability(next: "AVAILABLE" | "OFFLINE") {
    if (availabilityBusy || busy || stats.loading || stats.error || !stats.data) {
      return
    }
    const current = guardView()
    setAvailabilityBusy(true)
    setNotice("")
    try {
      const result = await mutateAndReload({
        role: "provider",
        isCurrent: current,
        mutate: () => updateProviderStatus(next),
        reload: () => Promise.all([stats.reload(), data.reload()]),
      })
      if (result.stale) return
      setNotice(
        result.error
          ? uncertain(result.error)
            ? "接单状态结果未确认，请刷新核对。"
            : message(result.error)
          : result.reloadError
            ? "接单状态已保存，列表未完成刷新，请重试核对。"
            : next === "AVAILABLE"
              ? "已恢复接单"
              : "已暂停接单，已有订单不受影响",
      )
    } catch (cause) {
      if (current()) setNotice(message(cause))
    } finally {
      setAvailabilityBusy(false)
    }
  }

  const upcoming = useLoad(async () => {
    const pages = await Promise.all(
      ["pending", "confirmed"].map((status) =>
        api<{ items: Reservation[] }>(
          `/orders/reservations/?role=provider&status=${status}&sort_start=asc&page_size=2`,
        ),
      ),
    )
    return pages
      .flatMap((p) => p.items)
      .sort(
        (left, right) =>
          new Date(left.start_time).getTime() -
          new Date(right.start_time).getTime(),
      )
      .slice(0, 2)
  })

  useRealtime("provider", (event) => {
    if (event.type === "reservation_status_update" && !busy) {
      void upcoming.reload().catch(() => {})
    }
  })

  useRefresh(async () => {
    if (!busy) await reloadOrderList()
  }, ["order_status_update", "site_message_update"])

  useEffect(
    () =>
      schedulePendingOrderRefresh(
        "provider",
        data.data?.list || [],
        async () => {
          if (!busy) await reloadOrderList()
        },
        guardView(),
      ),
    [data.data, busy, focus, activeTab, page, query, reloadOrderList, guardView],
  )

  return (
    <div className="space-y-6">
      <PageHeader title="接单工作台">
        <Button variant="outline" className="h-11 rounded-[8px]" asChild>
          <Link to="/staff-auditions">代派试音</Link>
        </Button>
        <Button
          variant="outline"
          size="icon"
          className="size-11 rounded-[8px]"
          aria-label="刷新陪玩订单"
          disabled={manualRefreshing || (!pageReady && data.loading)}
          onClick={() => {
            setManualRefreshing(true)
            void Promise.all([
              data.reload(),
              stats.reload(),
              providerProfile.reload(),
            ])
              .catch(() => {})
              .finally(() => setManualRefreshing(false))
          }}
        >
          <RefreshCw
            className={`size-4 ${manualRefreshing || (!pageReady && data.loading) ? "animate-spin" : ""}`}
          />
        </Button>
      </PageHeader>
      <Notice>{notice}</Notice>
      <div className="pilot-role-scope">
        <strong>本人接单与履约</strong>
        <span>客服派单与公开接单统一追踪 · 提交报名后等待分配结果</span>
      </div>
      <OrderSyncBar
        loading={data.loading}
        error={data.error}
        snapshot={data.data}
        reload={data.reload}
      />
      <SnapshotGate
        loading={!pageReady && data.loading}
        error={pageReady ? "" : data.error}
        hasData={pageReady || data.data != null}
        reload={() => data.reload().catch(() => {})}
      >
        <ProviderWorkbenchOverview
          nickname={session.user?.nickname}
          username={session.user?.username}
          isVerified={providerProfile.data?.is_verified}
          statsData={stats.data}
          statsLoading={stats.loading}
          statsError={stats.error}
          reloadStats={stats.reload}
          busy={busy}
          availabilityBusy={availabilityBusy}
          onAvailabilityChange={(next) => void setAvailability(next)}
        />
        <section>
          <FilterBar
            ariaLabel="订单状态"
            columns={5}
            items={ORDER_TABS.map((item) => ({
              value: item.id,
              label: item.label,
            }))}
            value={!focus ? activeTab : ""}
            onChange={selectOrderTab}
          />
          {!focus && (
            <SearchField
              className="mt-3"
              value={search}
              onValueChange={setSearch}
              placeholder={
                activeTab === "pending"
                  ? "搜索订单号、服务或老板"
                  : "搜索订单号"
              }
              ariaLabel="搜索陪玩订单"
            />
          )}
        </section>
        <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,1fr)_280px]">
          <section aria-label="陪玩订单列表" aria-busy={data.loading}>
            <div className="mb-3 flex items-center justify-between gap-3">
              <div>
                <h2 className="text-base font-semibold">
                  {focus
                    ? "关联订单"
                    : ORDER_TABS.find((item) => item.id === activeTab)?.label ||
                      "我的订单"}
                </h2>
                {data.data && (
                  <p className="mt-1 text-xs text-muted-foreground">
                    {activeTab === "pending" && !focus
                      ? visibleOrders.length
                      : data.data.total}{" "}
                    笔订单
                  </p>
                )}
              </div>
              <Badge variant="outline">北京时间</Badge>
            </div>
            <LoadState
              hasData={data.data != null}
              loading={
                data.loading && (backgroundLoads === 0 || data.data == null)
              }
              error={data.error}
              reload={() => data.reload().catch(() => {})}
              empty={!visibleOrders.length}
              emptyTitle={
                hasOrderSearch
                  ? "没有匹配的订单"
                  : inPool
                    ? "暂时没有可接订单"
                    : "当前没有订单"
              }
              emptyDescription={
                hasOrderSearch
                  ? "清除搜索词可查看当前状态的订单。"
                  : inPool
                    ? "新派发的订单会出现在这里，也可以先查看已接订单。"
                    : "可以前往抢单池查看可报名或接单的订单。"
              }
              emptyAction={
                <Button
                  variant="outline"
                  className="h-11"
                  onClick={() =>
                    selectOrderTab(
                      hasOrderSearch ? tab : inPool ? "grabbed" : "pending",
                    )
                  }
                >
                  {hasOrderSearch
                    ? "清除搜索词"
                    : inPool
                      ? "查看已接订单"
                      : "前往抢单池"}
                </Button>
              }
            >
              <div className="grid gap-4">
                {visibleOrders.map((order) => (
                  <ProviderOrderCard
                    key={order.id}
                    order={order}
                    userId={session.user?.id}
                    statsData={stats.data}
                    busy={busy}
                    onSelectDetail={selectOrderDetail}
                    onOpenAction={(kind, targetOrder, application) =>
                      void open(kind, targetOrder, application)
                    }
                  />
                ))}
              </div>
            </LoadState>
            {tab !== "pending" && !focus && (
              <div className="mt-4">
                <Pager
                  page={page}
                  total={data.data?.total || 0}
                  change={setPage}
                  disabled={data.loading}
                />
              </div>
            )}
          </section>
          <OrdersSidebar
            upcomingData={upcoming.data}
            upcomingLoading={upcoming.loading}
            upcomingError={upcoming.error}
            reloadUpcoming={upcoming.reload}
          />
        </div>
      </SnapshotGate>
      {detailId != null && (
        <ProviderOrderDetail
          key={`${detailId}:${addonPaymentId || ""}:${addonProposalId || ""}`}
          orderId={detailId}
          onClose={closeOrderDetail}
          onComplete={(order) => void open("complete", order, undefined, true)}
          onChanged={() => data.reload()}
          addonPaymentId={addonPaymentId}
          addonProposalId={addonProposalId}
        />
      )}
      <OrderActionConfirmDialog
        action={action}
        busy={busy}
        teammateLoading={teammateLoading}
        teammateError={teammateError}
        teammates={teammates}
        partner={partner}
        onPartnerChange={setPartner}
        recording={recording}
        recordingBusy={recordingBusy}
        onRecordingChange={setRecording}
        onRecordingBusyChange={setRecordingBusy}
        file={file}
        onFileChange={setFile}
        recovery={recovery}
        onRead={() => void reverify()}
        onClose={close}
        onConfirm={() => void submit()}
      />
    </div>
  )
}
