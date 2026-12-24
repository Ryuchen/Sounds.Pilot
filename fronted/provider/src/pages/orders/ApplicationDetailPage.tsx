import { mutateAndReload, providerApplicationPresentation } from "@pilot/shared"
import { CalendarClock, ChevronRight } from "lucide-react"
import { useState } from "react"
import { Link, useParams, useSearchParams } from "react-router"
import { VoicePicker } from "@/components/VoicePicker"
import { Button } from "@pilot/shared/ui/button"
import {
  Confirm,
  DetailGrid,
  LoadState,
  Notice,
  PageHeader,
  Panel,
  Status,
} from "@/components/provider-ui"
import {
  api,
  date,
  message,
  uncertain,
  useLoad,
  useRefresh,
  useViewGuard,
} from "@/lib/provider"
import {
  formatApplicationMembers,
  getApplicationStatusLabel,
} from "./order-helpers"
import type { Application, ApplicationDetail } from "./order-types"

export function ApplicationDetailPage() {
  const { orderId } = useParams()
  const application = useSearchParams()[0].get("application")
  // 换订单或换报名时整块重建状态（提示、确认、录音），比在 effect 里逐项清空更直接。
  return (
    <ApplicationDetailPageView key={`${orderId || ""}:${application || ""}`} />
  )
}

