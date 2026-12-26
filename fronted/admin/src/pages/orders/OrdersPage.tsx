import { OrderSyncBar } from "@pilot/shared"
import { useState } from "react"
import { useSearchParams } from "react-router"
import { toast } from "sonner"
import { errorMessage, request } from "@/api/request"
import RoomCompletionRequests from "@/components/RoomCompletionRequests"
import RoomObjections from "@/components/RoomObjections"
import {
  DataPageState,
  DataTable,
  Feedback,
  Pagination,
  RefreshButton,
  useList,
  useLiveReload,
  useLoad,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import { ArrowDown, Clock3, Headphones } from "@/components/ui/icons"
import { useAdminAuth } from "@/lib/auth"
import { canExportOrders, downloadOrderExport } from "@/lib/order-export"
import {
  NegotiationExecutionDialog,
} from "@/pages/NegotiationExecution"
import {
  NegotiationProposalEditor,
} from "@/pages/NegotiationProposal"
import OrderConfig from "@/pages/OrderConfig"
import DispatchDialog from "@/pages/OrderDispatch"
import OrderMessages from "@/pages/OrderMessages"
import { RecordHeading as PageHeader } from "@/pages/OrderRecordVisual"
import RefundDialog from "@/pages/OrderRefund"
import { NegotiationCaseDialog } from "./NegotiationCaseDialog"
import { AssignDialog } from "./OrderAssignDialog"
import { buildOrderColumns } from "./OrderColumns"
import { OrderDetail } from "./OrderDetailDialog"
import { OrderFiltersBar } from "./OrderFiltersBar"
import { OrderAction } from "./OrderLifecycleActionDialog"
import { TransferDialog } from "./OrderTransferDialog"
import {
  countActiveOrderFilters,
  orderQuery,
  type OrderOperation,
} from "./order-helpers"

export default function OrdersPage() {
  const [searchParams, setSearchParams] = useSearchParams()
  // 查询条件与筛选草稿都跟着地址参数走：参数没变就保留用户正在编辑的草稿。
  const paramsKey = searchParams.toString()
  const [queryState, setQueryState] = useState<{ key: string; value: Row }>(() => ({
    key: paramsKey,
    value: Object.fromEntries(searchParams.entries()),
  }))
  const query =
    queryState.key === paramsKey
      ? queryState.value
      : Object.fromEntries(searchParams.entries())
  const setQuery = (value: Row) => setQueryState({ key: paramsKey, value })
  const [draftState, setDraftState] = useState<{ key: string; value: Row }>({
    key: paramsKey,
    value: query,
  })
  const draft = draftState.key === paramsKey ? draftState.value : query
  const setDraft = (value: Row | ((current: Row) => Row)) =>
    setDraftState({
      key: paramsKey,
      value: typeof value === "function" ? value(draft) : value,
    })
  const filters = orderQuery(query)
  const list = useList("orders", filters)
  const auth = useAdminAuth()
  const [exporting, setExporting] = useState(false)
  const exportOrders = async () => {
    if (exporting) return
    setExporting(true)
    try {
      const { blob, filename } = await downloadOrderExport(filters)
      const href = URL.createObjectURL(blob)
      try {
        const link = document.createElement("a")
        link.href = href
        link.download = filename
        link.hidden = true
        document.body.appendChild(link)
        link.click()
        link.remove()
      } finally {
        setTimeout(() => URL.revokeObjectURL(href), 0)
      }
      toast.success("订单文件已生成，请查看浏览器下载")
    } catch (error) {
      toast.error(errorMessage(error))
    } finally {
      setExporting(false)
    }
  }
  const listScope = JSON.stringify([
    auth.revision,
    filters,
    list.page,
    list.pageSize,
  ])
  // useList 会在 effect 里清掉上一次的响应，筛选条件变化的这一帧也按读取中呈现。
  const shownScope = listScope
  const result =
    shownScope === listScope
      ? list
      : { ...list, data: null, rows: [], loading: true, error: "" }
  const capacity = useLoad(
    async () => (await request<Row>({ url: "/config/provider-capacity/" })).data,
  )
  const grabWindow = useLoad(
    async () => (await request<Row>({ url: "/config/grab-window/" })).data,
  )
  const [detailIdState, setDetailId] = useState<number | null>(
    Number(searchParams.get("detail")) || null,
  )
  // 详情弹窗跟着地址参数走：参数里带 detail 时以参数为准，否则用用户点开的那一条。
  const detailId = Number(searchParams.get("detail")) || detailIdState
  const [operation, setOperationState] = useState<OrderOperation | null>(null)
  const setOperation = (value: OrderOperation | null) =>
    setOperationState(value)
  const quickDispatchRequested = searchParams.get("dispatch") === "quick"
  const canDispatch = auth.hasPerm("order:dispatch")
  // 带 dispatch=quick 打开时直接进入派单：地址参数只登记一次，用户关掉后不再自动弹出。
  const [quickDispatchHandled, setQuickDispatchHandled] = useState(false)
  const orderOperation =
    quickDispatchRequested && canDispatch && !quickDispatchHandled
      ? { kind: "dispatch" }
      : operation
  const closeOrderOperation = () => setOperation(null)
  useLiveReload(result.reload)
  const closeOperation = () => {
    if (quickDispatchRequested) setQuickDispatchHandled(true)
    setOperation(null)
    if (searchParams.has("dispatch")) {
      const next = new URLSearchParams(searchParams)
      next.delete("dispatch")
      setSearchParams(next, { replace: true })
    }
  }
  const afterMutation = () => {
    void result.reload()
    closeOperation()
  }
  const filterCount = countActiveOrderFilters(draft)
  const hasActiveFilters = Object.entries(filters).some(
    ([key, value]) =>
      key !== "page" &&
      key !== "page_size" &&
      (typeof value === "string"
        ? value.trim() !== ""
        : value != null && value !== false),
  )

  return (
    <DataPageState
      loading={result.loading}
      hasSnapshot={!!result.data}
      error={result.error}
      retry={result.reload}
      skeleton="orders"
    >
      {
        <div className="admin-orders-page space-y-4">
          <PageHeader
            title="订单与派单"
            description="查看老板自助下单和客服代下单。报名后需等待系统分配。"
          >
            <RefreshButton loading={result.loading} reload={result.reload} />
            {canExportOrders(auth.user) && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => void exportOrders()}
                disabled={exporting}
                aria-busy={exporting}
                title="按当前已提交的筛选条件导出"
              >
                <ArrowDown className="size-4" />
                {exporting ? "正在导出" : "导出订单"}
              </Button>
            )}
            {capacity.data && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => setOperation({ kind: "capacity" })}
              >
                接单名额
              </Button>
            )}
            {grabWindow.data && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => setOperation({ kind: "grab" })}
              >
                抢单窗口
              </Button>
            )}
            <Button
              size="sm"
              variant="outline"
              onClick={() => setOperation({ kind: "timeout" })}
            >
              <Clock3 className="size-4" />
              待接单时限
            </Button>
            <Button
              size="sm"
              variant="outline"
              onClick={() => setOperation({ kind: "traffic" })}
            >
              峰谷限流
            </Button>
            {auth.hasPerm("order:dispatch") && (
              <Button
                size="sm"
                onClick={() => setOperation({ kind: "dispatch" })}
              >
                <Headphones className="size-4" />
                快捷派单
              </Button>
            )}
          </PageHeader>
          {auth.hasPerm("order:view") && auth.hasPerm("support:edit") && (
            <>
              <RoomCompletionRequests
                key={auth.revision}
                onReviewed={() => void result.reload()}
              />
              <RoomObjections
                key={`objections-${auth.revision}`}
                onResolved={() => void result.reload()}
              />
            </>
          )}
          <OrderSyncBar
            loading={result.loading}
            error={result.error}
            snapshot={result.data}
            reload={result.reload}
          />
          <Feedback message={result.error} retry={result.reload} />
          <DataTable
            snapshotAvailable={!!result.data}
            toolbar={
              <OrderFiltersBar
                draft={draft}
                query={query}
                filterCount={filterCount}
                onDraftChange={setDraft}
                onSubmit={() => setQuery({ ...draft })}
                onReset={() => {
                  setDraft({})
                  setQuery({})
                }}
              />
            }
            title="订单列表"
            description={`本页 ${result.rows.length} 笔 · 金额已计优惠，未扣退款`}
            empty={hasActiveFilters ? "没有匹配的订单" : "暂无订单"}
            emptyDescription={
              hasActiveFilters ? "调整关键词或筛选条件后再查看。" : ""
            }
            tableClassName="admin-orders-table"
            columnWidths={{
              order_no: 162,
              customer_name: 104,
              service_name_snapshot: 142,
              amount: 124,
              status: 76,
              payment_status: 76,
              dispatch_route: 106,
              support_contact_name_snapshot: 74,
              settlement_status: 96,
              actions: 120,
            }}
            minWidth={1080}
            rows={result.rows}
            error={result.error}
            retry={result.reload}
            loading={result.loading}
            columns={buildOrderColumns({
              hasPerm: auth.hasPerm,
              onSelectDetail: setDetailId,
              onOperation: (kind, row) => setOperation({ kind, row }),
            })}
          />
          <Pagination
            snapshotAvailable={!!result.data}
            page={result.page}
            total={result.total}
            loading={result.loading}
            onChange={result.setPage}
            pageSize={result.pageSize}
            onPageSizeChange={result.setPageSize}
          />
          {detailId && (
            <OrderDetail
              key={detailId}
              id={detailId}
              onClose={() => setDetailId(null)}
              onOperation={(kind, row) => {
                setDetailId(null)
                setOperation({ kind, row })
              }}
            />
          )}
          {orderOperation &&
            ["timeout", "traffic", "capacity", "grab"].includes(
              orderOperation.kind,
            ) && (
              <OrderConfig
                kind={
                  orderOperation.kind as
                    | "timeout"
                    | "traffic"
                    | "capacity"
                    | "grab"
                }
                onClose={closeOrderOperation}
              />
            )}
          {operation?.kind === "dispatch" && (
            <DispatchDialog
              onClose={closeOperation}
              onSaved={afterMutation}
            />
          )}
          {operation?.kind === "message" && (
            <OrderMessages
              order={operation.row!}
              onClose={() => setOperation(null)}
            />
          )}
          {operation?.kind === "negotiation-case" && (
            <NegotiationCaseDialog
              order={operation.row!}
              onClose={() => setOperation(null)}
              onSaved={afterMutation}
            />
          )}
          {operation?.kind === "negotiation-proposal" && (
            <NegotiationProposalEditor
              ticket={operation.row!.ticket}
              onClose={() => setOperation(null)}
              onSaved={afterMutation}
            />
          )}
          {operation?.kind === "negotiation-execution" && (
            <NegotiationExecutionDialog
              ticket={operation.row!.ticket}
              proposal={operation.row!.proposal}
              onClose={() => setOperation(null)}
              onSaved={afterMutation}
            />
          )}
          {operation?.kind === "assign" && (
            <AssignDialog
              order={operation.row!}
              onClose={() => setOperation(null)}
              onSaved={afterMutation}
            />
          )}
          {operation?.kind === "refund" && (
            <RefundDialog
              order={operation.row!}
              onClose={() => setOperation(null)}
              onSaved={afterMutation}
            />
          )}
          {operation?.kind === "transfer" && (
            <TransferDialog
              order={operation.row!}
              onClose={() => setOperation(null)}
              onSaved={afterMutation}
            />
          )}
          {operation &&
            [
              "cancel",
              "start",
              "complete",
              "enable-team-evidence",
              "resolve",
            ].includes(operation.kind) && (
              <OrderAction
                kind={operation.kind}
                order={operation.row!}
                onClose={() => setOperation(null)}
                onSaved={afterMutation}
              />
            )}
        </div>
      }
    </DataPageState>
  )
}
