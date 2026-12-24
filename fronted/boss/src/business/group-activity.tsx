import { getStoreSlug, useSession } from "@pilot/shared"
import { useState } from "react"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { api, date, State, useLoad } from "./ui"

type GroupActivityPage = {
  groups: {
    items: { id: number; name: string }[]
    has_more: boolean
  }
  activity_receipts: {
    items: { message_id: number; title: string; received_at: string; cycle_relation: string }[]
    has_more: boolean
  }
}

function displayText(value: unknown, fallback: string) {
  return typeof value === "string" && value.trim() ? value : fallback
}

export function GroupActivityPanel() {
  const session = useSession("boss")
  const [page, setPage] = useState(1)
  const load = useLoad(async () => {
    const result = await api.get<GroupActivityPage>("/chat/user-groups/mine/", { page, page_size: 20 })
    if (!Array.isArray(result?.groups?.items) || !Array.isArray(result?.activity_receipts?.items)
        || typeof result.groups.has_more !== "boolean" || typeof result.activity_receipts.has_more !== "boolean") {
      throw new Error("暂未取得完整的群和活动结果")
    }
    return result
  }, [getStoreSlug(), session.revision, page])
  const data = load.loading || load.error ? null : load.data
  const hasMore = data?.groups.has_more || data?.activity_receipts.has_more

  return <State {...load} data={data} error={load.error && `群和活动待核对。${load.error}`} compact>
    {data && <>
      <div className="space-y-5 px-4 py-4 sm:px-5 sm:py-5">
        <section aria-labelledby="own-groups-heading">
          <h2 id="own-groups-heading" className="text-sm font-semibold">已加入的群</h2>
          {data.groups.items.length ? <ul className="mt-1 divide-y divide-border">
            {data.groups.items.map(group => <li key={group.id} className="break-words py-3 text-sm">
              {displayText(group.name, "群名称待核对")}
            </li>)}
          </ul> : <p className="boss-muted mt-2">{page > 1 ? "本页没有群" : "暂无已加入的群"}</p>}
        </section>
        <section aria-labelledby="own-group-activities-heading">
          <h2 id="own-group-activities-heading" className="text-sm font-semibold">收到的活动</h2>
          {data.activity_receipts.items.length ? <ul className="mt-1 divide-y divide-border">
            {data.activity_receipts.items.map(item => {
              const time = typeof item.received_at === "string" && Number.isFinite(Date.parse(item.received_at))
              const cycle = item.cycle_relation === "PREVIOUS" ? "旧账号周期"
                : item.cycle_relation === "CURRENT" ? "" : "账号周期待核对"
              return <li key={item.message_id} className="space-y-1 py-3 text-sm">
                <p className="break-words font-medium">{displayText(item.title, "活动名称待核对")}</p>
                <div className="boss-muted flex flex-wrap items-center gap-x-2 gap-y-1">
                  {time ? <time dateTime={item.received_at}>{date(item.received_at)}</time> : <span>接收时间待核对</span>}
                  {cycle && <Badge variant="outline">{cycle}</Badge>}
                </div>
              </li>
            })}
          </ul> : <p className="boss-muted mt-2">{page > 1 ? "本页没有活动" : "暂无收到的群活动"}</p>}
        </section>
      </div>
      {(page > 1 || hasMore) && <div className="boss-message-pagination" role="group" aria-label="群活动分页">
        <Button variant="outline" disabled={page === 1} onClick={() => setPage(current => current - 1)}>上一页</Button>
        <Button variant="outline" disabled={!hasMore} onClick={() => setPage(current => current + 1)}>下一页</Button>
      </div>}
    </>}
  </State>
}
