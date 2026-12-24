import { DataValue, DataRegion } from "@/components/page-data-state"
import { coinText, coinUnit, ORDER_STATES, orderStatusText, useCurrentStore, type OrderStatus } from "@pilot/shared"
import { useState } from "react"
import { useNavigate } from "react-router"
import {
  ArrowUpRight,
  ArrowRight,
  Medal,
  BanknoteArrowDown, CircleMinus, ClipboardCheck, ClipboardPlus, CreditCard,
  Gamepad2, Gift, HandCoins, Hourglass, LockKeyhole, ReceiptText,
  RotateCcw, ShieldCheck, Wallet, type LucideIcon,
  UsersRound,
  Banknote,
  ChevronRight,
  Clock,
  Headphones,
} from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Label } from "@pilot/shared/ui"
import { Badge } from "@/components/ui/badge"
import { Switch } from "@/components/ui/switch"
import { ChartContainer, ChartTooltip, ChartTooltipContent } from "@/components/ui/chart"
import { BarChart, Bar, CartesianGrid, XAxis, YAxis } from "recharts"
import { Table, TableHeader, TableBody, TableRow, TableHead, TableCell } from "@/components/ui/table"
import {
  DataPageState,
  DataTable,
  Feedback,
  PageHeader,
  RefreshButton,
  Status,
  useLiveReload,
  useLoad,
  type Row,
} from "@/components/business"
import { dashboardApi, playerDashboardApi } from "@/api/modules"
import { useAdminAuth } from "@/lib/auth"
import {
  amountToPilotCoin,
  formatDateTime,
  numberText,
  providerNames,
} from "@/lib/format"
import { GENDER } from "@/lib/dict"

const money = (value: unknown, units?: Parameters<typeof amountToPilotCoin>[1]) =>
  value == null ? "—" : amountToPilotCoin(value as number, units)

type Queue = {
  label: string
  field: string
  path: string
  permission: string
  detail?: (data: Row) => string
}
const queues: Array<{ title: string; icon: typeof Banknote; items: Queue[] }> =
  [
    {
      title: "财务",
      icon: Banknote,
      items: [
        {
          label: "待审核提现",
          field: "pending_withdraw_total",
          path: "/withdrawals?status=PENDING",
          permission: "withdraw:view",
          detail: (data) =>
            `未领取 ${numberText(data.pending_withdraw_unclaimed)} · 我已领取 ${numberText(data.pending_withdraw_mine)}`,
        },
        {
          label: "待审核报单",
          field: "pending_report_total",
          path: "/reports?status=PENDING&exclude_direct_test=1",
          permission: "report:view",
          detail: (data) =>
            `订单状态待核对 ${numberText(data.pending_report_order_blocked_total)}`,
        },
        {
          label: "待结算平台补贴",
          field: "pending_subsidy_total",
          path: "/wallets",
          permission: "wallet:view",
          detail: (data) =>
            `${money(data.pending_subsidy_amount, data.pending_subsidy_coin_units_per_coin)} ${coinUnit()} · 可能仍在售后期`,
        },
      ],
    },
    {
      title: "客服",
      icon: Headphones,
      items: [
        {
          label: "已支付待接单",
          field: "pending_paid_total",
          path: "/orders?queue=paid_pending&exclude_direct_test=1",
          permission: "order:view",
          detail: (data) =>
            `客服派单 ${numberText(data.pending_paid_routes?.staff)} · 公开接单 ${numberText(data.pending_paid_routes?.public)}`,
        },
        {
          label: "待确认预约",
          field: "pending_reservation_total",
          path: "/reservations?status=pending",
          permission: "order:view",
        },
        {
          label: "已确认待转单",
          field: "confirmed_reservation_total",
          path: "/reservations?status=confirmed",
          permission: "order:view",
        },
        {
          label: "未读客服会话",
          field: "unread_chat_session_total",
          path: "/chat?only_unread=1",
          permission: "chat:view",
        },
      ],
    },
    {
      title: "售后",
      icon: Clock,
      items: [
        {
          label: "处理中售后",
          field: "open_aftersale_order_total",
          path: "/orders?aftersale_status=OPEN&exclude_direct_test=1",
          permission: "order:view",
        },
        {
          label: "未回复评价",
          field: "unreplied_evaluation_total",
          path: "/evaluations?has_reply=0",
          permission: "evaluation:view",
        },
        {
          label: "待处理权益",
          field: "pending_claim_total",
          path: "/club-claims?status=PENDING",
          permission: "engagement:fulfill",
        },
        {
          label: "交付中权益",
          field: "fulfilling_claim_total",
          path: "/club-claims?status=FULFILLING",
          permission: "engagement:fulfill",
        },
      ],
    },
  ]
