import { AdminFilters } from "@/components/AdminFilters"
import {
  DataTable,
  Feedback,
  Pagination,
  type Column,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  EMPTY_ORDER_EXPORT_AUDIT_FILTERS,
  ORDER_EXPORT_AUDIT_PAGE_SIZE,
  normalizeOrderExportAuditFilters,
  orderExportAuditSummary,
  sameOrderExportAuditQuery,
  type OrderExportAuditFilters,
  type OrderExportAuditPage,
  type OrderExportAuditQuery,
  type OrderExportAuditRecord,
  type OrderExportAuditStoreOption,
} from "@/lib/order-export-audit"
import {
  initialKeyedRead,
  keyedReadReducer,
  type KeyedReadState,
} from "@/lib/platform-orders"
import { formatDateTime } from "@pilot/shared"
import {
  useCallback,
  useEffect,
  useId,
  useReducer,
  useState,
  type FormEvent,
} from "react"

type AuditRow = Row & OrderExportAuditRecord & { row_key: string }

type OrderExportAuditPanelProps = {
  source: "store" | "platform"
  query: OrderExportAuditQuery
  queryError?: string
  scopeKey: string
  onQueryChange: (query: OrderExportAuditQuery) => void
  loadPage: (
    filters: OrderExportAuditFilters,
    page: number,
    pageSize: number,
  ) => Promise<OrderExportAuditPage>
  stores?: OrderExportAuditStoreOption[]
  storesLoading?: boolean
  storesError?: string
  storesRetry?: () => void
}

function useAuditKeyedRead<T>(
  key: string,
  loader: () => Promise<T>,
  enabled: boolean,
): readonly [KeyedReadState<T>, () => void] {
  const [state, dispatch] = useReducer(
    keyedReadReducer<T>,
    key,
    initialKeyedRead<T>,
  )
  const [revision, setRevision] = useState(0)
  const retry = useCallback(() => setRevision((value) => value + 1), [])

  useEffect(() => {
    if (!enabled) {
      dispatch({ type: "reset", key })
      return
    }
    let active = true
    dispatch({ type: "start", key })
    loader()
      .then((data) => {
        if (active) dispatch({ type: "success", key, data })
      })
      .catch((cause: unknown) => {
        if (active) {
          dispatch({
            type: "failure",
            key,
            error:
              cause instanceof Error
                ? cause.message
                : "读取失败，请重试。",
          })
        }
      })
    return () => {
      active = false
    }
  }, [enabled, key, loader, revision])

  const visible = state.key === key ? state : initialKeyedRead<T>(key)
  return [
    enabled && visible.phase === "idle"
      ? { key, phase: "loading" }
      : visible,
    retry,
  ] as const
}

