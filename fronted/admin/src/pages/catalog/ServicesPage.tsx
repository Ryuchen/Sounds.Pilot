import { useState } from "react"
import { useSearchParams } from "react-router"
import { toast } from "sonner"
import { COIN_UNIT } from "@pilot/shared"
import { Boxes, Plus, Search } from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { AdminFilters } from "@/components/AdminFilters"
import QualificationFilters from "@/components/QualificationFilters"
import {
  DataPageState,
  Feedback,
  MutationDialog,
  OptionPicker,
  Pagination,
  ReadOnlyNotice,
  RefreshButton,
  useList,
  useLoad,
  type Row,
} from "@/components/business"
import { request, type PageResult } from "@/api/request"
import { useAdminAuth } from "@/lib/auth"
import {
  SourceDirectoryCard,
  SourcePageHeader,
  useSourceReviewState,
} from "./SourcePrimitives"
import { ResourcePage } from "./ResourcePage"
import { buildServiceColumns } from "./ServiceColumns"
import { ServiceEditor } from "./ServiceEditor"
import {
  activeField,
  nameColumn,
  sortField,
  stateColumn,
  type ResourceSpec,
} from "./catalog-shared"

export function ServicesPage() {
  const [params, setParams] = useSearchParams()
  const auth = useAdminAuth()
  const config = params.get("config")
  const tab = auth.hasPerm("service:edit") && (config === "games" || config === "categories") ? config : "services"
  function setTab(next: "services" | "games" | "categories") {
    const search = new URLSearchParams(params)
    if (next === "services") search.delete("config")
    else search.set("config", next)
    setParams(search, { replace: true })
  }
  const [draft, setDraft] = useState({ keyword: "", item_id: "" })
  // 玩法筛选本地独立持有，初始化及 URL gameplay 参数变更时同步自地址栏。
  const gameplayParam = params.get("gameplay") || ""
  const [prevGameplayParam, setPrevGameplayParam] = useState(gameplayParam)
  const [gameplay, setGameplay] = useState(gameplayParam)
  if (prevGameplayParam !== gameplayParam) {
    setPrevGameplayParam(gameplayParam)
    setGameplay(gameplayParam)
  }
  const [query, setQuery] = useState<Row>({ keyword: "", is_active: "" })
  const list = useList("service-items", { ...query, gameplay })
  const [editing, setEditing] = useState<Row | null>(null)
  const [remove, setRemove] = useState<Row | null>(null)
  const categorySpec: ResourceSpec = {
    resource: tab === "games" ? "game-categories" : "service-categories",
    title: tab === "games" ? "游戏类目" : "服务分类",
    description: "维护商品与陪玩的所属游戏和服务类别。",
    permission: "service",
    defaults: {
      name: "",
      remark: "",
      sort_order: 0,
      is_active: true,
      is_gift: false,
      order_kind: "",
    },
    fields: [
      { key: "name", label: "名称", required: true },
      ...(tab === "games"
        ? [{ key: "icon_url", label: "游戏图标", file: "icon", full: true }]
        : []),
      { key: "remark", label: "说明", type: "textarea", full: true },
      ...(tab === "categories"
        ? [
            { key: "is_gift", label: "礼物分类", type: "boolean" as const },
            {
              key: "order_kind",
              label: "订单类别",
              type: "select" as const,
              options: [
                ["", "其他"],
                ["GUARD", "护航"],
                ["COMPANION", "陪玩"],
                ["GRIND", "代肝"],
                ["RANK", "上分"],
              ] as Array<[string, string]>,
            },
          ]
        : []),
      sortField,
      activeField,
    ],
    columns: [
      nameColumn,
      { key: "remark", label: "说明" },
      { key: "sort_order", label: "排序" },
      stateColumn,
    ],
  }
  const review = useSourceReviewState("/admin/service-items/")
  const metadata = useLoad(
    async () => (await request<PageResult<Row> | Row[]>({ url: "/options/gameplays/" })).data
  )
  const gameplayOptions: Row[] = Array.isArray(metadata.data)
    ? metadata.data
    : metadata.data?.list || []
  const locked =
    list.loading ||
    !!list.error ||
    metadata.loading ||
    !!metadata.error ||
    review.locked
  const advancedCount = [
    "service_category",
    "provider_kind",
    "platform",
    "security_level",
    "provider_grade",
  ].filter((key) => query[key]).length
  const columns = buildServiceColumns({
    canEdit: auth.hasPerm("service:edit"),
    canDelete: auth.hasPerm("service:delete"),
    locked,
    onEdit: (row) => setEditing(row),
    onDelete: (row) => setRemove(row),
  })
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="services"
    >
      <div
        className="admin-source-page space-y-4"
        data-resource="service-items"
      >
        <SourcePageHeader
          title="服务商品"
          tag="商品与价目"
          description="核对服务、附加费用和礼物的价格、下单方式、接单资格与抽成规则。"
          metrics={[
            {
              label: "符合条件",
              value: list.data ? list.total.toLocaleString() : "—",
            },
            {
              label: "本页启用",
              value: list.data && list.rows.every(row => typeof row.is_active === "boolean")
                ? list.rows.filter((row) => row.is_active).length
                : "—",
            },
            {
              label: "本页礼物",
              value: list.data && list.rows.every(row => typeof row.is_gift === "boolean")
                ? list.rows.filter((row) => row.is_gift).length
                : "—",
            },
          ]}
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
          {auth.hasPerm("service:edit") && (
            <Button
              variant="secondary"
              disabled={locked}
              onClick={() => setEditing({})}
            >
              <Plus className="size-4" />
              新增服务项
            </Button>
          )}
        </SourcePageHeader>
        <ReadOnlyNotice
          canEdit={auth.hasPerm("service:edit")}
          canDelete={auth.hasPerm("service:delete")}
          subject="服务商品"
        />
        {metadata.loading && (
          <p
            role="status"
            className="rounded-lg border bg-muted/20 p-3 text-sm leading-5 text-muted-foreground"
          >
            正在读取商品配置…
          </p>
        )}
        <Feedback message={metadata.error} retry={metadata.reload} />
        <Feedback message={list.error} retry={list.reload} />

        <SourceDirectoryCard snapshotAvailable={!!list.data} retry={list.reload}
          title="商品列表"
          icon={Boxes}
          description={`本页 ${list.rows.length} 项 · 归档玩法商品不在此列表`}
          minWidth={1080}
          actions={
            auth.hasPerm("service:edit") && (
              <div className="flex gap-2">
                <Button variant="outline" onClick={() => setTab("games")}>
                  游戏类目
                </Button>
                <Button variant="outline" onClick={() => setTab("categories")}>
                  服务分类
                </Button>
              </div>
            )
          }
          filters={
            <form onSubmit={event => { event.preventDefault(); setQuery(old => ({ ...old, ...draft })) }}>
              <AdminFilters title="服务商品筛选" activeCount={advancedCount + (draft.item_id ? 1 : 0)} primary={<>
                <div className="space-y-2">
                  <Label htmlFor="service-keyword">商品名称</Label>
                  <div className="relative"><Search className="pointer-events-none absolute top-3 left-3 size-4 text-muted-foreground" /><Input id="service-keyword" className="pl-9" aria-label="商品名称" placeholder="例如 王者荣耀陪练" maxLength={100} value={draft.keyword} onChange={event => setDraft(old => ({ ...old, keyword: event.target.value }))} /></div>
                </div>
                <OptionPicker allLabel="全部游戏" resource="game-categories" label="游戏类目" value={query.game_category} onChange={value => setQuery(old => ({ ...old, game_category: value }))} />
                <div className="space-y-2"><Label htmlFor="service-gameplay">玩法</Label>
                  <Select name="gameplay_filter" autoComplete="off" value={gameplay || "ALL"} disabled={metadata.loading || !!metadata.error} onValueChange={value => setGameplay(value === "ALL" ? "" : value)}>
                    <SelectTrigger id="service-gameplay" aria-label="玩法筛选"><SelectValue placeholder="全部玩法" /></SelectTrigger>
                    <SelectContent><SelectItem value="ALL">全部玩法</SelectItem>{gameplayOptions.map(row => <SelectItem key={row.id} value={String(row.id)}>{row.name}</SelectItem>)}</SelectContent>
                  </Select>
                </div>
              </>} actions={<><Button type="submit">查询</Button><Button type="button" variant="ghost" onClick={() => { setDraft({ keyword: "", item_id: "" }); setGameplay(""); setQuery({ keyword: "", is_active: "" }) }}>清除筛选</Button></>}>
                <div className="space-y-2"><Label htmlFor="service-item-id">商品编号</Label><Input id="service-item-id" aria-label="商品编号" placeholder="例如 SL1234567890" inputMode="numeric" maxLength={18} value={draft.item_id} onChange={event => setDraft(old => ({ ...old, item_id: event.target.value }))} /></div>
                <OptionPicker resource="service-categories" label="服务分类" value={query.service_category} onChange={value => setQuery(old => ({ ...old, service_category: value }))} />
                <QualificationFilters embedded service value={{ ...query, grade: query.provider_grade }} onChange={value => setQuery({ ...value, provider_grade: value.grade })} />
              </AdminFilters>
            </form>
          }
          rows={list.rows}
          columns={columns}
          loading={list.loading}
          error={list.error}
          locked={review.locked}
          empty="没有匹配的服务商品"
          emptyIcon={Boxes}
          clearFilters={() => {
            setDraft({ keyword: "", item_id: "" })
            setGameplay("")
            setQuery({ keyword: "", is_active: "" })
          }}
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
        {editing && (
          <ServiceEditor
            row={editing}
            priceUnits={list.data?.coin_units_per_coin ?? COIN_UNIT}
            locked={locked}
            onClose={() => setEditing(null)}
            onSaved={list.reload}
          />
        )}
        {remove && (
          <MutationDialog
            title="删除服务商品"
            submitVariant="destructive"
            readOnly={locked}
            description={`确认删除「${remove.name}」？有关联订单的商品无法删除，请先下架并保留历史。`}
            onClose={() => setRemove(null)}
            onSubmit={async () => {
              await request({
                url: `/service-items/${remove.id}/`,
                method: "DELETE",
              })
              toast.success("已删除")
              void list.reload()
            }}
          />
        )}
        <Dialog
          open={tab !== "services"}
          onOpenChange={(open) => {
            if (!open) setTab("services")
          }}
        >
          <DialogContent className="sm:max-w-6xl">
            <DialogHeader>
              <DialogTitle>
                {tab === "games" ? "游戏类目" : "服务分类"}
              </DialogTitle>
            </DialogHeader>
            <ResourcePage key={tab} spec={categorySpec} embedded />
            <DialogFooter>
              <Button variant="outline" onClick={() => setTab("services")}>
                关闭配置
              </Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      </div>
    </DataPageState>
  )
}
