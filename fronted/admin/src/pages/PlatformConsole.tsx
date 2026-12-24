import {
  PlatformReadStatus,
  PlatformStoreStatus,
} from "@/components/PlatformStoreStatus"
import { DataValue, DataRegion } from "@/components/page-data-state"
import { useEffect, useLayoutEffect, useMemo, useState } from "react"
import { Navigate, Route, Routes, useLocation, useNavigate } from "react-router"
import {
  ChevronDown,
  ChevronRight,
  CircleHelp,
  ClipboardList,
  Headphones,
  LogOut,
  Moon,
  RefreshCw,
  ShieldCheck,
  Sun,
  Users,
} from "lucide-react"
import { formatDateTime, useResource, syncThemeColor } from "@pilot/shared"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { AdminSidebar } from "@/components/AdminSidebar"
import type { NavigationDomain } from "@/lib/navigation"
import {
  clearPlatformSession,
  PLATFORM_AUTHORIZATION_DENIED_EVENT,
  platformRequest,
  type PlatformProfile,
  type PlatformStore,
  type PlatformStoreDirectory,
} from "@/lib/platform-session"
import {
  hasPlatformOrderReadAccess,
  hasPlatformOrderRole,
} from "@/lib/platform-orders"
import { PlatformOtpSetup } from "@/components/PlatformOtpSetup"
import { PlatformAccounts } from "@/components/PlatformAccounts"
import { PlatformPassRefundShortfalls } from "@/components/PlatformPassRefundShortfalls"
import { PlatformWithdrawals } from "@/components/PlatformWithdrawals"
import { PlatformWeChatRechargeRefunds } from "@/components/PlatformWeChatRechargeRefunds"
import { PlatformAftersaleAdjustments } from "@/components/PlatformAftersaleAdjustments"
import { PlatformStoreManagement } from "@/components/PlatformStoreManagement"
import { PlatformGuaranteeClosureDirectory } from "@/components/PlatformGuaranteeClosure"
import { PlatformCompliance } from "@/components/PlatformCompliance"
import { Feedback, PageHeader } from "@/components/business"
import PlatformOrders from "./PlatformOrders"
import { PlatformModulesPage } from "./ModuleCenter"
import "./saas.css"

type Aggregate = {
  complete: boolean
  generated_at: string
  partial_totals: { orders: number; bosses: number; providers: number } | null
  stores: {
    slug: string
    name: string
    status: string
    read_at: string | null
    counts: { orders: number; bosses: number; providers: number } | null
  }[]
}