export default function DashboardPage() {
  const store = useCurrentStore()
  const { hasPerm, profile } = useAdminAuth()
  const navigate = useNavigate()
  const result = useLoad(async () => (await dashboardApi.stats(true)).data)
  const [pendingOnly, setPendingOnly] = useState(true)
  const [view, setView] = useState<"all" | "support" | "finance">("all")
  useLiveReload(result.reload)
  const data = result.data || {}
  const recentOrders = (data.recent_orders || []).slice(0, 4)
  const today = data.daily_new_orders?.at(-1)?.date
  const roles = (profile?.roles || []).map((role: Row) => role.code)
  const supportView =
    profile?.is_superuser ||
    roles.includes("support") ||
    roles.includes("super_admin")
  const financeView =
    profile?.is_superuser ||
    roles.includes("finance") ||
    roles.includes("super_admin")
  const paid = { label: "已支付待接单", icon: CreditCard, value: numberText(data.pending_paid_total), unit: "单", note: "客服与公开接单队列", path: "/orders?queue=paid_pending&exclude_direct_test=1", permission: "order:view" }
  const unpaid = { label: "未支付待接单", icon: Clock, value: numberText(data.pending_unpaid_total), unit: "单", note: "支付完成后才可派单", path: "/orders?queue=unpaid_pending&exclude_direct_test=1", permission: "order:view" }
  const inService = { label: "服务中", icon: Headphones, value: numberText(data.order_status?.IN_SERVICE ?? (data.order_status ? 0 : null)), unit: "单", note: "当前履约中的服务订单", path: "/orders?order_status=IN_SERVICE&exclude_direct_test=1", permission: "order:view" }
  const metricGroups = {
    all: [
      { label: "今日新增订单", icon: ClipboardPlus, value: numberText(data.today_order_total), unit: "单", note: `服务 ${numberText(data.today_service_order_total)} · 礼物 ${numberText(data.today_gift_order_total)} · 含未支付及取消`, path: today ? `/orders?created_day=${today}&exclude_direct_test=1` : "", permission: "order:view" },
      paid, inService,
      { label: "累计订单净额", icon: ReceiptText, value: money(data.order_amount_total, data.order_coin_units_per_coin), unit: coinUnit(), note: "已扣退款 · 非平台利润", path: "/orders?exclude_direct_test=1", permission: "order:view" },
    ],
    support: [paid, unpaid, inService, { label: "待审核报单", icon: ClipboardCheck, value: numberText(data.pending_report_total), unit: "条", note: "包含订单状态待核对记录", path: "/reports?status=PENDING&exclude_direct_test=1", permission: "report:view" }],
    finance: [
      { label: "待审核提现", icon: Wallet, value: numberText(data.pending_withdraw_total), unit: "笔", note: `未领取 ${numberText(data.pending_withdraw_unclaimed)} · 我已领取 ${numberText(data.pending_withdraw_mine)}`, path: "/withdrawals?status=PENDING", permission: "withdraw:view" },
      { label: "今日订单退款", icon: RotateCcw, value: money(data.today_refund_amount, data.order_coin_units_per_coin), unit: coinUnit(), note: `${numberText(data.today_refund_orders)} 单 / ${numberText(data.today_refund_operations)} 次 · 退回老板余额`, path: today ? `/orders?refund_day=${today}&exclude_direct_test=1` : "", permission: "order:view" },
      { label: "平台补贴净支出", icon: HandCoins, value: Number.isFinite(data.today_subsidy_paid) && Number.isFinite(data.today_subsidy_recovered) ? amountToPilotCoin(data.today_subsidy_paid - data.today_subsidy_recovered, data.today_subsidy_coin_units_per_coin) : "—", unit: coinUnit(), note: "已支付减已追回 · 非平台利润", path: "/wallets", permission: "wallet:view" },
      { label: "待结算平台补贴", icon: Hourglass, value: numberText(data.pending_subsidy_total), unit: "单", note: `${money(data.pending_subsidy_amount, data.pending_subsidy_coin_units_per_coin)} ${coinUnit()} · 等待审核或售后期`, path: "/wallets", permission: "wallet:view" },
    ],
  }
  const metrics = metricGroups[view]
  const days = data.daily_new_orders || []
  const statusTotal = Object.values(data.order_status || {}).reduce<number>(
    (sum, value) => sum + Number(value || 0),
    0
  )
  return <DataPageState loading={result.loading} hasSnapshot={!!result.data} error={result.error} retry={result.reload} skeleton="dashboard">
    <div className="admin-dashboard mx-auto flex max-w-[1600px] flex-col gap-4">
      <PageHeader
        title="运营工作台"
        tag={store.name}
        description={`查看本店待办事项和运营数据 · 开始读取：${formatDateTime(data.snapshot_at)}（北京时间）`}
      >
        {hasPerm("roi:view") && <Button variant="outline" onClick={() => navigate("/operating-roi")}>经营 ROI<ArrowUpRight className="size-4" /></Button>}
        <RefreshButton loading={result.loading} reload={result.reload} />
        {hasPerm("order:view") && <Button onClick={() => navigate("/orders?queue=paid_pending&exclude_direct_test=1")}><Headphones className="size-4" />客服待派<Badge variant="secondary" className="ml-1 px-2">{numberText(data.pending_paid_total)}</Badge></Button>}
      </PageHeader>
      <Feedback variant="inline" message={result.error} retry={result.reload} />
      {<>
        <section aria-labelledby="dashboard-pending-heading" className="overflow-hidden rounded-lg border bg-card">
          <div className="flex flex-wrap items-center justify-between gap-3 border-b px-4 py-3">
            <div>
              <h2 id="dashboard-pending-heading" className="text-base font-semibold">待处理事项</h2>
              <p className="mt-0.5 text-xs text-muted-foreground">操作前请核对最新状态</p>
            </div>
            <label htmlFor="admin-pending-only" className="flex min-h-11 items-center gap-2 text-sm">仅看有待办<Switch id="admin-pending-only" checked={pendingOnly} onCheckedChange={setPendingOnly} /></label>
          </div>
          <div className="grid grid-cols-3 divide-x">
            {queues.map(group => {
              const permitted = group.items.filter(item => hasPerm(item.permission))
              const entries = permitted.map(item => {
                const raw = data[item.field]
                const value = typeof raw === "number" && Number.isFinite(raw) ? raw : null
                return { ...item, value }
              })
              const visible = entries.filter(entry => !pendingOnly || entry.value === null || entry.value > 0)
              const pendingCount = entries.filter(entry => entry.value !== null && entry.value > 0).length
              const unknownCount = entries.filter(entry => entry.value === null).length
              const badgeText = !entries.length
                ? "暂无权限"
                : pendingCount > 0
                  ? unknownCount > 0 ? `有待办 · ${unknownCount} 项待核对` : "有待办"
                  : unknownCount > 0 ? "待核对" : "暂无待办"
              const badgeClass = pendingCount > 0
                ? "border-primary/20 bg-primary/5 text-primary"
                : unknownCount > 0
                  ? "border-warning/30 bg-warning/5 text-warning-foreground dark:text-warning"
                  : "text-muted-foreground"
              return <section key={group.title} className="min-w-0 px-4 py-3">
                <div className="mb-2 flex items-center justify-between gap-2">
                  <h3 className="flex items-center gap-2 text-sm font-semibold">
                    <group.icon className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                    {group.title}
                  </h3>
                  <Badge variant="outline" className={badgeClass}>{badgeText}</Badge>
                </div>
                {visible.length > 0 ? (
                  <div className="-mx-2 divide-y">
                    {visible.map(entry => {
                      const unit = entry.field.includes("withdraw") ? "笔" : /report|claim|evaluation|chat/.test(entry.field) ? "条" : "单"
                      const detail = entry.detail?.(data)
                      return <button
                        type="button"
                        key={entry.field}
                        className="group flex w-full items-center gap-2 px-2 py-2 text-left transition-colors duration-[160ms] hover:bg-muted/50 focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-ring motion-reduce:transition-none"
                        onClick={() => navigate(entry.path)}
                      >
                        <span className="min-w-0 flex-1">
                          <span className="block text-[13px] font-medium leading-5">{entry.label}</span>
                          {detail && <span className="mt-0.5 block truncate text-xs leading-5 text-muted-foreground" title={detail}>{detail}</span>}
                        </span>
                        {entry.value === null && (
                          <span className="shrink-0 text-xs text-muted-foreground">{result.loading ? "读取中" : "待核对"}</span>
                        )}
                        <strong className={"shrink-0 whitespace-nowrap text-base tabular-nums " + (entry.value !== null && entry.value > 0 ? "text-primary" : "text-muted-foreground")}>
                          <DataValue known={entry.value !== null} loading={result.loading}>{numberText(entry.value)}</DataValue>
                          {entry.value !== null && <small className="ml-1 text-xs font-normal">{unit}</small>}
                        </strong>
                        <ChevronRight className="size-3.5 shrink-0 text-muted-foreground transition-transform duration-[160ms] group-hover:translate-x-0.5 motion-reduce:transition-none motion-reduce:transform-none" aria-hidden="true" />
                      </button>
                    })}
                  </div>
                ) : (
                  <p className="py-2 text-xs leading-5 text-muted-foreground">
                    {!entries.length ? "暂无查看权限" : pendingOnly ? "暂无待处理事项，可关闭筛选查看全部队列" : "暂无待处理事项"}
                  </p>
                )}
              </section>
            })}
          </div>
          <div className="border-t px-4 py-2 text-xs text-muted-foreground">各队列独立展示，数量不可直接相加</div>
        </section>
        <section aria-label="经营指标" className="overflow-hidden rounded-lg border bg-card">
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
            <div>
              <h2 className="text-base font-semibold">经营指标</h2>
              <p className="mt-0.5 text-xs text-muted-foreground">订单统计不含直接支付测试单</p>
            </div>
            <div className="flex rounded-lg border bg-background p-0.5" role="group" aria-label="经营指标视角">
              {([
                ["all", "管理员视角"],
                ...(supportView ? [["support", "客服视角"]] : []),
                ...(financeView ? [["finance", "财务视角"]] : []),
              ] as Array<[typeof view, string]>).map(([value, label]) => (
                <Button key={value} type="button" variant={view === value ? "secondary" : "ghost"} size="sm" className="h-8 px-3 text-xs" aria-pressed={view === value} onClick={() => setView(value)}>
                  {label}
                </Button>
              ))}
            </div>
          </div>
          <dl className="grid grid-cols-4 divide-x border-t">
            {metrics.map((metric) => {
              const Icon = metric.icon
              return <div key={metric.label} className="flex min-w-0 flex-col px-4 py-3">
                <dt className="flex items-center justify-between gap-2 text-xs font-medium text-muted-foreground">
                  <span>{metric.label}</span>
                  <Icon className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                </dt>
                <dd className="mt-2 flex flex-wrap items-baseline gap-1">
                  <span className="text-2xl leading-8 font-semibold tracking-[-0.02em] tabular-nums">
                    <DataValue>{metric.value}</DataValue>
                  </span>
                  <span className="text-xs text-muted-foreground">{metric.unit}</span>
                </dd>
                <p className="mt-1 text-xs leading-5 text-muted-foreground">{metric.note}</p>
                {metric.path && hasPerm(metric.permission) && (
                  <button type="button" className="mt-auto inline-flex min-h-8 items-center gap-1 self-start pt-2 text-xs font-medium text-primary transition-colors duration-[160ms] hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring motion-reduce:transition-none" onClick={() => navigate(metric.path)}>
                    查看明细<ArrowRight className="size-3" aria-hidden="true" />
                  </button>
                )}
              </div>
            })}
          </dl>
        </section>
        <section className="rounded-lg border bg-card px-4 py-3">
          <div className="flex flex-wrap items-center gap-4">
            <div className="min-w-40 flex-1">
              <h2 className="flex items-center gap-2 text-base font-semibold">
                <UsersRound className="size-4 text-muted-foreground" aria-hidden="true" />
                账号规模
              </h2>
              <p className="mt-0.5 text-xs text-muted-foreground">仅{store.name}账号数量</p>
            </div>
            <dl className="grid min-w-[320px] flex-[3] grid-cols-3 divide-x">
              {([["user_total", "全部账号"], ["customer_total", "老板"], ["provider_total", "陪玩"]] as const).map(([field, label]) => (
                <div key={field} className="min-w-0 px-4">
                  <dt className="text-xs text-muted-foreground">{label}</dt>
                  <dd className="mt-1 text-xl font-semibold tabular-nums"><DataValue>{numberText(data[field])}</DataValue></dd>
                </div>
              ))}
            </dl>
          </div>
        </section>
        <div className="grid min-w-0 grid-cols-[1.45fr_1fr] overflow-hidden rounded-lg border bg-card">
          <section className="min-w-0 p-4">
            <div className="mb-3">
              <h2 className="text-base font-semibold">近七日下单趋势</h2>
              <p className="mt-0.5 text-xs text-muted-foreground">订单数含未支付和取消 · 净额已扣当前退款，非当日收入</p>
            </div>
            {days.length ? (
              <>
                <ChartContainer config={{ count: { label: "新增订单", color: "var(--primary)" } }} className="h-[220px] w-full">
                  <BarChart data={days} margin={{ top: 12, right: 8, left: -16, bottom: 0 }}>
                    <CartesianGrid vertical={false} strokeDasharray="4 4" />
                    <XAxis dataKey="date" tickFormatter={value => String(value).slice(5)} tickLine={false} axisLine={false} />
                    <YAxis allowDecimals={false} tickLine={false} axisLine={false} />
                    <ChartTooltip content={<ChartTooltipContent />} />
                    <Bar dataKey="count" fill="var(--color-count)" radius={[5, 5, 0, 0]} maxBarSize={34} />
                  </BarChart>
                </ChartContainer>
                <div className="mt-2 grid grid-cols-7 gap-1">
                  {days.map((day: Row) => (
                    <button
                      type="button"
                      key={day.date}
                      disabled={!hasPerm("order:view")}
                      onClick={() => navigate(`/orders?created_day=${day.date}&exclude_direct_test=1`)}
                      className="min-w-0 rounded-md border px-1 py-2 text-center transition-colors duration-[160ms] hover:border-primary/40 disabled:opacity-50 motion-reduce:transition-none"
                    >
                      <span className="block text-xs text-muted-foreground">{String(day.date).slice(5)}</span>
                      <strong className="mt-1 block text-xs">{day.count} 单</strong>
                      <span className="mt-1 block truncate text-xs text-muted-foreground" title={`${money(day.net_amount, data.order_coin_units_per_coin)} ${coinUnit()}`}>{money(day.net_amount, data.order_coin_units_per_coin)} {coinUnit()}</span>
                    </button>
                  ))}
                </div>
              </>
            ) : (
              <div className="grid h-[220px] place-items-center text-sm text-muted-foreground">
                {result.data ? "暂无趋势数据" : <Status readState={result.loading ? "loading" : result.error ? "error" : "unread"} />}
              </div>
            )}
          </section>
          <section className="min-w-0 border-l p-4">
            <div className="mb-3">
              <h2 className="text-base font-semibold">当前订单状态</h2>
              <p className="mt-0.5 text-xs text-muted-foreground">全部历史订单的当前状态快照</p>
            </div>
            <div className="space-y-3">
              {(Object.keys(ORDER_STATES) as OrderStatus[]).map((status) => {
                const known = !!data.order_status
                const count = known ? Number(data.order_status[status] ?? 0) : null
                const pct = statusTotal && count != null ? count / statusTotal * 100 : 0
                return <button
                  type="button"
                  key={status}
                  disabled={!hasPerm("order:view")}
                  onClick={() => navigate(`/orders?order_status=${status}&exclude_direct_test=1`)}
                  className="grid min-h-8 w-full grid-cols-[72px_minmax(60px,1fr)_36px_42px] items-center gap-2 text-left transition-colors duration-[160ms] hover:text-foreground disabled:opacity-50 motion-reduce:transition-none"
                >
                  <Status value={status} label={orderStatusText(status, "admin")} />
                  <span className="h-2 overflow-hidden rounded-full bg-muted">
                    <span className={"block h-full rounded-full " + (status === "COMPLETED" ? "bg-success" : status === "PENDING" ? "bg-warning" : status === "IN_SERVICE" ? "bg-primary" : "bg-muted-foreground/40")} style={{ width: `${pct}%` }} />
                  </span>
                  <strong className="text-right text-xs tabular-nums">{numberText(count)}</strong>
                  <span className="text-right text-xs text-muted-foreground"><DataValue known={known}>{Math.round(pct)}%</DataValue></span>
                </button>
              })}
            </div>
          </section>
        </div>
        <section className="min-w-0 overflow-hidden rounded-lg border bg-card">
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
            <div>
              <h2 className="text-base font-semibold">最近创建的订单</h2>
              <p className="mt-0.5 text-xs text-muted-foreground">
                最近 <DataValue known={Array.isArray(data.recent_orders)}>{Math.min(data.recent_orders?.length || 0, 4)}</DataValue> 笔 · 订单金额已计优惠，未扣退款
              </p>
            </div>
            {hasPerm("order:view") && <Button variant="outline" size="sm" onClick={() => navigate("/orders")}>查看全部<ChevronRight className="size-3.5" /></Button>}
          </div>
          <div className="overflow-x-auto border-t">
            <Table className="min-w-[900px]">
              <TableHeader>
                <TableRow>
                  <TableHead>订单号</TableHead>
                  <TableHead>老板</TableHead>
                  <TableHead>陪玩</TableHead>
                  <TableHead>服务</TableHead>
                  <TableHead className="text-right">订单金额</TableHead>
                  <TableHead>订单状态</TableHead>
                  <TableHead>支付状态</TableHead>
                  <TableHead>下单时间</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {recentOrders.map((row: Row) => (
                  <TableRow key={row.id}>
                    <TableCell className="min-w-60">
                      <button type="button" disabled={!hasPerm("order:view")} className="text-xs whitespace-nowrap text-primary hover:underline disabled:text-muted-foreground" onClick={() => navigate(`/orders?detail=${row.id}`)}>{row.entity_no || row.order_no}</button>
                    </TableCell>
                    <TableCell>{row.customer_name}</TableCell>
                    <TableCell>{providerNames(row)}</TableCell>
                    <TableCell className="max-w-52 truncate" title={row.service_name_snapshot}>{row.service_name_snapshot}</TableCell>
                    <TableCell className="whitespace-nowrap text-right font-medium tabular-nums">{amountToPilotCoin(row.amount, row.coin_units_per_coin)} {coinUnit()}</TableCell>
                    <TableCell><Status value={row.status} label={row.status_display} /></TableCell>
                    <TableCell><Status value={row.payment_status} /></TableCell>
                    <TableCell className="whitespace-nowrap tabular-nums text-muted-foreground">{formatDateTime(row.created_at)}</TableCell>
                  </TableRow>
                ))}
                {!recentOrders.length && (
                  <TableRow>
                    <TableCell colSpan={8} className="h-40 text-center text-muted-foreground">
                      <DataRegion label="最近订单" loading={result.loading} hasSnapshot={!!result.data} error={result.error} retry={result.reload}>
                        <span>暂无最近订单</span>
                      </DataRegion>
                    </TableCell>
                  </TableRow>
                )}
              </TableBody>
            </Table>
          </div>
        </section>
      </>}
    </div>
  </DataPageState>
}

