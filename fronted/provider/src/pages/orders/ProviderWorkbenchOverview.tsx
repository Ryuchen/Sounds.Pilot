import { coinUnit } from "@pilot/shared"
import { Badge } from "@pilot/shared/ui/badge"
import { AvailabilityControl, LoadState, Stat } from "@/components/provider-ui"
import { money } from "@/lib/provider"
import type { Stats } from "./order-types"

export function ProviderWorkbenchOverview({
  nickname,
  username,
  isVerified,
  statsData,
  statsLoading,
  statsError,
  reloadStats,
  busy,
  availabilityBusy,
  onAvailabilityChange,
}: {
  nickname?: string
  username?: string
  isVerified?: boolean
  statsData: Stats | null
  statsLoading: boolean
  statsError: string
  reloadStats: () => Promise<unknown>
  busy: boolean
  availabilityBusy: boolean
  onAvailabilityChange: (next: "AVAILABLE" | "OFFLINE") => void
}) {
  return (
    <LoadState
      loading={statsLoading}
      error={statsError}
      hasData={statsData != null}
      reload={() => reloadStats().catch(() => {})}
    >
      <section className="provider-workbench-overview overflow-hidden rounded-[12px] border bg-card shadow-sm">
        <div className="flex flex-col gap-5 p-4 sm:flex-row sm:items-center sm:justify-between md:p-5">
          <div className="flex items-center gap-3">
            <span className="grid size-12 shrink-0 place-items-center rounded-full bg-primary/10 text-lg font-semibold text-primary">
              {(nickname || username || "陪").slice(0, 1)}
            </span>
            <div>
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-lg font-semibold">
                  {nickname || username || "陪玩"}
                  ，欢迎回来
                </h2>
                {isVerified && (
                  <Badge
                    variant="outline"
                    className="border-success/25 bg-success/10 text-success"
                  >
                    已认证
                  </Badge>
                )}
              </div>
              <p className="mt-1 text-xs text-muted-foreground">
                完成率 {statsData?.completion_rate ?? "—"}% · 评分{" "}
                {statsData?.rating_count ? statsData.rating_avg : "—"}
                {!!statsData?.max_concurrent_orders && (
                  <> · 最多同时进行 {statsData.max_concurrent_orders} 单</>
                )}
              </p>
            </div>
          </div>
          <AvailabilityControl
            status={statsData?.escort_status}
            disabled={busy || statsLoading || !!statsError}
            busy={availabilityBusy}
            onChange={onAvailabilityChange}
          />
        </div>
        {statsData && (
          <section
            className="provider-workbench-metrics grid grid-cols-2 md:grid-cols-4"
            aria-label="接单概况"
          >
            <Stat
              label="今日接单"
              value={
                <>
                  {statsData.today_orders}
                  <span className="ml-1 text-xs font-normal text-muted-foreground">
                    单
                  </span>
                </>
              }
            />
            <Stat
              label="服务中"
              value={
                <>
                  {statsData.serving}
                  <span className="ml-1 text-xs font-normal text-muted-foreground">
                    单
                  </span>
                </>
              }
            />
            <Stat
              label="完成率"
              value={
                <>
                  {statsData.completion_rate}
                  <span className="ml-1 text-xs font-normal text-muted-foreground">
                    %
                  </span>
                </>
              }
            />
            <Stat
              label="服务及推荐净收益"
              value={
                <>
                  {money(statsData.total_income, statsData.coin_units_per_coin)}
                  <span className="ml-1 text-xs font-normal text-muted-foreground">
                    {coinUnit()}
                  </span>
                </>
              }
            />
          </section>
        )}
      </section>
    </LoadState>
  )
}