export default function PlatformConsole() {
  const [revision, setRevision] = useState(0)
  const identity = useResource(
    () => platformRequest<PlatformProfile>("profile"),
    [revision]
  )
  const directory = useResource(
    () => platformRequest<PlatformStoreDirectory>("stores"),
    [revision]
  )
  useEffect(() => {
    const refreshIdentity = () => setRevision((value) => value + 1)
    globalThis.addEventListener(
      PLATFORM_AUTHORIZATION_DENIED_EVENT,
      refreshIdentity
    )
    return () =>
      globalThis.removeEventListener(
        PLATFORM_AUTHORIZATION_DENIED_EVENT,
        refreshIdentity
      )
  }, [])
  const [dark, setDark] = useState(() =>
    document.documentElement.classList.contains("dark")
  )
  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark)
    localStorage.setItem("pilot:fronted:admin:theme", dark ? "dark" : "light")
    syncThemeColor()
  }, [dark])
  const profile =
    !identity.error && !identity.loading ? identity.data : undefined
  const stores = useMemo(
    () =>
      !directory.error && !directory.loading
        ? directory.data?.results || []
        : [],
    [directory.data, directory.error, directory.loading]
  )
  const superAdmin =
    profile?.grants.some(
      (grant) => grant.role === "SUPER_ADMIN" && grant.scope_slug === "*"
    ) === true
  const finance =
    superAdmin ||
    profile?.grants.some((grant) => grant.role === "FINANCE") === true
  const financeScopes =
    profile?.grants
      .filter((grant) => grant.role === "FINANCE")
      .map((grant) => grant.scope_slug) ?? []
  const storeAccess =
    finance ||
    profile?.grants.some((grant) => grant.role === "SUPER_ADMIN") === true
  const orderRole = profile ? hasPlatformOrderRole(profile) : false
  const orders = profile ? hasPlatformOrderReadAccess(profile) : false
  const location = useLocation()
  const navigate = useNavigate()
  const navigation = [
    {
      path: "platform/overview",
      title: "平台总览",
      visible: true,
      keywords: ["工作台", "汇总", "俱乐部"],
    },
    {
      path: "platform/clubs",
      title: "入驻俱乐部",
      visible: storeAccess,
      keywords: ["门店", "保证金", "闭店"],
    },
    {
      path: "platform/orders",
      title: "统一订单",
      visible: orders,
      keywords: ["订单", "支付", "履约"],
    },
    {
      path: "platform/modules",
      title: "模块与购买",
      visible: superAdmin,
      keywords: ["模块", "授权", "H5"],
    },
    {
      path: "platform/compliance",
      title: "内容合规",
      visible: superAdmin,
      keywords: ["合规", "规则", "内容"],
    },
    {
      path: "platform/finance",
      title: "平台财务",
      visible: finance,
      keywords: ["提现", "退款", "资金"],
    },
    {
      path: "platform/accounts",
      title: "平台账号",
      visible: superAdmin,
      keywords: ["人员", "账号", "授权"],
    },
    {
      path: "platform/security",
      title: "账号安全",
      visible: true,
      keywords: ["验证器", "动态验证码", "安全"],
    },
  ].filter((item) => item.visible)
  const features = (paths: string[]) =>
    navigation.filter((item) => paths.includes(item.path))
  const domains = (
    [
      {
        id: "overview",
        title: "平台工作台",
        centers: [
          {
            id: "platform-overview",
            title: "数据概览",
            icon: "Odometer",
            features: features(["platform/overview"]),
          },
        ],
      },
      {
        id: "platform-stores",
        title: "俱乐部运营",
        centers: [
          {
            id: "platform-store-business",
            title: "俱乐部与订单",
            icon: "Shop",
            features: features(["platform/clubs", "platform/orders"]),
          },
          {
            id: "platform-store-product",
            title: "产品与合规",
            icon: "Goods",
            features: features(["platform/modules", "platform/compliance"]),
          },
        ],
      },
      {
        id: "finance",
        title: "平台财务",
        centers: [
          {
            id: "platform-finance",
            title: "财务处理",
            icon: "Wallet",
            features: features(["platform/finance"]),
          },
        ],
      },
      {
        id: "system",
        title: "平台设置",
        centers: [
          {
            id: "platform-system",
            title: "账号与安全",
            icon: "Setting",
            features: features(["platform/accounts", "platform/security"]),
          },
        ],
      },
    ] satisfies NavigationDomain[]
  )
    .map((domain) => ({
      ...domain,
      centers: domain.centers
        .map((center) => ({
          ...center,
          features: center.features.filter((feature) => feature.visible),
        }))
        .filter((center) => center.features.length),
    }))
    .filter((domain) => domain.centers.length)
  const activeDomain = domains.find((domain) =>
    domain.centers.some((center) =>
      center.features.some(
        (feature) => `/${feature.path}` === location.pathname
      )
    )
  )
  const currentFeature = activeDomain?.centers
    .flatMap((center) => center.features)
    .find((feature) => `/${feature.path}` === location.pathname)
  const [sidebarLocked, setSidebarLocked] = useState(() => {
    try {
      return (
        localStorage.getItem("pilot:fronted:platform:sidebar:locked") === "true"
      )
    } catch {
      return false
    }
  })
  const [sidebarExpanded, setSidebarExpanded] = useState(() => {
    if (sidebarLocked) return true
    try {
      return (
        sessionStorage.getItem("pilot:fronted:platform:sidebar:expanded") ===
        "true"
      )
    } catch {
      return false
    }
  })
  const changeSidebarExpanded = (expanded: boolean) => {
    setSidebarExpanded(expanded)
    try {
      sessionStorage.setItem(
        "pilot:fronted:platform:sidebar:expanded",
        String(expanded)
      )
    } catch {}
  }
  const toggleSidebarLock = () => {
    const locked = !sidebarLocked
    setSidebarLocked(locked)
    try {
      if (locked)
        localStorage.setItem("pilot:fronted:platform:sidebar:locked", "true")
      else localStorage.removeItem("pilot:fronted:platform:sidebar:locked")
    } catch {}
    if (locked) changeSidebarExpanded(true)
  }
  useLayoutEffect(() => {
    window.scrollTo({ top: 0, left: 0, behavior: "instant" })
  }, [location.pathname])
  function logout() {
    clearPlatformSession()
    window.location.hash = "/login"
    window.location.reload()
  }
  const forbidden = (
    <section className="saas-section">
      <h1 className="text-xl font-semibold">暂无访问权限</h1>
      <p className="saas-note">
        当前平台身份未获得此工作区授权，请联系平台超级管理员。
      </p>
    </section>
  )
  return (
    <div
      className={`admin-application platform-shell ${sidebarExpanded ? "platform-shell-expanded" : "platform-shell-collapsed"}`}
    >
      <AdminSidebar
        className="platform-sidebar"
        workspace="platform"
        domains={domains}
        activeDomainId={activeDomain?.id}
        currentPath={location.pathname}
        brandName="电竞管理系统"
        platformAdmin
        canDispatch={false}
        onQuickDispatch={() => {}}
        expanded={sidebarExpanded}
        onExpandedChange={changeSidebarExpanded}
        locked={sidebarLocked}
        onToggleLock={toggleSidebarLock}
      />
      <div className="platform-workspace">
        <header className="admin-topbar platform-topbar">
          <div className="platform-breadcrumb" aria-label="当前位置">
            <span>平台运营中心</span>
            {activeDomain && (
              <>
                <ChevronRight aria-hidden="true" />
                <span>{activeDomain.title}</span>
              </>
            )}
            <ChevronRight aria-hidden="true" />
            <strong>{currentFeature?.title || "平台管理"}</strong>
          </div>
          <div className="flex items-center gap-2">
            <Button
              variant="ghost"
              size="icon"
              className="account-login-theme-toggle"
              aria-label={dark ? "切换为浅色模式" : "切换为深色模式"}
              onClick={() => setDark((value) => !value)}
            >
              {dark ? <Sun className="size-4" /> : <Moon className="size-4" />}
            </Button>
            <Button
              variant="ghost"
              disabled={identity.loading || directory.loading}
              onClick={() => setRevision((value) => value + 1)}
            >
              <RefreshCw
                className={
                  identity.loading || directory.loading
                    ? "size-4 animate-spin"
                    : "size-4"
                }
              />
              刷新
            </Button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  variant="ghost"
                  className="platform-account-trigger"
                  aria-label="打开平台账号菜单"
                >
                  <span className="platform-account-avatar">
                    {(profile?.nickname || profile?.username || "管").slice(
                      0,
                      1
                    )}
                  </span>
                  <span className="platform-account-name">
                    {profile?.nickname || profile?.username || "平台管理"}
                  </span>
                  <ChevronDown className="size-3.5 shrink-0" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="w-64">
                <DropdownMenuLabel className="leading-5">
                  <span className="block text-sm font-medium text-foreground">
                    {profile?.nickname || profile?.username || "平台管理"}
                  </span>
                  <span className="mt-1 block truncate">
                    {profile?.username || "当前平台账号"}
                  </span>
                  <span className="mt-1 block truncate">
                    {superAdmin
                      ? "平台超级管理员"
                      : finance
                        ? "平台财务"
                        : "平台人员"}
                  </span>
                </DropdownMenuLabel>
                <DropdownMenuSeparator />
                <DropdownMenuLabel className="flex items-start gap-2 leading-5 whitespace-normal">
                  <CircleHelp className="mt-1 size-4 shrink-0" />
                  独立平台授权；业务数据仍归属各俱乐部。
                </DropdownMenuLabel>
                <DropdownMenuSeparator />
                <DropdownMenuItem
                  onSelect={() => navigate("/platform/security")}
                >
                  <ShieldCheck className="size-4" />
                  账号安全
                </DropdownMenuItem>
                <DropdownMenuItem variant="destructive" onSelect={logout}>
                  <LogOut className="size-4" />
                  退出登录
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </header>
        <main
          id="main-content"
          tabIndex={-1}
          className="admin-content platform-content"
        >
          <Feedback
            message={identity.error?.message || directory.error?.message}
            retry={() => setRevision((value) => value + 1)}
          />
          {identity.loading ? (
            <p role="status" className="p-6 text-sm text-muted-foreground">
              正在核验平台身份与授权…
            </p>
          ) : (
            profile && (
              <Routes>
                <Route
                  path="/platform/overview"
                  element={
                    <PlatformOverview
                      superAdmin={superAdmin}
                      stores={stores}
                      revision={revision}
                      storesLoading={directory.loading}
                      storesKnown={
                        !!directory.data &&
                        !directory.loading &&
                        !directory.error
                      }
                      storesError={directory.error?.message}
                      storesRetry={directory.reload}
                    />
                  }
                />
                <Route
                  path="/platform/clubs"
                  element={
                    storeAccess ? (
                      <div className="space-y-6">
                        <PageHeader
                          title="入驻俱乐部"
                          description="按平台授权维护门店资料，或核对各店保证金合同、线下收退和闭店公示。"
                        />
                        {profile.capabilities?.includes(
                          "STORE_MANAGEMENT_V1"
                        ) ? (
                          superAdmin ? (
                            <PlatformStoreManagement
                              revision={revision}
                              profile={profile}
                              canSetup={profile.capabilities.includes(
                                "PLATFORM_SETUP_V1"
                              )}
                              canEditClocks={profile.capabilities.includes(
                                "PLATFORM_CLOCKS_V1"
                              )}
                              canEditDeposit={profile.capabilities.includes(
                                "PLATFORM_DEPOSIT_V1"
                              )}
                              canEditWithdraw={profile.capabilities.includes(
                                "PLATFORM_WITHDRAW_V1"
                              )}
                              onChanged={() =>
                                setRevision((value) => value + 1)
                              }
                            />
                          ) : directory.loading && !directory.data ? (
                            <p
                              role="status"
                              className="text-sm text-muted-foreground"
                            >
                              正在读取授权门店…
                            </p>
                          ) : (
                            <PlatformGuaranteeClosureDirectory
                              key={revision}
                              stores={stores}
                              profile={profile}
                              revision={revision}
                            />
                          )
                        ) : (
                          <p className="saas-note">
                            俱乐部入驻管理暂未开放，请联系平台。
                          </p>
                        )}
                      </div>
                    ) : (
                      forbidden
                    )
                  }
                />
                <Route
                  path="/platform/orders"
                  element={
                    orderRole ? (
                      <PlatformOrders
                        profile={profile}
                        stores={stores}
                        storesLoading={directory.loading}
                        storesError={directory.error?.message}
                        storesRetry={directory.reload}
                      />
                    ) : (
                      forbidden
                    )
                  }
                />
                <Route
                  path="/platform/modules"
                  element={
                    superAdmin ? (
                      <PlatformModulesPage profile={profile} stores={stores} />
                    ) : (
                      forbidden
                    )
                  }
                />
                <Route
                  path="/platform/compliance"
                  element={
                    superAdmin ? (
                      <div className="space-y-6">
                        <PageHeader
                          title="内容合规"
                          description="维护平台合规规则版本，按门店核对内容校验留痕；门店正文不进入平台回执。"
                        />
                        <PlatformCompliance stores={stores} />
                      </div>
                    ) : (
                      forbidden
                    )
                  }
                />
                <Route
                  path="/platform/finance"
                  element={
                    finance ? (
                      <div className="space-y-6">
                        <PageHeader
                          title="平台财务"
                          description="按授权俱乐部核对退款资金缺口与提现申请，分别追踪到账凭证和处理结果。"
                        />
                        <PlatformPassRefundShortfalls revision={revision} />
                        <PlatformWithdrawals
                          revision={revision}
                          financeScopes={financeScopes}
                        />
                        <PlatformWeChatRechargeRefunds revision={revision} stores={stores.filter(
                          store => financeScopes.includes("*") || financeScopes.includes(store.slug)
                        )} />
                        {!!financeScopes.length && (
                          <PlatformAftersaleAdjustments
                            revision={revision}
                            stores={stores.filter(
                              (store) =>
                                financeScopes.includes("*") ||
                                financeScopes.includes(store.slug)
                            )}
                          />
                        )}
                      </div>
                    ) : (
                      forbidden
                    )
                  }
                />
                <Route
                  path="/platform/accounts"
                  element={
                    superAdmin ? (
                      <div className="space-y-6">
                        <PageHeader
                          title="平台账号与授权"
                          description="维护平台人员账号与俱乐部授权范围，平台权限独立于店内后台角色。"
                        />
                        <PlatformAccounts stores={stores} />
                      </div>
                    ) : (
                      forbidden
                    )
                  }
                />
                <Route
                  path="/platform/security"
                  element={
                    <div className="space-y-6">
                      <PageHeader
                        title="账号安全"
                        description="绑定和维护当前平台账号的动态验证码，保护跨俱乐部管理操作。"
                      />
                      <PlatformOtpSetup />
                    </div>
                  }
                />
                <Route
                  path="*"
                  element={<Navigate to="/platform/overview" replace />}
                />
              </Routes>
            )
          )}
        </main>
      </div>
    </div>
  )
}
function PlatformOverview({
  superAdmin,
  stores,
  revision,
  storesLoading,
  storesKnown,
  storesError,
  storesRetry,
}: {
  superAdmin: boolean
  stores: PlatformStore[]
  revision: number
  storesLoading: boolean
  storesKnown: boolean
  storesError?: string
  storesRetry: () => void
}) {
  const summary = useResource(
    () =>
      superAdmin
        ? platformRequest<Aggregate>("dashboard")
        : Promise.resolve(null),
    [superAdmin, revision]
  )
  const aggregate = summary.data
  const totals = aggregate?.partial_totals
  const hasReadStores = !!aggregate?.stores.some(
    (row) => row.status === "OK" && !!row.counts
  )
  return (
    <div className="space-y-6">
      <PageHeader
        title="平台总览"
        description="查看授权俱乐部的业务规模和读取状态；部分来源不可用时，仅汇总已读取的数据。"
      />
      <div className="pilot-role-scope">
        <strong>平台人员</strong>
        <span>独立平台授权 · 俱乐部内管理员身份不授予跨店权限</span>
      </div>
      <Feedback message={summary.error?.message} retry={summary.reload} />
      {summary.loading && (
        <p role="status" className="text-sm text-muted-foreground">
          正在读取俱乐部汇总…
        </p>
      )}
      {superAdmin && (
        <section className="saas-section">
          <h2>俱乐部业务汇总</h2>
          {summary.error && aggregate && (
            <p role="alert" className="saas-note">
              以下为上次读取结果，当前数据可能已变化。
            </p>
          )}
          {aggregate && !aggregate.complete && (
            <p role="alert" className="saas-note">
              {hasReadStores
                ? "部分俱乐部未取得数据，以下仅为已读取俱乐部的合计。"
                : "尚未读取到俱乐部数据，暂时无法汇总。"}
            </p>
          )}
          <dl className="saas-definition platform-metrics">
            {(
              [
                [
                  "订单",
                  "已读取俱乐部的订单数量",
                  totals?.orders,
                  ClipboardList,
                ],
                ["老板", "已读取俱乐部的老板账号", totals?.bosses, Users],
                [
                  "陪玩",
                  "已读取俱乐部的陪玩账号",
                  totals?.providers,
                  Headphones,
                ],
              ] as const
            ).map(([name, note, value, Icon]) => (
              <div key={name} className="platform-metric">
                <dt>
                  <span className="platform-metric-icon">
                    <Icon size={18} strokeWidth={1.75} aria-hidden="true" />
                  </span>
                  <span>
                    {name}
                    <span className="platform-metric-note">{note}</span>
                  </span>
                </dt>
                <dd>
                  <DataValue
                    known={
                      !!aggregate &&
                      (aggregate.complete || hasReadStores) &&
                      value != null
                    }
                    loading={summary.loading}
                  >
                    {value}
                  </DataValue>
                </dd>
              </div>
            ))}
          </dl>
          <div
            className="platform-table-scroll"
            tabIndex={0}
            role="region"
            aria-label="俱乐部业务汇总表，可横向滚动"
          >
            <table className="saas-table">
              <caption className="sr-only">
                各俱乐部订单、老板和陪玩数量及读取状态
              </caption>
              <thead>
                <tr>
                  {[
                    "俱乐部",
                    "读取状态",
                    "订单",
                    "老板",
                    "陪玩",
                    "读取时间",
                  ].map((title) => (
                    <th key={title} scope="col">
                      {title}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {(aggregate?.stores || []).map((row) => (
                  <tr key={row.slug}>
                    <td>{row.name}</td>
                    <td>
                      <PlatformReadStatus value={row.status} />
                    </td>
                    <td>
                      {row.status === "OK" ? (row.counts?.orders ?? "—") : "—"}
                    </td>
                    <td>
                      {row.status === "OK" ? (row.counts?.bosses ?? "—") : "—"}
                    </td>
                    <td>
                      {row.status === "OK"
                        ? (row.counts?.providers ?? "—")
                        : "—"}
                    </td>
                    <td>{formatDateTime(row.read_at)}</td>
                  </tr>
                ))}
                {!aggregate?.stores.length && (
                  <tr>
                    <td colSpan={6}>
                      <DataRegion
                        label="俱乐部业务汇总"
                        loading={summary.loading}
                        hasSnapshot={!!aggregate}
                        error={summary.error?.message}
                        retry={summary.reload}
                      >
                        <span>暂无俱乐部数据</span>
                      </DataRegion>
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
          <p className="saas-note">
            统计时间：{formatDateTime(aggregate?.generated_at)}
            。数量按俱乐部分列，浪花和星辉不作为同一种余额合并。
          </p>
        </section>
      )}
      {!superAdmin && (
        <section className="saas-section">
          <h2>授权俱乐部</h2>
          <ul className="mt-4 divide-y">
            {stores.map((store) => (
              <li className="py-3 text-sm" key={store.slug}>
                {store.name} · {store.currency_name} ·{" "}
                <PlatformStoreStatus value={store.status} />
              </li>
            ))}
          </ul>
          {!stores.length && (
            <DataRegion
              label="授权俱乐部"
              loading={storesLoading}
              hasSnapshot={storesKnown}
              error={storesError}
              retry={storesRetry}
            >
              <p className="saas-note">暂无可读取的俱乐部，请核对账号授权。</p>
            </DataRegion>
          )}
        </section>
      )}
    </div>
  )
}
