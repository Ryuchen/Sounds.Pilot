import {
  ArrowRight,
  CalendarClock,
  FileCheck2,
  ShieldCheck,
} from "lucide-react"
import { Link } from "react-router"
import { Button } from "@pilot/shared/ui/button"
import { Notice } from "@/components/provider-ui"
import { date } from "@/lib/provider"
import type { Reservation } from "./order-types"

export function OrdersSidebar({
  upcomingData,
  upcomingLoading,
  upcomingError,
  reloadUpcoming,
}: {
  upcomingData: Reservation[] | null
  upcomingLoading: boolean
  upcomingError: string
  reloadUpcoming: () => Promise<unknown>
}) {
  return (
    <aside
      className="space-y-4 lg:sticky lg:top-20"
      aria-label="服务与接单管理"
    >
      <section className="rounded-[12px] border bg-card p-4 shadow-sm">
        <div className="flex items-center gap-2">
          <CalendarClock className="size-4 text-primary" />
          <h2 className="text-sm font-semibold">接下来服务</h2>
        </div>
        <div className="mt-4 space-y-4">
          {upcomingData && upcomingError && (
            <Notice error>
              {upcomingError}
              <Button
                variant="link"
                onClick={() => void reloadUpcoming().catch(() => {})}
              >
                重试预约
              </Button>
            </Notice>
          )}
          {upcomingData && upcomingLoading && (
            <p role="status" className="text-xs text-muted-foreground">
              正在更新预约…
            </p>
          )}

          {upcomingLoading && !upcomingData ? (
            <p role="status" className="text-xs text-muted-foreground">
              正在读取预约…
            </p>
          ) : upcomingError && !upcomingData ? (
            <Notice error>
              {upcomingError}
              <Button
                variant="link"
                onClick={() => void reloadUpcoming().catch(() => {})}
              >
                重试预约
              </Button>
            </Notice>
          ) : !upcomingData?.length ? (
            <p className="text-xs leading-5 text-muted-foreground">
              暂无待服务预约
            </p>
          ) : (
            upcomingData.map((row, index) => (
              <div key={row.id} className="relative border-l pl-4">
                <span
                  className={`absolute top-1 -left-[5px] size-2.5 rounded-full border-2 border-card ${index === 0 ? "bg-primary" : "bg-muted-foreground"}`}
                />
                <p className="text-xs font-medium text-primary">
                  {date(row.start_time)}
                </p>
                <Link
                  to={`/reservations?id=${row.id}`}
                  className="mt-1 block text-sm leading-5 font-medium hover:underline"
                >
                  {row.service?.name || "预约服务"}
                </Link>
                <p className="mt-1 text-xs text-muted-foreground">
                  {row.customer?.name || "老板"} · {row.duration_minutes}{" "}
                  分钟 · {row.status === "CONFIRMED" ? "已确认" : "待确认"}
                </p>
              </div>
            ))
          )}
        </div>
        <Button
          variant="ghost"
          className="mt-4 h-11 w-full justify-between rounded-[8px] px-3 text-xs hover:bg-accent hover:text-accent-foreground active:bg-accent/80"
          asChild
        >
          <Link to="/reservations">
            查看全部档期
            <ArrowRight className="size-4" />
          </Link>
        </Button>
      </section>
      <section className="rounded-[12px] border bg-card p-4">
        <div className="flex items-center gap-2">
          <ShieldCheck className="size-4 text-primary" />
          <h2 className="text-sm font-semibold">履约提醒</h2>
        </div>
        <p className="mt-3 text-xs leading-5 text-muted-foreground">
          开始服务前上传入队截图，完成时上传结单截图；战绩凭证在报单中补齐。
        </p>
        <Button variant="outline" className="mt-4 h-11 w-full" asChild>
          <Link to="/reports">
            <FileCheck2 className="size-4" />
            核对待提交报单
          </Link>
        </Button>
      </section>
    </aside>
  )
}
