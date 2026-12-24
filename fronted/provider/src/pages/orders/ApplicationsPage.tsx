import { loadProviderApplications } from "@pilot/shared"
import { ChevronRight } from "lucide-react"
import { useState } from "react"
import { Link } from "react-router"
import { Button } from "@pilot/shared/ui/button"
import {
  DetailGrid,
  LoadState,
  PageHeader,
  Pager,
  Panel,
  Status,
} from "@/components/provider-ui"
import { date, useLoad, useRefresh } from "@/lib/provider"
import {
  formatApplicationMembers,
  getApplicationStatusLabel,
} from "./order-helpers"
import type { Application } from "./order-types"

export function ApplicationsPage() {
  const [page, setPage] = useState(1)
  const data = useLoad(
    () => loadProviderApplications<Application>(page),
    [page],
  )
  useRefresh(data.reload, ["order_status_update"])

  return (
    <div className="space-y-6">
      <PageHeader title="我的报名" back="/orders" />
      <LoadState
        hasData={data.data != null}
        loading={data.loading}
        error={data.error}
        reload={() => data.reload().catch(() => {})}
        empty={!data.data?.list.length}
        emptyTitle="暂无报名记录"
        emptyDescription="订单报名与队友邀请会在这里显示。"
        emptyAction={
          <Button variant="outline" className="h-11" asChild>
            <Link to="/orders">前往抢单池</Link>
          </Button>
        }
      >
        <div className="grid items-start gap-4 md:grid-cols-2">
          {data.data?.list.map((row) => (
            <Panel key={row.id} className="gap-0 shadow-sm">
              <div className="flex items-start justify-between gap-3">
                <div className="min-w-0">
                  <h2 className="font-semibold">
                    {row.service_name || "陪玩服务"}
                  </h2>
                  <p className="mt-1 font-mono text-xs break-words text-muted-foreground">
                    {row.order_no}
                  </p>
                </div>
                <Status
                  value={row.status}
                  label={getApplicationStatusLabel(row)}
                />
              </div>
              <div className="mt-4">
                <DetailGrid
                  items={[
                    { label: "队伍成员", value: formatApplicationMembers(row) },
                    { label: "报名时间", value: date(row.created_at) },
                  ]}
                />
              </div>
              <Button
                asChild
                variant="ghost"
                className="mt-4 h-11 w-full justify-end border-t px-3 pt-3 text-xs text-primary active:bg-accent/80"
              >
                <Link
                  to={`/applications/${row.order_id}?application=${row.id}&from=history`}
                >
                  查看报名
                  <ChevronRight className="size-4" />
                </Link>
              </Button>
            </Panel>
          ))}
        </div>
      </LoadState>
      <Pager
        page={page}
        total={data.data?.total || 0}
        size={data.data?.page_size || 20}
        change={setPage}
      />
    </div>
  )
}
