import { useLayoutEffect, useRef, useState, type ReactNode } from "react"
import { Link, useLocation, useSearchParams } from "react-router"
import { useCurrentStore } from "@pilot/shared"
import { ArrowRight, ChevronRight, ClipboardCheck } from "lucide-react"
import { request } from "@/api/request"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog"
import { useLoad, type Row } from "@/components/business"
import { DataRegion, ReadErrorNotice } from "@/components/page-data-state"
import PointsRedemptionConfig from "@/components/PointsRedemptionConfig"
import { RoomConfirmationConfig } from "@/components/RoomConfirmationConfig"
import { ReservationDeadlineConfig } from "@/components/ReservationDeadlineConfig"
import PointsUsageConfig from "@/components/PointsUsageConfig"
import DefaultCommission from "@/components/CommissionEditor"
import { useAdminAuth } from "@/lib/auth"
import { checklistEditor, dictionaryTypes, quickConfigGroups, type ConfigEditor, type QuickCatalog, type Shortcut } from "@/lib/quick-config"
import { SourcePageHeader } from "@/pages/Catalog"
import ConfigurationChecklist from "@/pages/ConfigurationChecklist"
import DictionaryItems from "@/pages/DictionaryItems"
import GameCommissionDraft from "@/pages/GameCommissionDraft"
import OrderConfig from "@/pages/OrderConfig"
import OrderAccountFields from "@/pages/OrderAccountFields"
import { PaymentRules } from "@/components/PaymentRules"
import { WithdrawConfig } from "@/pages/Financials"

function ShortcutEntry({ item, open }: { item: Shortcut; open: (editor: ConfigEditor) => void }) {
  const className = "group flex w-full items-start justify-between gap-2 rounded-md px-2 py-2 text-left transition-colors duration-[160ms] ease-out hover:bg-accent focus-visible:bg-accent focus-visible:outline-2 focus-visible:outline-ring motion-reduce:transition-none"
  const content = <>
    <span className="min-w-0">
      <span className="block text-sm font-medium text-foreground group-hover:text-primary">{item.title}</span>
      <span className="mt-0.5 block text-xs leading-5 text-muted-foreground">{item.description}</span>
    </span>
    <ChevronRight aria-hidden="true" className="mt-1 size-4 shrink-0 text-muted-foreground group-hover:text-primary" />
  </>
  return "to" in item
    ? <Link to={item.to} className={className}>{content}</Link>
    : <button type="button" aria-haspopup="dialog" onClick={() => open(item.editor)} className={className}>{content}</button>
}

function CommissionDraftEntry({ onClose }: { onClose: () => void }) {
  const draft = useLoad(async () => (await request<Row>({ url: "/config/game-commissions/", silent: true })).data)
  if (draft.data?.capability === "GAME_COMMISSION_DRAFT_V1")
    return <GameCommissionDraft catalog={draft.data} error={draft.error} onClose={onClose} onSaved={draft.reload} />
  return <Dialog open onOpenChange={open => { if (!open) onClose() }}>
    <DialogContent>
      <DialogHeader><DialogTitle>游戏抽成草稿</DialogTitle><DialogDescription>读取本店的游戏抽成配置。</DialogDescription></DialogHeader>
      <DataRegion label="游戏抽成配置" loading={draft.loading} hasSnapshot={!!draft.data} error={draft.error} retry={draft.reload}>
        <p className="text-sm">当前门店接口尚未提供游戏抽成草稿。</p>
      </DataRegion>
    </DialogContent>
  </Dialog>
}