function ApplicationDetailPageView() {
  const guardView = useViewGuard()
  const { orderId } = useParams()
  const [params, setParams] = useSearchParams()
  const id = Number(params.get("application"))
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState("")
  const [confirm, setConfirm] = useState(false)
  const [recording, setRecording] = useState<number | null>(null)
  const [recordingBusy, setRecordingBusy] = useState(false)
  const data = useLoad(
    async () =>
      id
        ? {
            detail: await api<ApplicationDetail>(
              `/orders/orders/${orderId}/applications/${id}/mine/`,
            ),
            applications: null,
          }
        : {
            detail: null,
            applications: (
              await api<{ applications: Application[] }>(
                `/orders/orders/${orderId}/applications/mine/`,
              )
            ).applications,
          },
    [orderId, id],
  )
  useRefresh(data.reload, ["order_status_update"])

  async function act(action: string) {
    if (busy || data.loading || data.error) {
      setNotice("请先重新读取报名状态。")
      return
    }
    setBusy(true)
    setConfirm(false)
    const current = guardView()
    try {
      const outcome = await mutateAndReload({
        role: "provider",
        isCurrent: current,
        mutate: () =>
          api(`/orders/orders/${orderId}/applications/${id}/action/`, {
            method: "POST",
            data: {
              action,
              ...(["CONFIRM_TEAM", "SUBMIT_VOICE"].includes(action) &&
              data.data?.detail?.order.audition_recordings_required
                ? { recording_id: recording }
                : {}),
            },
          }),
        reload: data.reload,
      })
      if (outcome.stale || !current()) return
      if (outcome.error) {
        setNotice(
          uncertain(outcome.error)
            ? outcome.reloadError
              ? "操作结果未确认，报名状态刷新失败，请重新读取核对后再操作。"
              : "操作结果未确认，请核对最新报名状态后再继续。"
            : message(outcome.error),
        )
        return
      }
      const success =
        action === "CONFIRM_TEAM"
          ? "组队已确认"
          : action === "SUBMIT_VOICE"
            ? "试音录音已提交"
            : "报名已撤回"
      setNotice(
        outcome.reloadError
          ? `${success}，但报名状态刷新失败，请重新读取核对，勿重复提交。`
          : success,
      )
    } catch (cause) {
      if (!current()) return
      setNotice(
        uncertain(cause)
          ? "操作结果未确认，请核对最新报名状态。"
          : message(cause),
      )
    } finally {
      setBusy(false)
    }
  }

  const detail = data.data?.detail
  const presentation = detail ? providerApplicationPresentation(detail) : null

  return (
    <div className="space-y-6">
      <PageHeader
        title="报名详情"
        back={params.get("from") === "history" ? "/applications" : "/messages"}
      />
      <Notice>{notice}</Notice>
      <LoadState
        hasData={data.data != null}
        loading={data.loading}
        error={data.error}
        reload={() => data.reload().catch(() => {})}
        empty={!detail && !data.data?.applications?.length}
        emptyTitle="未找到该报名"
        emptyDescription="请返回报名列表或消息，重新核对邀请信息。"
        emptyAction={
          <Button variant="outline" className="h-11" asChild>
            <Link to="/applications">查看我的报名</Link>
          </Button>
        }
      >
        {data.data?.applications && (
          <div className="mx-auto max-w-2xl space-y-2">
            {data.data.applications.map((row) => (
              <button
                key={row.id}
                type="button"
                className="flex min-h-16 w-full items-center gap-3 rounded-[8px] border bg-card p-3 text-left"
                onClick={() =>
                  setParams((old) => {
                    old.set("application", String(row.id))
                    return old
                  })
                }
              >
                <span className="min-w-0 flex-1">
                  <span className="block text-sm font-medium">
                    {formatApplicationMembers(row)}
                  </span>
                  <span className="mt-1 block text-xs text-muted-foreground">
                    {date(row.created_at)}
                  </span>
                </span>
                <Status
                  value={row.status}
                  label={getApplicationStatusLabel(row)}
                />
                <ChevronRight className="size-4 shrink-0 text-muted-foreground" />
              </button>
            ))}
          </div>
        )}
        {detail && presentation && (
          <Panel className="mx-auto w-full max-w-2xl gap-0">
            <div className="flex items-start justify-between gap-3">
              <div className="min-w-0">
                <h2 className="text-lg font-semibold">
                  {detail.order.service_name_snapshot ||
                    detail.order.service?.name ||
                    "陪玩服务"}
                </h2>
                <p className="mt-1 font-mono text-xs break-words text-muted-foreground">
                  {detail.order.entity_no || detail.order.order_no}
                </p>
              </div>
              <Status
                value={detail.application.status}
                label={getApplicationStatusLabel(detail.application)}
              />
            </div>
            <div className="mt-4">
              <DetailGrid
                items={[
                  {
                    label: "队伍成员",
                    value: formatApplicationMembers(detail.application),
                  },
                  {
                    label: "报名时间",
                    value: date(detail.application.created_at),
                  },
                ]}
              />
            </div>
            <div className="mt-3">
              <Notice>{presentation.notice}</Notice>
            </div>
            {detail.order.audition_recordings_required &&
              detail.order.status === "PENDING" &&
              detail.application.status === "PENDING" &&
              detail.application.my_recording_unavailable && (
                <p role="alert" className="mt-3 text-sm text-destructive">
                  本人报名录音暂不可用，请撤回报名后选择其他录音或重新上传。
                </p>
              )}
            {detail.order.reservation_origin && (
              <p className="mt-4 flex items-start gap-2 rounded-[8px] bg-primary/5 p-4 text-sm">
                <CalendarClock className="size-4 shrink-0 text-primary" />
                <span>
                  预约 {date(detail.order.reservation_origin.start_time)} —{" "}
                  {date(detail.order.reservation_origin.end_time)}
                </span>
              </p>
            )}
            {detail.order.audition_recordings_required &&
              detail.order.status === "PENDING" &&
              detail.application.status === "PENDING" &&
              !detail.application.my_recording_submitted &&
              (!detail.application.is_partner ||
                detail.application.partner_confirmed) && (
                <div className="mt-4 space-y-3">
                  <p className="text-sm">
                    请补充本人的试音录音，老板试听后才能选择。
                  </p>
                  <VoicePicker
                    key={`supplement-${orderId}-${id}`}
                    value={recording}
                    onChange={setRecording}
                    onBusyChange={setRecordingBusy}
                  />
                  <Button
                    disabled={busy || recordingBusy || !recording}
                    onClick={() => void act("SUBMIT_VOICE")}
                  >
                    提交试音录音
                  </Button>
                </div>
              )}
            <div className="mt-5 flex flex-wrap justify-end gap-2 border-t pt-4">
              {presentation.canConfirm &&
                detail.order.audition_recordings_required && (
                  <VoicePicker
                    key={`${orderId}-${id}`}
                    value={recording}
                    onChange={setRecording}
                    onBusyChange={setRecordingBusy}
                  />
                )}
              {presentation.canConfirm && (
                <Button
                  disabled={
                    busy ||
                    recordingBusy ||
                    (!!detail.order.audition_recordings_required && !recording)
                  }
                  onClick={() => void act("CONFIRM_TEAM")}
                >
                  确认组队
                </Button>
              )}
              {presentation.canWithdraw && (
                <Button
                  variant="outline"
                  disabled={busy}
                  onClick={() => setConfirm(true)}
                >
                  {detail.application.is_partner &&
                  !detail.application.partner_confirmed
                    ? "拒绝邀请"
                    : "撤回报名"}
                </Button>
              )}
            </div>
          </Panel>
        )}
      </LoadState>
      <Confirm
        open={confirm}
        title="撤回报名"
        confirmVariant="destructive"
        label="确认撤回"
        description="撤回后不再参与本次报名；请核对订单与队友信息。"
        onClose={() => setConfirm(false)}
        onConfirm={() => void act("WITHDRAW")}
        busy={busy}
      >
        {detail && (
          <DetailGrid
            items={[
              {
                label: "订单",
                value: detail.order.entity_no || detail.order.order_no,
              },
              {
                label: "队伍成员",
                value: formatApplicationMembers(detail.application),
              },
            ]}
          />
        )}
      </Confirm>
    </div>
  )
}
