import {
  PlatformReadStatus,
  PlatformStoreStatus,
} from "@/components/PlatformStoreStatus"
import { DataValue, DataRegion } from "@/components/page-data-state"
import { useEffect, useLayoutEffect, useMemo, useState } from "react"
import { Navigate, Route, Routes, useLocation, useNavigate } from "react-router"
import {
  Bell,
  ChevronDown,
  ChevronRight,
  CircleHelp,
  KeyRound,
  LogOut,
  Moon,
  RefreshCw,
  ShieldCheck,
  Sun,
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
  platformSession,
  type PlatformProfile,
  type PlatformStore,
  type PlatformStoreDirectory,
} from "@/lib/platform-session"
import {
  hasPlatformOrderReadAccess,
  hasPlatformOrderRole,
} from "@/lib/platform-orders"
import { canReadPlatformOrderExportAudit } from "@/lib/order-export-audit"
import {
  platformOverviewNotice,
  type PlatformOverviewAggregate,
} from "@/lib/platform-overview"
import { PlatformOtpSetup } from "@/components/PlatformOtpSetup"
import { PlatformAccounts } from "@/components/PlatformAccounts"
import { PlatformPassRefundShortfalls } from "@/components/PlatformPassRefundShortfalls"
import { PlatformWithdrawals } from "@/components/PlatformWithdrawals"
import { PlatformWeChatRechargeRefunds } from "@/components/PlatformWeChatRechargeRefunds"
import { PlatformAftersaleAdjustments } from "@/components/PlatformAftersaleAdjustments"
import { PlatformStoreManagement } from "@/components/PlatformStoreManagement"
import { PlatformStorePayroll } from "@/components/PlatformStorePayroll"
import { PlatformSalaryPeriod } from "@/components/PlatformSalaryPeriod"
import { PlatformSalaryPayments } from "@/components/PlatformSalaryPayments"
import { PlatformLedger } from "@/components/PlatformLedger"
import { PlatformLicenseCodes } from "@/components/PlatformLicenseCodes"
import { PlatformLicenseBilling } from "@/components/PlatformLicenseBilling"
import { PlatformLicenseRules } from "@/components/PlatformLicenseRules"
import { PlatformGuaranteeClosureDirectory } from "@/components/PlatformGuaranteeClosure"
import { PlatformCompliance } from "@/components/PlatformCompliance"
import { platformStorePayrollScopes } from "@/lib/platform-store-payroll"
import { platformLedgerAccess } from "@/lib/platform-ledger"
import { platformSalaryPaymentsAccess } from "@/lib/platform-salary-payments"
import { salaryPeriodAccess } from "@/lib/platform-salary-period"
import { Feedback, PageHeader } from "@/components/business"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import PlatformOrders from "./PlatformOrders"
import { PlatformModulesPage } from "./ModuleCenter"
import "./saas.css"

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
  const exportAudit = profile
    ? canReadPlatformOrderExportAudit(profile)
    : false
  const payroll = profile
    ? platformStorePayrollScopes(profile) !== null
    : false
  const salaryAccess = profile
    ? salaryPeriodAccess(profile).view && platformSalaryPaymentsAccess(profile)
    : false
  const ledgerAccess = profile ? platformLedgerAccess(profile) : "none"
  const ledgerTitle =
    ledgerAccess === "service-fees" ? "服务费核对" : "平台总账"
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
      visible: orders || exportAudit,
      keywords: ["订单", "支付", "履约", "导出审计", "导出记录"],
    },
    {
      path: "platform/modules",
      title: "模块与购买",
      visible: superAdmin,
      keywords: ["模块", "授权", "H5"],
    },
    {
      path: "platform/licenses",
      title: "门店授权",
      visible: superAdmin,
      keywords: ["授权", "授权记录", "授权码", "合同", "收款", "套餐", "通知", "宽限期"],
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
      path: "platform/payroll",
      title: "门店薪资",
      visible: payroll,
      keywords: ["薪资", "工资", "夜班", "成本", "人员安排"],
    },
    {
      path: "platform/salary",
      title: "平台薪资",
      visible: salaryAccess,
      keywords: ["平台员工薪资", "公共工资", "月度核算", "发放", "补发", "离职结清"],
    },
    {
      path: "platform/ledger",
      title: ledgerTitle,
      visible: ledgerAccess !== "none",
      keywords:
        ledgerAccess === "service-fees"
          ? ["服务费", "1%服务费", "门店服务费"]
          : ["平台总账", "总账", "公共工资", "服务费", "经营"],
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
            features: features([
              "platform/modules",
              "platform/licenses",
              "platform/compliance",
            ]),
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
            features: features([
              "platform/finance",
              "platform/payroll",
              "platform/salary",
              "platform/ledger",
            ]),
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
      const stored = sessionStorage.getItem(
        "pilot:fronted:platform:sidebar:expanded"
      )
      return stored === null || stored === "true"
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
        brandName="领航 · 平台管理"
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
                    orderRole || exportAudit ? (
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
                  path="/platform/licenses"
                  element={
                    superAdmin ? (
                      <PlatformLicensesPage
                        profile={profile}
                        stores={stores}
                        storesLoading={directory.loading}
                        storesError={directory.error?.message}
                        storesRetry={directory.reload}
                        revision={revision}
                      />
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
                  path="/platform/payroll"
                  element={
                    payroll ? (
                      <div className="space-y-6">
                        <PageHeader
                          title="门店薪资"
                          description="按授权门店核对薪资方案、人员安排与月度成本快照；确认不执行转账。"
                        />
                        <PlatformStorePayroll
                          profile={profile}
                          stores={stores}
                          revision={revision}
                        />
                      </div>
                    ) : (
                      forbidden
                    )
                  }
                />
                <Route
                  path="/platform/salary"
                  element={
                    salaryAccess ? (
                      <PlatformSalaryWorkspace profile={profile} />
                    ) : (
                      forbidden
                    )
                  }
                />
                <Route
                  path="/platform/ledger"
                  element={
                    ledgerAccess !== "none" ? (
                      <div className="space-y-6">
                        <PageHeader
                          title={ledgerTitle}
                          description={
                            ledgerAccess === "service-fees"
                              ? "按月核对平台授权门店的 1% 服务费。"
                              : "按月核对平台总账、公共工资与 1% 服务费。"
                          }
                        />
                        <PlatformLedger profile={profile} />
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

function PlatformSalaryWorkspace({ profile }: { profile: PlatformProfile }) {
  const session = platformSession()
  if (!session || session.profile.id !== profile.id) {
    return (
      <section className="saas-section">
        <p role="alert" className="text-sm text-destructive">
          平台登录已失效，请重新登录后核对。
        </p>
      </section>
    )
  }
  const grantsKey = profile.grants
    .map((grant) => `${grant.role}:${grant.scope_slug}`)
    .sort()
    .join("|")
  return (
    <PlatformSalaryTabs
      key={`${profile.id}:${session.sessionId}:${grantsKey}`}
      profile={profile}
    />
  )
}

function PlatformSalaryTabs({ profile }: { profile: PlatformProfile }) {
  const [tab, setTab] = useState<"period" | "payments">("period")
  function changeTab(value: string) {
    if (value === "period" || value === "payments") setTab(value)
  }
  return (
    <div className="space-y-6">
      <PageHeader
        title="平台薪资"
        description="核对平台员工月度核算与发放补发，只登记凭据，不发起转账。"
      />
      <Tabs value={tab} onValueChange={changeTab}>
        <TabsList aria-label="平台薪资页签">
          <TabsTrigger value="period">月度核算</TabsTrigger>
          <TabsTrigger value="payments">发放与补发</TabsTrigger>
        </TabsList>
        <TabsContent value="period">
          {tab === "period" && <PlatformSalaryPeriod profile={profile} />}
        </TabsContent>
        <TabsContent value="payments">
          {tab === "payments" && <PlatformSalaryPayments profile={profile} />}
        </TabsContent>
      </Tabs>
    </div>
  )
}

type PlatformLicenseTab = "records" | "rules"

function hasGlobalPlatformLicenseAccess(profile: PlatformProfile): boolean {
  return profile.grants.some(
    (grant) => grant.role === "SUPER_ADMIN" && grant.scope_slug === "*"
  )
}

function PlatformLicensesPage({
  profile,
  stores,
  storesLoading,
  storesError,
  storesRetry,
  revision,
}: {
  profile: PlatformProfile
  stores: PlatformStore[]
  storesLoading: boolean
  storesError?: string
  storesRetry: () => void
  revision: number
}) {
  const [authorizationVersion, setAuthorizationVersion] = useState(0)
  useEffect(() => {
    const refresh = () => setAuthorizationVersion((value) => value + 1)
    const onStorage = (event: StorageEvent) => {
      if (!event.key || event.key.includes("platform:session")) refresh()
    }
    globalThis.addEventListener(PLATFORM_AUTHORIZATION_DENIED_EVENT, refresh)
    globalThis.addEventListener("storage", onStorage)
    return () => {
      globalThis.removeEventListener(
        PLATFORM_AUTHORIZATION_DENIED_EVENT,
        refresh
      )
      globalThis.removeEventListener("storage", onStorage)
    }
  }, [])
  const session = platformSession()
  if (
    !session ||
    session.profile.id !== profile.id ||
    !hasGlobalPlatformLicenseAccess(profile) ||
    !hasGlobalPlatformLicenseAccess(session.profile)
  ) {
    return (
      <section className="saas-section">
        <p role="alert" className="text-sm text-destructive">
          当前平台身份没有全局平台超级管理员授权，未读取门店授权信息。
        </p>
      </section>
    )
  }
  const grantsKey = profile.grants
    .map((grant) => `${grant.role}:${grant.scope_slug}`)
    .sort()
    .join("|")
  return (
    <PlatformLicensesWorkspace
      key={`${profile.id}:${session.sessionId}:${grantsKey}:${revision}:${authorizationVersion}`}
      profile={profile}
      stores={stores}
      storesLoading={storesLoading}
      storesError={storesError}
      storesRetry={storesRetry}
      sessionId={session.sessionId}
    />
  )
}

function PlatformLicensesWorkspace({
  profile,
  stores,
  storesLoading,
  storesError,
  storesRetry,
  sessionId,
}: {
  profile: PlatformProfile
  stores: PlatformStore[]
  storesLoading: boolean
  storesError?: string
  storesRetry: () => void
  sessionId: string
}) {
  const [tab, setTab] = useState<PlatformLicenseTab>("records")
  const [storeSlug, setStoreSlug] = useState("")
  const [contractId, setContractId] = useState<string | null>(null)
  const [viewRevision, setViewRevision] = useState(0)
  const activeStore = stores.find((store) => store.slug === storeSlug)
  const grantsKey = profile.grants
    .map((grant) => `${grant.role}:${grant.scope_slug}`)
    .sort()
    .join("|")
  useEffect(() => {
    if (storesLoading || storesError) return
    if (storeSlug && !stores.some((store) => store.slug === storeSlug)) {
      setStoreSlug("")
      setContractId(null)
      setViewRevision((value) => value + 1)
    }
  }, [storeSlug, stores, storesLoading, storesError])
  function changeTab(value: string) {
    const next: PlatformLicenseTab = value === "rules" ? "rules" : "records"
    if (next === tab) return
    setTab(next)
    setContractId(null)
    setViewRevision((value) => value + 1)
  }
  function changeStore(value: string) {
    if (value === storeSlug) return
    setStoreSlug(value)
    setContractId(null)
    setViewRevision((value) => value + 1)
  }
  const accessKey = `${profile.id}:${sessionId}:${grantsKey}:${viewRevision}`
  return (
    <div className="space-y-4">
      <PageHeader
        title="门店授权"
        description="按门店签发与管理授权码、合同收款，并维护套餐默认功能与到期通知。"
      />
      <Tabs value={tab} onValueChange={changeTab}>
        <TabsList aria-label="门店授权页签">
          <TabsTrigger value="records">
            <KeyRound size={16} aria-hidden="true" />
            授权记录
          </TabsTrigger>
          <TabsTrigger value="rules">
            <Bell size={16} aria-hidden="true" />
            套餐与通知
          </TabsTrigger>
        </TabsList>
        <TabsContent value="records" className="space-y-4">
          {tab === "records" && (
            <>
              <div className="flex flex-wrap items-end gap-3">
                <label className="flex items-center gap-2 text-sm">
                  <span>目标门店</span>
                  <select
                    className="saas-select w-72"
                    value={activeStore?.slug ?? ""}
                    disabled={storesLoading && !stores.length}
                    onChange={(event) => changeStore(event.target.value)}
                  >
                    <option value="">请选择门店</option>
                    {stores.map((store) => (
                      <option key={store.id} value={store.slug}>
                        {store.name}（{store.slug}）
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              {storesLoading && !stores.length && (
                <p role="status" className="text-sm text-muted-foreground">
                  正在读取门店选项…
                </p>
              )}
              {storesError && !stores.length && (
                <div
                  role="alert"
                  className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm"
                >
                  <span>{storesError}</span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => storesRetry()}
                  >
                    重试读取门店
                  </Button>
                </div>
              )}
              {!storesLoading && !storesError && !stores.length && (
                <p
                  role="status"
                  className="rounded-md border bg-muted/20 px-3 py-4 text-center text-sm text-muted-foreground"
                >
                  暂无可选门店。
                </p>
              )}
              {activeStore && contractId ? (
                <PlatformLicenseBilling
                  key={`billing:${accessKey}:${activeStore.id}:${activeStore.slug}:${contractId}`}
                  profile={profile}
                  store={activeStore}
                  contractId={contractId}
                  onBack={() => setContractId(null)}
                />
              ) : activeStore ? (
                <PlatformLicenseCodes
                  key={`codes:${accessKey}:${activeStore.id}:${activeStore.slug}`}
                  profile={profile}
                  store={activeStore}
                  onContract={(nextContractId) =>
                    setContractId(nextContractId)
                  }
                />
              ) : (
                stores.length > 0 &&
                !storesLoading &&
                !storesError && (
                  <p
                    role="status"
                    className="rounded-md border bg-muted/20 px-3 py-4 text-center text-sm text-muted-foreground"
                  >
                    请选择目标门店后查看授权记录。
                  </p>
                )
              )}
            </>
          )}
        </TabsContent>
        <TabsContent value="rules" className="space-y-4">
          {tab === "rules" && (
            <PlatformLicenseRules
              key={`rules:${accessKey}`}
              profile={profile}
            />
          )}
        </TabsContent>
      </Tabs>
    </div>
  )
}

function PlatformOverview({
  superAdmin,
  stores,
  revision,
  storesLoading,
  storesKnown,
}: {
  superAdmin: boolean
  stores: PlatformStore[]
  revision: number
  storesLoading: boolean
  storesKnown: boolean
}) {
  const summary = useResource(
    () =>
      superAdmin
        ? platformRequest<PlatformOverviewAggregate>("dashboard")
        : Promise.resolve(null),
    [superAdmin, revision]
  )
  const aggregate = summary.data
  const totals = aggregate?.partial_totals
  const hasReadStores = !!aggregate?.stores.some(
    (row) => row.status === "OK" && !!row.counts
  )
  const showMetrics = hasReadStores && totals != null
  const overviewNotice = aggregate && !summary.error
    ? platformOverviewNotice(aggregate.stores, aggregate.complete)
    : null
  return (
    <div className="space-y-4">
      <PageHeader
        title="平台总览"
        description={
          superAdmin
            ? "查看授权俱乐部的业务汇总与读取状态。"
            : "仅查看平台授权的俱乐部，店内管理员身份不授予跨店权限。"
        }
      />
      <Feedback message={summary.error?.message} retry={summary.reload} />
      {summary.loading && (
        <p role="status" className="text-sm text-muted-foreground">
          正在读取俱乐部汇总…
        </p>
      )}
      {superAdmin && (
        <section className="saas-section">
          <div className="flex items-center justify-between gap-4">
            <h2>俱乐部业务汇总</h2>
            {aggregate && (
              <p className="whitespace-nowrap text-[13px] leading-5 tabular-nums text-muted-foreground">
                统计时间：{formatDateTime(aggregate.generated_at)}
              </p>
            )}
          </div>
          <p className="saas-note">
            仅汇总已读取的门店，订单不含模拟直付，各店余额分别核对。
          </p>
          {summary.error && aggregate && (
            <p className="saas-note">
              以下为上次读取结果，当前数据可能已变化。
            </p>
          )}
          {overviewNotice && (
            <div
              role={overviewNotice.tone === "info" ? "status" : "alert"}
              className={
                "mt-3 flex flex-wrap items-center justify-between gap-3 rounded-md border px-3 py-2 " +
                (overviewNotice.tone === "danger"
                  ? "border-destructive/30 bg-destructive/5"
                  : overviewNotice.tone === "warning"
                    ? "border-warning/40 bg-warning/5"
                    : "border-border bg-muted/20")
              }
            >
              <div className="min-w-0 flex-1">
                <p className="text-sm leading-5">{overviewNotice.message}</p>
                {overviewNotice.detail && (
                  <p className="mt-0.5 text-xs leading-5 text-muted-foreground">
                    {overviewNotice.detail}
                  </p>
                )}
              </div>
              {overviewNotice.retry && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={summary.loading}
                  onClick={summary.reload}
                >
                  重试
                </Button>
              )}
            </div>
          )}
          {showMetrics && totals && (
            <dl className="platform-metrics" aria-label="已读取俱乐部合计">
              {(
                [
                  ["订单数", totals.orders],
                  ["老板账号", totals.bosses],
                  ["陪玩账号", totals.providers],
                ] as const
              ).map(([label, value]) => (
                <div key={label} className="platform-metric">
                  <dt>{label}</dt>
                  <dd>
                    <DataValue known={value != null}>{value}</DataValue>
                  </dd>
                </div>
              ))}
            </dl>
          )}
          <div
            className="platform-table-scroll mt-3"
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
                  <th scope="col" className="w-[30%]">
                    俱乐部
                  </th>
                  <th scope="col" className="w-[18%]">
                    读取状态
                  </th>
                  <th scope="col" className="w-[10%] text-right">
                    订单
                  </th>
                  <th scope="col" className="w-[10%] text-right">
                    老板
                  </th>
                  <th scope="col" className="w-[10%] text-right">
                    陪玩
                  </th>
                  <th scope="col" className="w-[22%] whitespace-nowrap">
                    读取时间
                  </th>
                </tr>
              </thead>
              <tbody>
                {(aggregate?.stores || []).map((row) => {
                  const readable = row.status === "OK" && !!row.counts
                  const countCell = (
                    field: "orders" | "bosses" | "providers"
                  ) => (
                    <td className="text-right whitespace-nowrap tabular-nums">
                      <DataValue
                        known={readable && row.counts?.[field] != null}
                      >
                        {row.counts?.[field] ?? "—"}
                      </DataValue>
                    </td>
                  )
                  return (
                    <tr key={row.slug}>
                      <td
                        className="min-w-[180px] max-w-[340px] whitespace-normal break-words font-medium"
                        title={row.name}
                      >
                        {row.name}
                      </td>
                      <td className="whitespace-nowrap">
                        <PlatformReadStatus value={row.status} />
                      </td>
                      {countCell("orders")}
                      {countCell("bosses")}
                      {countCell("providers")}
                      <td className="whitespace-nowrap tabular-nums text-muted-foreground">
                        {formatDateTime(row.read_at)}
                      </td>
                    </tr>
                  )
                })}
                {!aggregate && (
                  <tr>
                    <td colSpan={6}>
                      <DataRegion
                        label="俱乐部业务汇总"
                        loading={summary.loading}
                        hasSnapshot={false}
                      >
                        <span>暂无俱乐部数据</span>
                      </DataRegion>
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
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
            >
              <p className="saas-note">暂无可读取的俱乐部，请核对账号授权。</p>
            </DataRegion>
          )}
        </section>
      )}
    </div>
  )
}
