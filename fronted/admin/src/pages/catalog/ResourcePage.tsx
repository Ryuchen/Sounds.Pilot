import { useState } from "react"
import { Link } from "react-router"
import { toast } from "sonner"
import { COIN_UNIT, HUNDREDTH_COIN_UNIT } from "@pilot/shared"
import {
  Archive,
  ArchiveRestore,
  Boxes,
  CalendarClock,
  Percent,
  Plus,
  Trash2,
} from "@/components/ui/icons"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Label } from "@pilot/shared/ui"
import { resourceSkeleton } from "@/components/AdminPageSkeleton"
import { DataValue } from "@/components/page-data-state"
import {
  DataPageState,
  Feedback,
  Pagination,
  ReadOnlyNotice,
  RefreshButton,
  useList,
  type Column,
  type Row,
} from "@/components/business"
import { request } from "@/api/request"
import { useAdminAuth } from "@/lib/auth"
import { couponAmountDraft } from "@/lib/coupon-amounts"
import { amountToCoinNumber } from "@/lib/format"
import {
  SourceDirectoryCard,
  SourcePageHeader,
  useSourceReviewState,
} from "./SourcePrimitives"
import {
  directoryPresentation,
  resourceDirectoryColumns,
} from "./ResourceDirectoryColumns"
import { ResourceDeleteDialog, ResourceRestoreDialog } from "./ResourceDialogs"
import { ResourceEditor } from "./ResourceEditor"
import { ResourceFilterBar, ResourceStatusSelect } from "./ResourceFilters"
import { contentVisibility, type ResourceSpec } from "./catalog-shared"