export default function OrderExportAuditPanel({
  source,
  query,
  queryError = "",
  scopeKey,
  onQueryChange,
  loadPage,
  stores = [],
  storesLoading = false,
  storesError = "",
  storesRetry,
}: OrderExportAuditPanelProps) {
  const showStoreFilter = source === "platform"
  const filterId = useId()
  const syncKey = JSON.stringify([
    scopeKey,
    query.export_id,
    query.store_slug,
    query.page,
  ])
  const [prevSyncKey, setPrevSyncKey] = useState(syncKey)
  const [draft, setDraft] = useState<OrderExportAuditFilters>({
    export_id: query.export_id,
    store_slug: showStoreFilter ? query.store_slug : "",
  })
  const [formError, setFormError] = useState("")
  if (prevSyncKey !== syncKey) {
    setPrevSyncKey(syncKey)
    setDraft({
      export_id: query.export_id,
      store_slug: showStoreFilter ? query.store_slug : "",
    })
    setFormError("")
  }

  const loadKey = syncKey
  const loader = useCallback(
    () =>
      loadPage(
        {
          export_id: query.export_id,
          store_slug: showStoreFilter ? query.store_slug : "",
        },
        query.page,
        ORDER_EXPORT_AUDIT_PAGE_SIZE,
      ),
    [
      loadPage,
      query.export_id,
      query.store_slug,
      query.page,
      showStoreFilter,
    ],
  )
  const [read, retry] = useAuditKeyedRead(loadKey, loader, !queryError)
  const current = queryError ? undefined : read.data

  const activeCount = Object.values(draft).filter(
    (value) => value.trim() !== "",
  ).length
  const hasActiveFilters =
    query.export_id.trim() !== "" ||
    (showStoreFilter && query.store_slug.trim() !== "")

  function updateDraft(patch: Partial<OrderExportAuditFilters>) {
    setDraft((old) => ({ ...old, ...patch }))
  }

  function applyFilters(event: FormEvent) {
    event.preventDefault()
    try {
      const normalized = normalizeOrderExportAuditFilters(draft, {
        allowStore: showStoreFilter,
      })
      setFormError("")
      const next: OrderExportAuditQuery = { ...normalized, page: 1 }
      if (!queryError && sameOrderExportAuditQuery(next, query)) retry()
      else onQueryChange(next)
    } catch (cause) {
      setFormError(
        cause instanceof Error
          ? cause.message
          : "筛选条件无效，请检查后重试。",
      )
    }
  }

  function clearFilters() {
    setDraft({ ...EMPTY_ORDER_EXPORT_AUDIT_FILTERS })
    setFormError("")
    const next: OrderExportAuditQuery = {
      ...EMPTY_ORDER_EXPORT_AUDIT_FILTERS,
      page: 1,
    }
    if (!queryError && sameOrderExportAuditQuery(next, query)) retry()
    else onQueryChange(next)
  }

  function changePage(nextPage: number) {
    onQueryChange({
      export_id: query.export_id,
      store_slug: showStoreFilter ? query.store_slug : "",
      page: nextPage,
    })
  }

  const selectedStoreMissing =
    draft.store_slug !== "" &&
    !stores.some((store) => store.slug === draft.store_slug)
  const storeStatus = !showStoreFilter
    ? ""
    : storesLoading
      ? "正在读取门店目录…"
      : storesError
        ? "门店目录暂不可用，门店筛选已停用。"
        : stores.length === 0
          ? "暂无可选门店。"
          : ""
  const columns: Column[] = [
    {
      key: "export_id",
      label: "导出编号",
      className: "whitespace-normal",
      render: (row) => {
        const record = row as AuditRow
        return (
          <div className="min-w-0 whitespace-normal [overflow-wrap:anywhere]">
            <span className="block select-text font-mono text-xs leading-4">
              {record.export_id}
            </span>
          </div>
        )
      },
    },
    {
      key: "store",
      label: "门店",
      render: (row) => {
        const record = row as AuditRow
        const storeName = showStoreFilter
          ? stores.find((store) => store.slug === record.store_slug)?.name
          : undefined
        return (
          <div className="min-w-0 whitespace-normal [overflow-wrap:anywhere]">
            {storeName && (
              <p className="font-medium leading-5">{storeName}</p>
            )}
            <p
              className={
                storeName
                  ? "text-xs leading-4 text-muted-foreground"
                  : "font-medium leading-5"
              }
            >
              {record.store_slug}
            </p>
          </div>
        )
      },
    },
    {
      key: "operator",
      label: "操作人 / 业务周期",
      render: (row) => {
        const record = row as AuditRow
        return (
          <div className="min-w-0 whitespace-normal [overflow-wrap:anywhere]">
            <p className="font-medium leading-5">
              {record.operator_name || "未记录"}
            </p>
            <p className="mt-0.5 text-xs leading-4 text-muted-foreground">
              账号 {record.operator_account_id} · 业务周期{" "}
              {record.operator_business_cycle}
            </p>
          </div>
        )
      },
    },
    {
      key: "result",
      label: "执行结果",
      render: (row) => {
        const record = row as AuditRow
        const summary = orderExportAuditSummary(record.request_body)
        return (
          <div className="min-w-0 whitespace-normal [overflow-wrap:anywhere]">
            <p className="font-medium leading-5">{summary.resultLabel}</p>
            <p className="mt-0.5 text-xs leading-4 text-muted-foreground">
              HTTP {record.status_code}
              {summary.rowCount !== null
                ? ` · 记录 ${summary.rowCount} 条`
                : ""}
            </p>
          </div>
        )
      },
    },
    {
      key: "summary",
      label: "筛选摘要",
      render: (row) => {
        const record = row as AuditRow
        const summary = orderExportAuditSummary(record.request_body)
        return (
          <div className="min-w-0 space-y-0.5 whitespace-normal text-xs [overflow-wrap:anywhere]">
            <p className="leading-4">
              {summary.filters.length
                ? summary.filters
                    .map((item) => `${item.key}=${item.value}`)
                    .join("、")
                : "未记录筛选条件"}
            </p>
            <p className="font-mono text-[11px] leading-4 text-muted-foreground">
              {summary.digest ? `摘要 ${summary.digest}` : "摘要未记录"}
            </p>
          </div>
        )
      },
    },
    {
      key: "created_at",
      label: "时间",
      render: (row) => {
        const record = row as AuditRow
        return (
          <time
            dateTime={record.created_at}
            className="block whitespace-normal [overflow-wrap:anywhere]"
          >
            {formatDateTime(record.created_at)}
          </time>
        )
      },
    },
  ]

  const rows: AuditRow[] = (current?.rows ?? []).map((record) => ({
    ...record,
    row_key: record.export_id,
  }))
  const error = queryError || read.error || ""
  const loading = !queryError && read.phase === "loading"
  const snapshotAvailable = !queryError && current !== undefined
  const announcement = queryError
    ? `筛选参数无效：${queryError}`
    : loading
      ? "正在读取导出记录。"
      : read.phase === "error"
        ? `导出记录读取失败：${read.error || "请重试"}`
        : current
          ? `导出记录读取完成，共 ${current.total} 条。`
          : ""

  const filterForm = (
    <form onSubmit={applyFilters} className="min-w-0">
      <AdminFilters
        title="导出记录筛选"
        activeCount={activeCount}
        primary={
          <>
            <div className="min-w-64 max-w-sm space-y-2">
              <label
                htmlFor={`${filterId}-export-id`}
                className="text-sm font-medium"
              >
                导出编号
              </label>
              <Input
                id={`${filterId}-export-id`}
                value={draft.export_id}
                maxLength={64}
                autoComplete="off"
                spellCheck={false}
                placeholder="输入导出编号"
                onChange={(event) =>
                  updateDraft({ export_id: event.target.value })
                }
              />
            </div>
            {showStoreFilter && (
              <div className="min-w-52 max-w-xs space-y-2">
                <label
                  htmlFor={`${filterId}-store`}
                  className="text-sm font-medium"
                >
                  门店
                </label>
                <select
                  id={`${filterId}-store`}
                  className="saas-select"
                  value={draft.store_slug}
                  disabled={storesLoading || !!storesError}
                  aria-describedby={
                    storeStatus ? `${filterId}-store-state` : undefined
                  }
                  onChange={(event) =>
                    updateDraft({ store_slug: event.target.value })
                  }
                >
                  <option value="">全部门店</option>
                  {selectedStoreMissing && (
                    <option value={draft.store_slug}>{draft.store_slug}</option>
                  )}
                  {stores.map((store) => (
                    <option key={store.slug} value={store.slug}>
                      {store.name}
                    </option>
                  ))}
                </select>
              </div>
            )}
          </>
        }
        actions={
          <>
            <Button type="submit">查询</Button>
            <Button type="button" variant="outline" onClick={clearFilters}>
              清除筛选
            </Button>
          </>
        }
      />
      {showStoreFilter && storeStatus && (
        <p
          id={`${filterId}-store-state`}
          className="mt-2 text-xs text-muted-foreground"
        >
          {storeStatus}
        </p>
      )}
      {formError && (
        <p role="alert" className="mt-3 text-sm text-destructive">
          {formError}
        </p>
      )}
      {showStoreFilter && storesError && (
        <div className="mt-3">
          <Feedback message={storesError} retry={storesRetry} />
        </div>
      )}
    </form>
  )

  return (
    <div className="min-w-0 space-y-4">
      <p
        className="sr-only"
        role="status"
        aria-live="polite"
        aria-atomic="true"
      >
        {announcement}
      </p>
      <DataTable
        title="导出记录"
        description={current ? "按时间倒序" : undefined}
        rows={rows}
        columns={columns}
        rowKey="row_key"
        loading={loading}
        error={error}
        retry={queryError ? clearFilters : retry}
        snapshotAvailable={snapshotAvailable}
        empty={
          hasActiveFilters ? "没有匹配的导出记录" : "暂无订单导出记录"
        }
        emptyDescription={
          hasActiveFilters
            ? "请核对导出编号或门店筛选后重新查询。"
            : "订单导出完成后，审计记录会显示在这里。"
        }
        toolbar={filterForm}
        tableClassName="table-fixed"
        columnWidths={{
          export_id: "18%",
          store: "12%",
          operator: "16%",
          result: "14%",
          summary: "26%",
          created_at: "14%",
        }}
      />
      <div className="min-w-0">
        <Pagination
          page={query.page}
          total={current?.total ?? 0}
          pageSize={ORDER_EXPORT_AUDIT_PAGE_SIZE}
          loading={loading}
          snapshotAvailable={snapshotAvailable}
          onChange={changePage}
        />
      </div>
    </div>
  )
}
