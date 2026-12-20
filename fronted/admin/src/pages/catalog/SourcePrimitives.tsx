import { useEffect, useState, type ReactNode } from "react"
import { Boxes, type LucideIcon } from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@pilot/shared/ui"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import {
  PageDataContext,
  ReadErrorNotice,
  TablePlaceholder,
  usePageDataState,
} from "@/components/page-data-state"
import {
  PageHeader,
  Status,
  isStatusField,
  statusFieldLabel,
  textValue,
  type Column,
  type Row,
} from "@/components/business"
import { enumLabel, isEnumField } from "@/lib/labels"
import { pendingReviews, reviewActive } from "@/lib/reviews"

export function useSourceReviewState(prefix: string) {
  const [reviews, setReviews] = useState(pendingReviews)
  useEffect(() => {
    const update = () => setReviews(pendingReviews())
    update()
    window.addEventListener("pilot:admin-reviews", update)
    window.addEventListener("storage", update)
    return () => {
      window.removeEventListener("pilot:admin-reviews", update)
      window.removeEventListener("storage", update)
    }
  }, [prefix])
  const relevant = reviews.filter((item) => item.key.startsWith(prefix))
  return {
    locked: relevant.length > 0,
    sending: relevant.some((item) => reviewActive(item.key)),
  }
}

export function SourcePageHeader(props: {
  title: string
  tag?: string
  description?: string
  metrics?: Array<{ label: string; value: ReactNode }>
  children?: ReactNode
}) {
  return <PageHeader {...props} tone="feature" />
}

export function SourceDirectoryCard({
  title,
  description,
  icon: Icon,
  actions,
  filters,
  rows,
  columns,
  loading,
  error,
  locked,
  footer,
  minWidth = 1040,
  empty = "没有匹配的记录",
  emptyDescription = "请调整筛选条件，或稍后刷新查看。",
  emptyAction,
  emptyIcon: EmptyIcon = Boxes,
  clearFilters,
  retry,
  snapshotAvailable,
}: {
  title: string
  description?: ReactNode
  icon?: LucideIcon
  actions?: ReactNode
  filters?: ReactNode
  rows: Row[]
  columns: Column[]
  loading?: boolean
  error?: string
  locked?: boolean
  footer?: ReactNode
  minWidth?: number
  empty?: string
  emptyDescription?: string
  emptyAction?: ReactNode
  emptyIcon?: LucideIcon
  clearFilters?: () => void
  retry?: () => void
  snapshotAvailable?: boolean
}) {
  const parentState = usePageDataState()
  const available = snapshotAvailable ?? (rows.length > 0 || parentState?.hasSnapshot || (!parentState && !loading && !error))
  const busy = loading ?? (snapshotAvailable === undefined ? parentState?.loading : false) ?? false
  const readError = error ?? (snapshotAvailable === undefined ? parentState?.error : undefined) ?? undefined
  const reload = retry ?? parentState?.retry
  const isActionColumn = (column: Column) =>
    column.key === "actions" || column.label === "操作"
  const alignment = (column: Column) =>
    column.align ||
    (isActionColumn(column)
      ? "right"
      : ["is_active", "enabled", "status", "visibility", "is_pinned"].includes(
            column.key
          )
        ? "center"
        : /(?:amount|price|balance|stock|count|point_cost|sort_order|_fen|_bps)$/.test(
              column.key
            )
          ? "right"
          : "left")
  return (
    <PageDataContext.Provider value={{ loading: busy, hasSnapshot: available, error: readError, retry: reload, noticeTarget: "region" }}>
    <Card
      className="admin-source-directory min-w-0 overflow-hidden"
      data-admin-table-state={available ? "ready" : busy ? "loading" : "unavailable"}
      aria-busy={busy || undefined}
    >
      <CardHeader className="flex-row flex-wrap items-center justify-between gap-3 space-y-0">
        <div>
          <CardTitle
            role="heading"
            aria-level={2}
            className="flex items-center gap-2 text-base"
          >
            {Icon && <Icon className="size-4 text-primary" />}
            {title}
          </CardTitle>
          {(description || !available) && (
            <CardDescription className="mt-1">{available ? description : busy ? "记录与总数读取中" : "记录与总数未读取"}</CardDescription>
          )}
        </div>
        {actions && <fieldset disabled={!available} inert={!available || undefined}>{actions}</fieldset>}
      </CardHeader>
      {filters && (
        <fieldset
          disabled={busy}
          className="admin-directory-filters min-w-0 border-t p-4"
          aria-label={`${title}筛选条件`}
        >
          {filters}
        </fieldset>
      )}
      {busy && <p className="sr-only" role="status">{available ? "正在更新列表，保留已读取的内容。" : "正在读取列表。"}</p>}
      {readError && (parentState?.error !== readError || parentState.noticeTarget !== "header") && <div className="px-4 py-3"><ReadErrorNotice error={readError} retry={reload} hasSnapshot={available} /></div>}
      <fieldset disabled={busy || !!readError || locked || !available} className="min-w-0">
        <div className="border-t">
          <Table style={{ minWidth }}>
            <caption className="sr-only">{title}</caption>
            <TableHeader>
              <TableRow>
                {columns.map((column) => (
                  <TableHead
                    key={column.key}
                    scope="col"
                    data-table-action={isActionColumn(column) ? true : undefined}
                    className={`whitespace-nowrap ${column.className || ""}`}
                    style={{ textAlign: isActionColumn(column) ? "center" : column.headerAlign || alignment(column) }}
                  >
                    {column.label}
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row, index) => (
                <TableRow key={row.id ?? index}>
                  {columns.map((column) => (
                    <TableCell
                      key={column.key}
                      data-table-action={isActionColumn(column) ? true : undefined}
                      className={`max-w-[390px] ${isActionColumn(column) ? "whitespace-nowrap [&>*]:justify-end" : "break-words whitespace-normal"} ${column.className || ""}`}
                      style={{ textAlign: alignment(column) }}
                    >
                      {isActionColumn(column) ? <div className="admin-table-actions">{column.render ? column.render(row) : textValue(row[column.key])}</div> : column.render
                        ? column.render(row)
                        : isStatusField(column.key)
                          ? <Status value={row[column.key]} label={statusFieldLabel(column.key, row[column.key])} />
                        : isEnumField(column.key) &&
                            typeof row[column.key] === "string"
                          ? enumLabel(row[column.key])
                          : textValue(row[column.key])}
                    </TableCell>
                  ))}
                </TableRow>
              ))}
              {!rows.length && busy && !available && Array.from({ length: 5 }, (_, index) => <TableRow key={`loading-${index}`}>
                {columns.map(column => <TableCell key={column.key}><span className="block h-5 w-full animate-pulse rounded bg-muted motion-reduce:animate-none" /></TableCell>)}
              </TableRow>)}
              {!rows.length && (!busy || available) && <TableRow><TableCell colSpan={columns.length} className="p-4 text-center">
                <TablePlaceholder available={available} error={readError} title={empty} description={emptyDescription} icon={EmptyIcon}>
                  {!readError && (clearFilters ? <Button type="button" variant="outline" onClick={clearFilters}>清除筛选</Button> : emptyAction)}
                </TablePlaceholder>
              </TableCell></TableRow>}
            </TableBody>
          </Table>
        </div>
      </fieldset>
      {!available && !busy && reload && <div className="flex justify-center border-t p-3"><Button type="button" variant="outline" onClick={reload}>重试读取本区块</Button></div>}
      {footer && (
        <div className="admin-source-directory-footer border-t px-4 py-3">
          {footer}
        </div>
      )}
    </Card>
    </PageDataContext.Provider>
  )
}