export function ResourcePage({
  spec,
  embedded = false,
}: {
  spec: ResourceSpec
  embedded?: boolean
}) {
  const [keyword, setKeyword] = useState("")
  const [query, setQuery] = useState<Row>({
    ...(spec.archived ? { is_archived: false } : {}),
  })
  const list = useList(spec.resource, query)
  const [editor, setEditor] = useState<Row | null>(null)
  const [remove, setRemove] = useState<Row | null>(null)
  const [restore, setRestore] = useState<Row | null>(null)
  const [impact, setImpact] = useState<Row | null>(null)
  const [impactLoading, setImpactLoading] = useState<number | null>(null)
  const [impactError, setImpactError] = useState("")
  const auth = useAdminAuth()
  const canEdit = auth.hasPerm(`${spec.permission}:edit`)
  const canDelete = spec.canDelete !== false && auth.hasPerm(spec.deletePermission || `${spec.permission}:delete`)
  const keywordSupported = ["promotions", "support-cards"].includes(
    spec.resource
  )
  const prototypeFilters = [
    "gameplays",
    "escort-levels",
    "announcements",
    "club-content",
    "broadcast-rules",
    "club-rewards",
  ].includes(spec.resource)
  const searchable =
    keywordSupported || (prototypeFilters && spec.resource !== "escort-levels")
  const statusSupported = [
    "promotions",
    "coupons",
    "game-categories",
    "checkin-gifts",
    "escort-levels",
  ].includes(spec.resource)
  const activeFilter =
    statusSupported || (prototypeFilters && spec.resource !== "gameplays")
  const unavailableFilters =
    spec.resource === "announcements"
      ? [
          {
            key: "is_pinned",
            label: "置顶状态",
            options: [
              ["true", "仅置顶"],
              ["false", "普通公告"],
            ] as Array<[string, string]>,
          },
        ]
      : spec.resource === "club-rewards"
        ? spec.fields.filter((field) =>
            ["kind", "audience"].includes(field.key)
          )
        : ["gameplays", "club-content", "broadcast-rules"].includes(
              spec.resource
            )
          ? spec.fields.filter((field) => field.key === "kind")
          : []
  function open(row: Row = {}) {
    let initial = spec.resource === "boss-types" && row.id != null ? { ...row } : { ...spec.defaults, ...row }
    if (spec.resource === "coupons") {
      try {
        initial = couponAmountDraft(initial, list.data?.coin_units_per_coin)
      } catch (cause) {
        toast.error(cause instanceof Error ? cause.message : "优惠券金额待核对，请刷新列表")
        return
      }
    }
    if (spec.moneyInStoreUnit) initial.coin_units_per_coin = list.data?.coin_units_per_coin
    for (const key of spec.money || [])
      initial[key] = amountToCoinNumber(initial[key], spec.moneyInStoreUnit ? initial.coin_units_per_coin : COIN_UNIT)
    for (const field of spec.fields)
      if (field.type === "datetime-local" && initial[field.key]) {
        const date = new Date(initial[field.key])
        if (!Number.isNaN(date.valueOf()))
          initial[field.key] = new Date(
            date.valueOf() - date.getTimezoneOffset() * 60000
          )
            .toISOString()
            .slice(0, 16)
      }
    if (spec.resource === "achievements" && initial.metric === "amount")
      initial.target = amountToCoinNumber(row.target, initial.coin_units_per_coin)
    setEditor(initial)
  }
  async function deleteItem(row: Row) {
    setImpactError("")
    if (spec.resource === "escort-levels") {
      setRemove(row)
      setImpact(null)
      setImpactLoading(row.id)
      try {
        setImpact(
          (
            await request<Row>({
              url: "/escort-levels/" + row.id + "/deletion-impact/",
            })
          ).data
        )
      } catch (cause: any) {
        setImpactError(
          (cause.message || "删除影响读取失败。") + " 请重新点击删除以重试。"
        )
        return
      } finally {
        setImpactLoading(null)
      }
    }
    setRemove(row)
  }
  const presentation = directoryPresentation[spec.resource]
  const directoryIcon = presentation?.icon || (spec.resource === "boss-types" ? Percent : Boxes)
  const review = useSourceReviewState(`/admin/${spec.resource}/`)
  const storeUnits = list.data?.coin_units_per_coin
  const locked = list.loading || !!list.error || review.locked ||
    ((spec.resource === "coupons" || spec.moneyInStoreUnit === true) && storeUnits !== COIN_UNIT && storeUnits !== HUNDREDTH_COIN_UNIT)
  const hasAppliedFilters = Boolean(query.keyword?.trim()) || (query.is_active != null && query.is_active !== "")
  const emptyBossTypes = spec.resource === "boss-types" && list.data?.total === 0
  const clearFilters = () => {
    setKeyword("")
    setQuery(spec.archived ? { is_archived: !!query.is_archived } : {})
  }
  const create =
    spec.canCreate !== false && canEdit ? (
      <Button
        variant={spec.resource === "club-rewards" ? "default" : "secondary"}
        disabled={locked}
        onClick={() => open()}
      >
        <Plus className="size-4" />
        {spec.resource === "gameplays"
          ? "新增玩法"
          : spec.resource === "club-rewards"
            ? "新增好礼"
            : spec.resource === "announcements"
              ? "新增公告"
              : spec.resource === "club-content"
                ? "新增内容"
                : spec.resource === "boss-types" ? "新增老板分级" : "新增"}
      </Button>
    ) : null
  const statusFilter = (
    <ResourceStatusSelect
      resource={spec.resource}
      value={query.is_active}
      statusSupported={statusSupported}
      onChange={(nextValue) => setQuery((old) => ({ ...old, is_active: nextValue }))}
    />
  )
  const filters =
    searchable ||
    unavailableFilters.length > 0 ||
    (activeFilter && spec.resource !== "escort-levels") ? (
      <ResourceFilterBar
        spec={spec}
        keyword={keyword}
        setKeyword={setKeyword}
        setQuery={setQuery}
        searchable={searchable}
        keywordSupported={keywordSupported}
        statusSupported={statusSupported}
        activeFilter={activeFilter}
        unavailableFilters={unavailableFilters}
        statusFilter={statusFilter}
      />
    ) : undefined
  const columns: Column[] = [
    ...resourceDirectoryColumns(
      spec,
      canEdit,
      locked,
      list.reload
    ),
    {
      key: "actions",
      label: "操作",
      align: "right",
      render: (row) => (
        <div className="flex flex-wrap justify-end gap-2">
          {spec.resource === "gameplays" &&
            !row.is_archived &&
            auth.hasPerm("service:view") && (
              <Button actionTone="edit" variant="outline" size="sm" asChild>
                <Link to={`/service-items?gameplay=${row.id}`}>
                  <Boxes className="size-3.5" />
                  配置商品
                </Link>
              </Button>
            )}
          {canEdit && (
            <Button
              actionTone="edit"
              size="sm"
              variant="outline"
              disabled={locked}
              onClick={() => open(row)}
            >
              {spec.resource === "club-rewards" ? "配置" : "编辑"}
            </Button>
          )}
          {spec.archived &&
            query.is_archived &&
            canEdit && (
              <Button
                actionTone="approve"
                size="sm"
                variant="outline"
                disabled={locked}
                onClick={() => setRestore(row)}
              >
                <ArchiveRestore className="size-3.5" />
                恢复
              </Button>
            )}
          {canDelete && (
              <Button
                actionTone={spec.archived ? "adjust" : "reject"}
                size="sm"
                variant="ghost"
                className="text-destructive hover:text-destructive"
                disabled={impactLoading !== null || locked}
                onClick={() => void deleteItem(row)}
              >
                {spec.archived ? (
                  <Archive className="size-3.5" />
                ) : (
                  <Trash2 className="size-3.5" />
                )}
                {impactLoading === row.id
                  ? "读取影响中…"
                  : spec.archived
                    ? "归档"
                    : "删除"}
              </Button>
            )}
        </div>
      ),
    },
  ]
  const metrics = [
    { label: "符合条件", value: list.data ? list.total.toLocaleString() : "—" },
    ...(presentation
      ? [
          {
            label: "本页启用",
            value: list.data && list.rows.every(row => typeof (row.is_active ?? row.enabled) === "boolean")
              ? list.rows.filter((row) => row.is_active ?? row.enabled).length
              : "—",
          },
        ]
      : []),
    ...(spec.resource === "gameplays"
      ? [
          {
            label: "本页关联商品",
            value: list.data
              ? list.rows.reduce(
                  (total, row) => total + Number(row.service_count || 0),
                  0
                )
              : "—",
          },
        ]
      : spec.resource === "club-rewards"
        ? [
            {
              label: "本页已兑完",
              value: list.data
                ? list.rows.filter((row) => row.stock === 0).length
                : "—",
            },
          ]
        : []),
  ]
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton={resourceSkeleton(spec.resource)}
    >
      <div
        className="admin-source-page space-y-4"
        data-resource={spec.resource}
      >
        {!embedded && (
          <SourcePageHeader
            title={presentation?.title || spec.title}
            tag={presentation?.tag}
            description={presentation?.description || spec.description}
            metrics={metrics}
          >
            <RefreshButton loading={list.loading} reload={list.reload} />
            {spec.resource !== "club-rewards" && create}
          </SourcePageHeader>
        )}
        {spec.resource === "boss-types" && !canEdit && canDelete ? (
          <p role="status" className="text-sm text-muted-foreground">当前可查看、删除老板分级。</p>
        ) : (
          <ReadOnlyNotice canEdit={canEdit} canDelete={spec.canDelete === false ? undefined : canDelete} subject={spec.title} />
        )}
        <Feedback message={impactError} />
        {spec.extra}
        <Feedback message={list.error} retry={list.reload} />
        <SourceDirectoryCard snapshotAvailable={!!list.data} retry={list.reload}
          title={presentation?.tableTitle || `${spec.title}列表`}
          icon={directoryIcon}
          description={`本页 ${list.rows.length} 项`}
          minWidth={presentation?.width || 960}
          filters={filters}
          actions={
            <>
              {spec.archived && (
                <div
                  className="flex rounded-lg border bg-muted/50 p-1"
                  role="group"
                  aria-label="玩法归档状态"
                >
                  <Button
                    disabled={locked}
                    size="sm"
                    variant={!query.is_archived ? "secondary" : "ghost"}
                    aria-pressed={!query.is_archived}
                    onClick={() =>
                      setQuery((old) => ({ ...old, is_archived: false }))
                    }
                  >
                    当前玩法
                    {!query.is_archived && (
                      <Badge variant="outline"><DataValue>{list.total}</DataValue></Badge>
                    )}
                  </Button>
                  <Button
                    disabled={locked}
                    size="sm"
                    variant={query.is_archived ? "secondary" : "ghost"}
                    aria-pressed={!!query.is_archived}
                    onClick={() =>
                      setQuery((old) => ({ ...old, is_archived: true }))
                    }
                  >
                    已归档
                    {query.is_archived && (
                      <Badge variant="outline"><DataValue>{list.total}</DataValue></Badge>
                    )}
                  </Button>
                </div>
              )}
              {spec.resource === "escort-levels" && (
                <div className="w-36 space-y-2"><Label htmlFor={`resource-status-${spec.resource}`}>状态</Label>{statusFilter}</div>
              )}
              {(embedded || spec.resource === "club-rewards") && create}
              {spec.resource === "club-content" && (
                <Badge variant="outline">
                  <CalendarClock className="size-3.5" />
                  本页{" "}
                  {
                    list.rows.filter(
                      (row) => contentVisibility(row).label === "活动归档"
                    ).length
                  }{" "}
                  条活动归档
                </Badge>
              )}
            </>
          }
          rows={list.rows}
          columns={spec.resource === "boss-types" && !canEdit && !canDelete ? spec.columns : columns}
          loading={list.loading}
          error={list.error}
          locked={review.locked}
          empty={hasAppliedFilters ? `没有匹配的${spec.title}` : `暂无${spec.title}记录`}
          emptyDescription={hasAppliedFilters ? "清除筛选后可查看完整列表。" : emptyBossTypes
            ? create ? "添加第一个分级，设置名称和下单折扣。" : "可联系有分级编辑权限的管理员添加。"
            : "可以刷新列表查看最新记录。"}
          emptyIcon={directoryIcon}
          emptyAction={emptyBossTypes && !hasAppliedFilters ? create : undefined}
          clearFilters={hasAppliedFilters ? clearFilters : undefined}
          footer={
            <Pagination snapshotAvailable={!!list.data}
              page={list.page}
              total={list.total}
              loading={list.loading}
              onChange={list.setPage}
              pageSize={list.pageSize}
              onPageSizeChange={list.setPageSize}
            />
          }
        />
        {editor && (
          <ResourceEditor
            spec={spec}
            locked={locked || !canEdit}
            initial={editor}
            onClose={() => setEditor(null)}
            onSaved={() => {
              toast.success("已保存")
              void list.reload()
            }}
          />
        )}
        {restore && (
          <ResourceRestoreDialog
            spec={spec}
            restore={restore}
            locked={locked}
            onClose={() => setRestore(null)}
            onReload={list.reload}
          />
        )}
        {remove && (
          <ResourceDeleteDialog
            spec={spec}
            remove={remove}
            locked={locked}
            canDelete={canDelete}
            impact={impact}
            impactLoading={impactLoading}
            impactError={impactError}
            onClose={() => {
              setRemove(null)
              setImpact(null)
            }}
            onRetryImpact={() => void deleteItem(remove)}
            onReload={list.reload}
          />
        )}
      </div>
    </DataPageState>
  )
}
