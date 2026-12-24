import { useCallback, useMemo } from "react"
import { useNavigate, useSearchParams } from "react-router"
import { getStoreSlug } from "@pilot/shared"
import { PageHeader } from "@/components/business"
import OrderExportAuditPanel from "@/components/OrderExportAuditPanel"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { useAdminAuth } from "@/lib/auth"
import {
  buildStoreOrderExportAuditSearch,
  canReadStoreOrderExportAudit,
  loadStoreOrderExportAudit,
  parseStoreOrderExportAuditSearch,
  storeOrderExportAuditScope,
  type OrderExportAuditFilters,
  type OrderExportAuditQuery,
} from "@/lib/order-export-audit"
import "./saas.css"

const EMPTY_QUERY: OrderExportAuditQuery = {
  export_id: "",
  store_slug: "",
  page: 1,
}

export default function OrderExportAuditPage() {
  const auth = useAdminAuth()
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const searchKey = params.toString()
  const parsed = useMemo(() => {
    try {
      return { value: parseStoreOrderExportAuditSearch(searchKey), error: "" }
    } catch (cause) {
      return {
        value: null,
        error:
          cause instanceof Error
            ? cause.message
            : "筛选参数无效，请清除后重试。",
      }
    }
  }, [searchKey])
  const query = parsed.value ?? EMPTY_QUERY
  const loadPage = useCallback(
    (
      filters: OrderExportAuditFilters,
      page: number,
      pageSize: number,
    ) => loadStoreOrderExportAudit(filters, page, pageSize),
    [],
  )
  const changeQuery = useCallback(
    (next: OrderExportAuditQuery) => {
      setParams(buildStoreOrderExportAuditSearch(next))
    },
    [setParams],
  )
  const scopeKey = storeOrderExportAuditScope(
    auth.user,
    auth.sessionId,
    auth.revision,
    getStoreSlug(),
  )

  if (!canReadStoreOrderExportAudit(auth.user)) {
    return (
      <div className="fin-page space-y-4">
        <PageHeader
          title="订单导出审计"
          description="核对本店订单导出凭证、操作人与服务器脱敏筛选摘要。"
        />
        <section className="saas-section">
          <h2>暂无访问权限</h2>
          <p className="saas-note">
            仅门店超级管理员或已启用的订单导出审计专用财务角色可查看本店导出审计记录。
          </p>
        </section>
      </div>
    )
  }

  return (
    <div className="fin-page space-y-4">
      <PageHeader
        title="订单导出审计"
        description="核对本店订单导出凭证、操作人与服务器脱敏筛选摘要。"
      />
      {auth.hasPerm("audit:view") && (
        <Tabs
          value="export"
          onValueChange={(value) => {
            if (value === "logs") void navigate("/audit-logs")
          }}
        >
          <TabsList aria-label="审计日志视图">
            <TabsTrigger value="logs">操作审计日志</TabsTrigger>
            <TabsTrigger value="export">订单导出审计</TabsTrigger>
          </TabsList>
        </Tabs>
      )}
      <OrderExportAuditPanel
        source="store"
        query={query}
        queryError={parsed.error}
        scopeKey={scopeKey}
        onQueryChange={changeQuery}
        loadPage={loadPage}
      />
    </div>
  )
}
