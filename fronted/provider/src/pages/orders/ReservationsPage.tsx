import {
  createReservationRequest,
  executeReservationRequest,
  mutateAndReload,
  readReservationRequest,
  reservationRequestActionLabel,
  reservationRequestNotice,
  reservationRequestStorageKey,
  useSession,
  type ReservationRequestAction,
  type ReservationRequestIntent,
  type ReservationRequestSnapshot,
} from "@pilot/shared"
import { ArrowLeft, CalendarClock, ChevronRight } from "lucide-react"
import { useMemo, useState } from "react"
import { Link, useSearchParams } from "react-router"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { Textarea } from "@pilot/shared/ui/textarea"
import {
  Confirm,
  DetailGrid,
  Field,
  LoadState,
  Notice,
  PageHeader,
  Panel,
  Status,
} from "@/components/provider-ui"
import { api, date, useLoad, useRefresh, useViewGuard } from "@/lib/provider"
import { isReservationRequestBlocked } from "./order-helpers"
import type { Reservation, ReservationCursor } from "./order-types"

export function ReservationsPage() {
  const guardView = useViewGuard()
  const session = useSession("provider")
  const [params, setParams] = useSearchParams()
  const id = Number(params.get("id"))
  const requestKey = reservationRequestStorageKey(
    "provider",
    session.user?.id,
    id || "create",
  )
  const [cursor, setCursor] = useState<ReservationCursor | null>(null)
  const [rowsState] = useState<Reservation[]>([])
  const [action, setAction] = useState("")
  const [reason, setReason] = useState("")
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState("")
  const [requestSnapshotState, setRequestSnapshotState] =
    useState<ReservationRequestSnapshot>(() =>
      id && session.user?.id
        ? readReservationRequest(localStorage, requestKey)
        : { intent: null, error: "" },
    )
  const data = useLoad(async () => {
    if (id) {
      return {
        detail: await api<Reservation>(`/orders/reservations/${id}/`),
        page: null,
      }
    }
    const page = await api<{
      items: Reservation[]
      next_cursor: ReservationCursor | null
    }>(
      `/orders/reservations/?role=provider&cursor=1&page_size=20${cursor ? `&before_time=${encodeURIComponent(cursor.start_time)}&before_id=${cursor.id}` : ""}`,
    )
    return { detail: null, page }
  }, [id, cursor])

  // 原请求按预约读取：与 requestKey 绑定保存，key 变了渲染期直接回落，不需要 effect 回写。
  const readRequest = () =>
    id && session.user?.id
      ? readReservationRequest(localStorage, requestKey)
      : { intent: null, error: "" }
  const [requestDraft, setRequestDraftState] = useState(() => ({
    key: requestKey,
    value: requestSnapshotState,
  }))
  const requestValue =
    requestDraft.key === requestKey ? requestDraft.value : readRequest()
  const setRequestSnapshot = (value: ReservationRequestSnapshot) => {
    setRequestDraftState({ key: requestKey, value })
    setRequestSnapshotState(value)
  }

  // 预约列表按读取到的分页快照合并：快照换了就在渲染期按 cursor 重新累计，不需要 effect 回写。
  const reservationPage = data.data?.page
  const [mergedRows] = useState<{ base: object; items: Reservation[] } | null>(
    null,
  )
  const reservationRows = useMemo(() => {
    if (!reservationPage) return rowsState
    if (mergedRows && mergedRows.base === reservationPage) {
      return mergedRows.items
    }
    return cursor
      ? [
          ...new Map(
            [...rowsState, ...reservationPage.items].map((row) => [
              row.id,
              row,
            ]),
          ).values(),
        ]
      : reservationPage.items
  }, [reservationPage, mergedRows, cursor, rowsState])

  useRefresh(async () => {
    if (!busy) {
      setCursor(null)
      await data.reload()
    }
  }, ["reservation_status_update"])

  const detail = data.data?.detail
  const pendingRequest = requestValue.intent
  const requestBlocked = isReservationRequestBlocked(requestValue)

  async function act(original?: ReservationRequestIntent) {
    const selected = original?.action || action
    if (
      !id ||
      busy ||
      !session.user?.id ||
      !["confirm", "reject", "cancel"].includes(selected)
    ) {
      return
    }
    if (
      !original &&
      (!detail ||
        data.loading ||
        data.error ||
        requestValue.intent ||
        requestValue.error ||
        !detail.allowed_actions.includes(selected))
    ) {
      return
    }
    if (original && requestValue.intent?.decisionKey !== original.decisionKey) {
      return
    }
    setBusy(true)
    setNotice("")
    try {
      const request =
        original ||
        createReservationRequest({
          role: "provider",
          accountId: session.user!.id,
          action: selected as ReservationRequestAction,
          reservationId: id,
          payload: { reason: selected === "confirm" ? "" : reason.trim() },
        })
      const outcome = await mutateAndReload({
        role: "provider",
        isCurrent: guardView(),
        mutate: () =>
          executeReservationRequest({
            storage: localStorage,
            key: requestKey,
            request,
            post: (path, payload) =>
              api<Reservation>(path, { method: "POST", data: payload }),
            acceptsResult: (result) => result?.id === id,
          }),
        reload: data.reload,
      })
      if (outcome.stale) return
      if (outcome.error) throw outcome.error
      setRequestSnapshot(readReservationRequest(localStorage, requestKey))
      setNotice(
        outcome.reloadError
          ? "预约操作已成功，但最新状态刷新失败，请重新加载核对。"
          : selected === "confirm"
            ? "本人确认决定已保存，请核对双方确认进度。"
            : selected === "reject"
              ? "本人拒绝决定已保存。"
              : "预约已取消。",
      )
      setAction("")
      setReason("")
    } catch (cause) {
      const failure = reservationRequestNotice(cause)
      setRequestSnapshot(readReservationRequest(localStorage, requestKey))
      setNotice(`${failure.title}：${failure.detail}`)
      setAction("")
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-6">
      <PageHeader title={id ? "预约详情" : "我的预约"}>
        {id > 0 ? (
          <Button
            variant="outline"
            className="h-11"
            onClick={() => {
              setParams({})
              setCursor(null)
            }}
          >
            <ArrowLeft className="size-4" />
            全部预约
          </Button>
        ) : (
          <Badge variant="outline" className="mt-1">
            北京时间
          </Badge>
        )}
      </PageHeader>
      <Notice>{notice}</Notice>
      {(pendingRequest || requestValue.error) && (
        <Notice error={requestBlocked}>
          <div className="space-y-2">
            <strong>
              {requestBlocked ? "预约结果待核对" : "预约结果未知"}
            </strong>
            {pendingRequest && (
              <p>
                原操作：{reservationRequestActionLabel(pendingRequest.action)}
                ；请求编号 {pendingRequest.decisionKey}
              </p>
            )}
            <p>
              {requestValue.error ||
                (requestBlocked
                  ? "原请求已保留，不能换号或修改决定。请刷新预约或联系客服核对。"
                  : "原请求已保留，可同号重试；不要改成其他决定。")}
            </p>
            <div className="flex flex-wrap gap-2">
              {pendingRequest && !requestBlocked && (
                <Button
                  size="sm"
                  disabled={busy}
                  onClick={() => void act(pendingRequest)}
                >
                  同号重试原请求
                </Button>
              )}
              <Button
                size="sm"
                variant="outline"
                disabled={busy}
                onClick={() => {
                  setRequestSnapshot(
                    readReservationRequest(localStorage, requestKey),
                  )
                  void data.reload().catch(() => {})
                }}
              >
                刷新预约
              </Button>
              <Button size="sm" variant="ghost" asChild>
                <Link to="/support-chat">联系客服</Link>
              </Button>
            </div>
          </div>
        </Notice>
      )}
      <LoadState
        hasData={data.data != null}
        loading={data.loading}
        error={data.error}
        reload={() => data.reload().catch(() => {})}
        empty={!detail && !reservationRows.length}
        emptyTitle="暂无预约"
        emptyDescription="老板预约后，档期与游戏要求会显示在这里。"
        emptyAction={
          <Button variant="outline" className="h-11" asChild>
            <Link to={id ? "/reservations" : "/orders"}>
              {id ? "查看我的预约" : "返回接单工作台"}
            </Link>
          </Button>
        }
      >
        <div
          className={
            detail
              ? "mx-auto max-w-2xl"
              : "grid items-start gap-4 md:grid-cols-2"
          }
        >
          {(detail ? [detail] : reservationRows).map((row) => {
            const content = (
              <>
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <h2
                      className={
                        detail ? "text-lg font-semibold" : "font-semibold"
                      }
                    >
                      {row.service?.name}
                    </h2>
                    <p className="mt-1 font-mono text-xs break-words text-muted-foreground">
                      {row.reservation_no}
                    </p>
                  </div>
                  <Status
                    value={row.status}
                    label={row.status === "PENDING" ? "待确认" : undefined}
                  />
                </div>
                {detail ? (
                  <div className="mt-5 rounded-[8px] bg-primary/5 p-4">
                    <p className="flex items-center gap-2 text-sm font-medium">
                      <CalendarClock className="size-4 shrink-0 text-primary" />
                      {date(row.start_time)} — {date(row.end_time)}
                    </p>
                    <p className="mt-2 text-xs text-muted-foreground">
                      {row.duration_minutes} 分钟 · {row.game_rounds} 份 ·
                      北京时间
                    </p>
                  </div>
                ) : (
                  <>
                    <p className="mt-4 flex items-center gap-2 text-sm">
                      <CalendarClock className="size-4 shrink-0 text-primary" />
                      {date(row.start_time)} — {date(row.end_time)}
                    </p>
                    <p className="mt-2 text-xs text-muted-foreground">
                      {row.duration_minutes} 分钟 · {row.game_rounds} 份 ·{" "}
                      {row.customer?.name}
                    </p>
                  </>
                )}
                {detail ? (
                  <>
                    <div className="mt-4">
                      <DetailGrid
                        items={[
                          { label: "老板", value: row.customer?.name || "—" },
                          { label: "区服", value: row.game_region || "—" },
                          {
                            label: "游戏昵称",
                            value: row.game_nickname || "—",
                          },
                          { label: "游戏UID", value: row.game_uid || "—" },
                        ]}
                      />
                    </div>
                    <p className="mt-4 text-sm leading-6 text-muted-foreground">
                      {row.remark || "无备注"}
                    </p>
                    {(row.cancel_reason || row.reject_reason) && (
                      <Notice>{row.cancel_reason || row.reject_reason}</Notice>
                    )}
                    <div className="mt-5 flex flex-wrap justify-end gap-2 border-t pt-4">
                      {row.allowed_actions
                        .filter((value) =>
                          ["confirm", "reject", "cancel"].includes(value),
                        )
                        .map((value) => (
                          <Button
                            key={value}
                            disabled={
                              busy || !!pendingRequest || !!requestValue.error
                            }
                            variant={
                              value === "confirm" ? "default" : "outline"
                            }
                            onClick={() => {
                              setAction(value)
                              setReason("")
                            }}
                          >
                            {
                              {
                                confirm: "确认预约",
                                reject: "拒绝预约",
                                cancel: "取消预约",
                              }[value]
                            }
                          </Button>
                        ))}
                      {row.order && (
                        <Button variant="outline" asChild>
                          <Link to={`/orders?order=${row.order}`}>
                            查看订单 {row.order_no}
                          </Link>
                        </Button>
                      )}
                    </div>
                  </>
                ) : (
                  <span className="mt-4 flex items-center justify-end border-t pt-3 text-xs font-medium text-primary">
                    查看预约
                    <ChevronRight className="size-4" />
                  </span>
                )}
              </>
            )
            return detail ? (
              <Panel key={row.id} className="gap-0">
                {content}
              </Panel>
            ) : (
              <button
                key={row.id}
                type="button"
                className="w-full rounded-[12px] border bg-card p-4 text-left shadow-sm hover:border-primary/30 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none active:bg-accent/30 md:p-5"
                onClick={() => setParams({ id: String(row.id) })}
              >
                {content}
              </button>
            )
          })}
        </div>
      </LoadState>
      {!id && data.data?.page?.next_cursor && (
        <Button
          variant="outline"
          disabled={data.loading}
          onClick={() => setCursor(data.data!.page!.next_cursor)}
        >
          加载更多
        </Button>
      )}
      <Confirm
        open={!!action}
        title={
          { confirm: "确认预约", reject: "拒绝预约", cancel: "取消预约" }[
            action
          ] || "处理预约"
        }
        description="请核对预约时段与服务安排。"
        confirmVariant={action === "confirm" ? "default" : "destructive"}
        label={
          action === "confirm"
            ? "确认档期"
            : action === "reject"
              ? "确认拒绝"
              : "确认取消"
        }
        onClose={() => setAction("")}
        onConfirm={() => void act()}
        busy={busy}
        disabled={action !== "confirm" && !reason.trim()}
      >
        {detail && (
          <p className="text-sm">
            {detail.reservation_no} · {date(detail.start_time)}
          </p>
        )}
        {action !== "confirm" && (
          <Field label="原因">
            <Textarea
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              maxLength={200}
            />
          </Field>
        )}
      </Confirm>
    </div>
  )
}