export function PlayerDashboardPage() {
  const [dates, setDates] = useState({ start_date: "", end_date: "" })
  const [query, setQuery] = useState({ start_date: "", end_date: "" })
  const [error, setError] = useState("")
  const result = useLoad(
    async () => (await playerDashboardApi.stats(query, true)).data,
    [JSON.stringify(query)]
  )
  useLiveReload(result.reload)
  const data = result.data || {}
  const metric = (
    pairs: [string, string, LucideIcon][],
    source: Row,
    title?: string
  ) => {
    const rows: [string, string, LucideIcon][][] = []
    for (let index = 0; index < pairs.length; index += 4) {
      rows.push(pairs.slice(index, index + 4))
    }
    return (
      <section className="overflow-hidden rounded-lg border bg-card">
        {title && <h2 className="border-b px-4 py-3 text-base font-semibold">{title}</h2>}
        {rows.map((row, rowIndex) => (
          <dl key={rowIndex} className={"grid grid-cols-4 divide-x" + (rowIndex > 0 ? " border-t" : "")}>
            {row.map(([key, label, Icon]) => (
              <div key={key} className="min-w-0 px-4 py-3">
                <dt className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
                  <span>{label}</span>
                  <Icon size={16} className="shrink-0 text-muted-foreground" aria-hidden="true" />
                </dt>
                <dd className="mt-1.5 text-xl font-semibold tabular-nums">
                  <DataValue known={source?.[key] != null} loading={result.loading}>
                    {amountToPilotCoin(source?.[key], source?.coin_units_per_coin)}
                  </DataValue>
                  <small className="ml-1 text-xs font-normal text-muted-foreground">{coinUnit()}</small>
                </dd>
              </div>
            ))}
          </dl>
        ))}
      </section>
    )
  }
  return (
    <DataPageState
      loading={result.loading}
      hasSnapshot={!!result.data}
      error={result.error}
      retry={result.reload}
      skeleton="player-dashboard"
    >
      {
        <div className="space-y-4">
          <PageHeader
            title="陪玩业绩"
            description="订单按创建日期统计，退款与净额以当前快照为准。"
            filterDescription="日期作用于订单净额、分账占比和排行；账户与提现仍为全量快照。"
            filters={<form
            className="admin-filter-form flex flex-wrap items-end gap-3"
            onSubmit={(event) => {
              event.preventDefault()
              if (
                dates.start_date &&
                dates.end_date &&
                dates.start_date > dates.end_date
              ) {
                setError("开始日期不能晚于结束日期。")
                return
              }
              setError("")
              setQuery({ ...dates })
            }}
          >
            <div className="space-y-2">
              <Label htmlFor="start-date">开始日期</Label>
              <Input
                id="start-date"
                type="date"
                value={dates.start_date}
                onChange={(event) =>
                  setDates({ ...dates, start_date: event.target.value })
                }
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="end-date">结束日期</Label>
              <Input
                id="end-date"
                type="date"
                value={dates.end_date}
                onChange={(event) =>
                  setDates({ ...dates, end_date: event.target.value })
                }
              />
            </div>
            <Button type="submit">查询</Button>
            <Button
              type="button"
              variant="outline"
              onClick={() => {
                setDates({ start_date: "", end_date: "" })
                setQuery({ start_date: "", end_date: "" })
                setError("")
              }}
            >
              全部时间
            </Button>
          </form>}
          >
            <RefreshButton loading={result.loading} reload={result.reload} />
          </PageHeader>

          <Feedback message={error || result.error} retry={result.reload} />
          {(
              <>
                <p className="text-xs text-muted-foreground">
                  开始读取：{formatDateTime(data.snapshot_at)} ·
                  订单净额按筛选日期统计，账户与提现为全量快照。
                </p>
                {metric(
                  [
                    ["total_amount", "订单净额", ReceiptText],
                    ["game_amount", "游戏单", Gamepad2],
                    ["gift_amount", "礼物单", Gift],
                    ["male_game", "男陪游戏单", Gamepad2],
                    ["female_game", "女陪游戏单", Gamepad2],
                    ["male_gift", "男陪礼物单", Gift],
                    ["female_gift", "女陪礼物单", Gift],
                  ],
                  data.kpi
                )}
                <div className="grid grid-cols-3 divide-x overflow-hidden rounded-lg border bg-card">
                  <ShareChart
                    title="订单净额占比" known={!!data.kpi} loading={result.loading} error={result.error} retry={result.reload}
                    first={data.kpi?.game_amount}
                    second={data.kpi?.gift_amount}
                    units={data.kpi?.coin_units_per_coin}
                    labels={["游戏单", "礼物单"]}
                  />
                  <ShareChart
                    title="游戏单分账占比" known={!!data.kpi} loading={result.loading} error={result.error} retry={result.reload}
                    first={data.kpi?.male_game}
                    second={data.kpi?.female_game}
                    units={data.kpi?.coin_units_per_coin}
                    labels={["男陪", "女陪"]}
                    hint="仅含已标注性别的陪玩分账"
                  />
                  <ShareChart
                    title="礼物单分账占比" known={!!data.kpi} loading={result.loading} error={result.error} retry={result.reload}
                    first={data.kpi?.male_gift}
                    second={data.kpi?.female_gift}
                    units={data.kpi?.coin_units_per_coin}
                    labels={["男陪", "女陪"]}
                    hint="仅含已标注性别的陪玩分账"
                  />
                </div>
                {data.income_review?.order_count > 0 && (
                  <Feedback
                    message={`有 ${data.income_review.order_count} 单、${data.income_review.provider_count} 位陪玩的分账收益待核对${data.income_review.unidentified_count ? `，另有 ${data.income_review.unidentified_count} 条归属不明` : ""}。请核对退款与钱包流水，暂不计入收益排行。`}
                  />
                )}
                <div className="grid grid-cols-3 gap-4">
                  {[
                    ["amount", "接单额榜", "接单额"],
                    ["income", "分账收益榜", "分账收益"],
                    ["count", "接单量榜", "接单量"],
                  ].map(([key = "", title = "", amount = ""]) => (
                    <div key={key} className="min-w-0">
                      <DataTable
                        title={`${title} Top 10`}
                        titleIcon={Medal}
                        snapshotAvailable={Array.isArray(data.rank?.[key])} loading={result.loading} error={result.error} retry={result.reload}
                        rows={(data.rank?.[key] || []).map(
                          (row: Row, index: number) => ({
                            ...row,
                            rank: index + 1,
                          })
                        )}
                        rowKey="escort_no"
                        minWidth={560}
                        columnWidths={{ rank: 48, escort_no: 128, gender: 64, value: 104 }}
                        columns={[
                          { key: "rank", label: "#" },
                          { key: "nickname", label: "昵称" },
                          { key: "escort_no", label: "编号" },
                          {
                            key: "gender",
                            label: "性别",
                            render: (row) =>
                              GENDER[row.gender]?.label || "未知",
                          },
                          {
                            align: "right",
                            key: "value",
                            label: amount,
                            render: (row) =>
                              key === "count"
                                ? `${numberText(row.value)} 单`
                                : `${amountToPilotCoin(row.value, key === "income" ? data.income_coin_units_per_coin : data.kpi?.coin_units_per_coin)} ${coinUnit()}`,
                          },
                        ]}
                      />
                    </div>
                  ))}
                </div>
                {metric(
                  [
                    ["total_deposit", "押金总数", ShieldCheck],
                    ["total_penalty", "罚款总数", CircleMinus],
                    ["total_reward", "奖励总数", Medal],
                    ["total_wallet", "钱包总额", Wallet],
                    ["frozen_amount", "冻结金额", LockKeyhole],
                    ["settled_salary", "已通过提现申请额", BanknoteArrowDown],
                  ],
                  data.secondary,
                  "账户与提现"
                )}
              </>
          )}
        </div>
      }
    </DataPageState>
  )
}
function ShareChart({
  title,
  first,
  second,
  units,
  labels,
  hint,
  known,
  loading,
  error,
  retry,
}: {
  known: boolean
  loading: boolean
  error?: string | null
  retry: () => void
  title: string
  first: unknown
  second: unknown
  units?: Parameters<typeof amountToPilotCoin>[1]
  labels: [string, string]
  hint?: string
}) {
  const a = Number(first),
    b = Number(second),
    total = a + b
  const hasData = Number.isFinite(total) && a >= 0 && b >= 0 && total > 0
  const ratio = hasData ? (a / total) * 100 : 0
  return (
    <section className="min-w-0 space-y-3 px-4 py-3">
      <div>
        <h2 className="text-base font-semibold">{title}</h2>
        {hint && <p className="mt-0.5 text-xs text-muted-foreground">{hint}</p>}
      </div>
      <DataRegion label={title} loading={loading} hasSnapshot={known} error={error} retry={retry}>{hasData ? (
        <>
          <div
            className="mx-auto grid size-36 place-items-center rounded-full"
            role="img"
            aria-label={`${labels[0]} ${ratio.toFixed(1)}%，${labels[1]} ${(100 - ratio).toFixed(1)}%`}
            style={{
              background: `conic-gradient(#2563eb ${ratio}%,#7dd3fc ${ratio}% 100%)`,
            }}
          >
            <div className="grid size-24 place-items-center rounded-full bg-card text-center">
              <div>
                <p className="text-xs text-muted-foreground">{coinText("合计浪花")}</p>
                <p className="mt-1 text-sm font-semibold">
                  {amountToPilotCoin(total, units)}
                </p>
              </div>
            </div>
          </div>
          <div className="space-y-2">
            {[
              [labels[0], a, ratio],
              [labels[1], b, 100 - ratio],
            ].map(([label, value, percent], index) => (
              <div
                key={label}
                className="flex items-center justify-between gap-2 text-xs"
              >
                <span className="flex items-center gap-2">
                  <i
                    className={`size-2.5 rounded-full ${index === 0 ? "bg-blue-600" : "bg-sky-300"}`}
                  />
                  {label}
                </span>
                <span>
                  {amountToPilotCoin(Number(value), units)} {coinText(" 浪花 ·")}{" "}
                  {Number(percent).toFixed(1)}%
                </span>
              </div>
            ))}
          </div>
        </>
      ) : (
        <p className="grid min-h-40 place-items-center text-sm text-muted-foreground">
          暂无可展示数据
        </p>
      )}</DataRegion>
    </section>
  )
}