export default function DictionariesPage() {
  const store = useCurrentStore()
  const auth = useAdminAuth()
  const [params] = useSearchParams()
  const location = useLocation()
  const section = params.get("section")
  const setup = store.status === "CONFIGURING"
  const permissionScope = JSON.stringify([auth.profile?.is_superuser, auth.profile?.permissions])
  const catalog = useLoad(async () => (await request<Row & QuickCatalog>({ url: "/dictionaries/" })).data, [permissionScope, store.slug])
  const groups = quickConfigGroups(catalog.data, setup, auth.hasPerm)
  const [opened, setOpened] = useState<{ editor: ConfigEditor; scope: string } | null>(null)
  const scope = JSON.stringify([auth.revision, store.slug, store.status, permissionScope, location.key])
  const editor = opened?.scope === scope ? opened.editor : null
  const focusTarget = useRef<{ element: HTMLElement; page: string } | null>(null)
  const previousSection = useRef(section)
  useLayoutEffect(() => {
    if (section === previousSection.current) return
    previousSection.current = section
    window.scrollTo({ top: 0, behavior: "instant" })
    document.getElementById("main-content")?.focus({ preventScroll: true })
  }, [section])
  useLayoutEffect(() => {
    if (editor || catalog.loading || catalog.error || !focusTarget.current) return
    const entry = focusTarget.current
    focusTarget.current = null
    if (
      document.activeElement !== document.body
      || window.location.href !== entry.page
      || !entry.element.isConnected
      || entry.element.matches(":disabled")
    ) return
    entry.element.focus({ preventScroll: true })
  }, [editor, catalog.loading, catalog.error, catalog.data])
  const open = (editor: ConfigEditor) => {
    const active = document.activeElement
    focusTarget.current = active instanceof HTMLElement && active !== document.body && active !== document.documentElement
      ? { element: active, page: window.location.href }
      : null
    setOpened({ editor, scope })
  }
  const close = () => {
    setOpened(null)
    void catalog.reload()
  }
  const type = dictionaryTypes.find(item => item.code === section)
  const showChecklist = !catalog.data || catalog.data.setup_evidence_capability === "SELECTED_RULES_V1"
  const fromChecklist = section === "checklist" && showChecklist
  const allowed = groups.some(group => group.entries.some(entry => "editor" in entry && entry.editor === editor))
  // Checklist evidence supplies its own scoped access during store setup and for authorized reviewers.
  const allowedByChecklist = fromChecklist && catalog.data?.setup_evidence?.some((row: Row) =>
    row.status !== "RESTRICTED" && checklistEditor(row.key, setup, auth.hasPerm) === editor)
  const visibleEditor = (allowed || allowedByChecklist) ? editor : null
  let page: ReactNode
  if (type) {
    page = <>
      <ReadErrorNotice error={catalog.error} retry={catalog.reload} hasSnapshot={!!catalog.data} />
      <DictionaryItems key={type.code} type={type.code} title={type.title} description={type.description}
        catalogReady={!!catalog.data && !catalog.loading && !catalog.error} reloadCatalog={catalog.reload} />
    </>
  } else if (fromChecklist) {
    page = <ConfigurationChecklist catalog={catalog} openEditor={open} />
  } else if (section === "points") {
    page = <div className="space-y-4">
      <SourcePageHeader title="积分规则" description="核对本店积分的抵扣比例、单笔上限和适用范围。">
        <Button variant="outline" asChild><Link to="/dictionaries">返回快捷配置</Link></Button>
      </SourcePageHeader>
      <PointsRedemptionConfig /><PointsUsageConfig />
    </div>
  } else {
    page = <div className="admin-source-page space-y-4">
      <SourcePageHeader title="快捷配置" description="选择要调整的本店规则，直接进入对应业务页面或配置窗口。" />
      <ReadErrorNotice error={catalog.error} retry={catalog.reload} hasSnapshot={!!catalog.data} />
      <div className="overflow-hidden rounded-lg border bg-card text-card-foreground">
        {showChecklist && <Link to="/dictionaries?section=checklist" className="group flex items-center gap-3 border-b px-5 py-4 transition-colors duration-[160ms] ease-out hover:bg-accent focus-visible:bg-accent focus-visible:outline-2 focus-visible:outline-ring motion-reduce:transition-none">
          <ClipboardCheck aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
          <span className="min-w-0 flex-1">
            <strong className="block text-sm font-semibold text-foreground group-hover:text-primary">{setup ? "开店设置清单" : "核心配置核对"}</strong>
            <span className="mt-1 block text-xs leading-5 text-muted-foreground">查看接单、押金和提现等规则的保存与确认记录。</span>
          </span>
          <span className="inline-flex shrink-0 items-center gap-1 text-sm font-medium text-primary">
            打开清单
            <ArrowRight aria-hidden="true" className="size-4 transition-transform duration-[160ms] ease-out group-hover:translate-x-0.5 motion-reduce:transition-none motion-reduce:group-hover:translate-x-0" />
          </span>
        </Link>}
        {catalog.loading && !catalog.data && <div role="status" aria-label="正在读取业务配置入口" className="h-12 animate-pulse border-b bg-muted motion-reduce:animate-none" />}
        <div className="divide-y divide-border/70">
          {groups.map(({ title, entries }) => (
            <section key={title} aria-label={title} className="grid grid-cols-[128px_minmax(0,1fr)] gap-4 px-5 py-4">
              <h2 className="pt-1.5 text-sm font-semibold text-foreground">{title}</h2>
              <ul className="grid grid-cols-3 gap-x-4">
                {entries.map(item => <li key={item.title}><ShortcutEntry item={item} open={open} /></li>)}
              </ul>
            </section>
          ))}
        </div>
      </div>
    </div>
  }
  return <>
    {page}
    {visibleEditor === "order-account-fields" && <OrderAccountFields onClose={close} />}
    {visibleEditor === "game-commission" && <CommissionDraftEntry onClose={close} />}
    {visibleEditor === "payment-rules" && <PaymentRules onClose={close} />}
    {visibleEditor === "withdraw" && <WithdrawConfig onClose={close} />}
    {visibleEditor === "room-confirmation" && <RoomConfirmationConfig onClose={close} />}
    {visibleEditor === "reservation-deadlines" && <ReservationDeadlineConfig onClose={close} />}
    {visibleEditor === "commission" && <DefaultCommission onClose={close} />}
    {(visibleEditor === "capacity" || visibleEditor === "grab" || visibleEditor === "timeout" || visibleEditor === "traffic") && <OrderConfig kind={visibleEditor} onClose={close} />}
  </>
}
