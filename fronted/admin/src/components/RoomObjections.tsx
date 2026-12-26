import { useId, useRef, useState } from "react"
import { Link } from "react-router"
import { toast } from "sonner"
import { errorMessage, request, requestId } from "@/api/request"
import { DataTable, MutationDialog, Pagination, useList, useLiveReload, type Row } from "@/components/business"
import { Status } from "@/components/Status"
import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import { Label } from "@pilot/shared/ui"
import { formatDateTime } from "@/lib/format"
import {
  buildResolvePayload,
  formatRemainingDuration,
  objectionStatusLabel,
  objectionTimerLabel,
} from "@/lib/room-objections"

function remainingMicroseconds(row: Row): number | null {
  return typeof row.remaining_microseconds === "number" && Number.isFinite(row.remaining_microseconds)
    ? row.remaining_microseconds
    : null
}

/** Mounted only for order:view + support:edit; the server rechecks store and STAFF authority. */
export default function RoomObjections({ onResolved }: { onResolved?: () => void }) {
  const list = useList("room-objections")
  useLiveReload(list.reload)
  const [editing, setEditing] = useState<Row | null>(null)
  const [resolution, setResolution] = useState("")
  const [confirmationReady, setConfirmationReady] = useState<"" | "true" | "false">("")
  const [clientRequestId, setClientRequestId] = useState("")
  const inFlight = useRef(false)
  const fieldId = useId()
  const remaining = editing ? remainingMicroseconds(editing) : null

  function open(row: Row) {
    if (inFlight.current) return
    setEditing(row)
    setResolution("")
    setConfirmationReady("")
    setClientRequestId(requestId("room-objection"))
  }

  function updateResolution(value: string) {
    setResolution(value)
    setClientRequestId(requestId("room-objection"))
  }

  function updateConfirmationReady(value: "true" | "false") {
    setConfirmationReady(value)
    setClientRequestId(requestId("room-objection"))
  }

  async function submitResolve() {
    if (!editing || inFlight.current) return
    const payload = buildResolvePayload({
      remainingMicroseconds: remaining,
      resolution,
      clientRequestId,
      confirmationReady: remaining === null ? null : confirmationReady === "" ? null : confirmationReady === "true",
    })
    inFlight.current = true
    try {
      await request({
        url: `/room-objections/${editing.id}/resolve/`,
        method: "POST",
        data: payload,
      })
      toast.success("房间异议已处理")
      await list.reload()
      onResolved?.()
    } catch (cause) {
      const failure = cause as { status?: number; body?: { msg?: string } } | null
      const message = failure?.body?.msg || errorMessage(cause)
      await list.reload()
      if (failure?.status === 409) onResolved?.()
      throw new Error(message, { cause })
    } finally {
      inFlight.current = false
    }
  }

  return (
    <section className="min-w-0 space-y-3" aria-label="房间异议待处理" data-testid="room-objections">
      <DataTable
        title="房间异议待处理"
        description="处理期间订单结单确认保持暂停；核对结单凭证后再决定是否恢复确认计时。"
        toolbar={
          <div className="flex justify-end">
            <Button type="button" variant="outline" size="sm" disabled={list.loading} onClick={() => list.reload()}>
              刷新房间异议
            </Button>
          </div>
        }
        rows={list.rows}
        loading={list.loading}
        error={list.error}
        retry={list.reload}
        snapshotAvailable={!!list.data}
        minWidth={1000}
        empty="暂无待处理房间异议"
        emptyDescription="老板提交房间异议后，会在这里等待客服处理。"
        columns={[
          {
            key: "id",
            label: "异议编号",
            render: (row) => <span>#{row.id}</span>,
          },
          {
            key: "status",
            label: "状态",
            render: (row) => (
              <Status value={row.status} label={objectionStatusLabel(String(row.status ?? ""))} />
            ),
          },
          {
            key: "order_id",
            label: "关联订单",
            render: (row) => (
              <Button type="button" variant="link" size="sm" asChild>
                <Link to={`/orders?detail=${row.order_id}`}>订单 #{row.order_id}</Link>
              </Button>
            ),
          },
          {
            key: "reason",
            label: "异议原因",
            render: (row) => (
              <p className="max-w-80 whitespace-pre-wrap break-words">{row.reason || "—"}</p>
            ),
          },
          {
            key: "timer",
            label: "确认计时",
            render: (row) => objectionTimerLabel(remainingMicroseconds(row)),
          },
          {
            key: "created_at",
            label: "提交时间",
            render: (row) => formatDateTime(row.created_at),
          },
          {
            key: "actions",
            label: "操作",
            render: (row) => (
              <Button
                type="button"
                size="sm"
                variant="outline"
                actionTone="read"
                disabled={list.loading || !!list.error}
                onClick={() => open(row)}
              >
                处理异议
              </Button>
            ),
          },
        ]}
      />
      {list.data && (
        <Pagination
          page={list.page}
          total={list.total}
          loading={list.loading}
          onChange={list.setPage}
          pageSize={list.pageSize}
          onPageSizeChange={list.setPageSize}
          snapshotAvailable={!!list.data}
        />
      )}
      {editing && (
        <MutationDialog
          title={`处理房间异议 #${editing.id}`}
          description={`订单 #${editing.order_id} · 提交于 ${formatDateTime(editing.created_at)}。处理期间订单结单确认保持暂停；请核对订单与结单凭证后填写处理结果。`}
          onClose={() => {
            if (!inFlight.current) setEditing(null)
          }}
          onSubmit={submitResolve}
          submitText="提交处理结果"
          confirmDiscard
        >
          <dl className="grid gap-3 rounded-lg bg-muted/20 p-4 text-sm">
            <div>
              <dt className="text-xs text-muted-foreground">异议原因</dt>
              <dd className="mt-1 whitespace-pre-wrap break-words">{editing.reason || "—"}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">确认计时</dt>
              <dd className="mt-1">{objectionTimerLabel(remaining)}</dd>
            </div>
          </dl>
          <div className="grid gap-1.5">
            <Label htmlFor={`${fieldId}-resolution`}>处理结果（必填）</Label>
            <p id={`${fieldId}-resolution-hint`} className="text-xs text-muted-foreground">
              写明核对依据和处理结论，最多 1000 字。
            </p>
            <Textarea
              id={`${fieldId}-resolution`}
              name="resolution"
              value={resolution}
              maxLength={1000}
              aria-describedby={`${fieldId}-resolution-hint`}
              onChange={(event) => updateResolution(event.target.value)}
            />
            <p className="text-xs text-muted-foreground">{resolution.length}/1000</p>
          </div>
          {remaining !== null && (
            <fieldset className="space-y-3">
              <legend className="text-sm font-medium">房间确认计时处理（必选）</legend>
              <p className="text-xs text-muted-foreground">
                该异议已暂停房间结单确认计时，剩余 {formatRemainingDuration(remaining)}。请核对订单和凭证后决定是否恢复。
              </p>
              <div className="space-y-2">
                {(
                  [
                    {
                      value: "true",
                      label: "确认条件仍满足，恢复剩余确认计时",
                      hint: "恢复后老板可在剩余时间内确认结单。",
                    },
                    {
                      value: "false",
                      label: "确认条件已变化，作废原确认计时",
                      hint: "作废后需陪玩重新申请结单核实。",
                    },
                  ] as const
                ).map((option) => (
                  <label
                    key={option.value}
                    htmlFor={`${fieldId}-ready-${option.value}`}
                    className="flex items-start gap-2 rounded-lg border p-3 text-sm"
                  >
                    <input
                      id={`${fieldId}-ready-${option.value}`}
                      className="mt-0.5 size-4 accent-primary"
                      type="radio"
                      name={`${fieldId}-ready`}
                      value={option.value}
                      checked={confirmationReady === option.value}
                      onChange={() => updateConfirmationReady(option.value)}
                    />
                    <span>
                      <span className="block font-medium">{option.label}</span>
                      <span className="mt-0.5 block text-xs text-muted-foreground">{option.hint}</span>
                    </span>
                  </label>
                ))}
              </div>
              {confirmationReady === "false" && (
                <p role="alert" className="rounded-lg border border-destructive/30 bg-destructive/5 p-3 text-sm text-destructive">
                  作废后原确认计时失效，老板无法继续确认本单；需陪玩重新提交结单申请并由客服核实，已提交的处理结果不能撤回。
                </p>
              )}
            </fieldset>
          )}
        </MutationDialog>
      )}
    </section>
  )
}
