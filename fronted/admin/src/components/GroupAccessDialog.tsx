import { useRef, useState, type ReactNode } from "react"
import { requestId } from "@pilot/shared"
import { Feedback, Status, useLoad } from "@/components/business"
import { Button } from "@/components/ui/button"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog"

export function GroupAccessDialog<T extends { enabled: boolean }>({
  title, subject, enabledLabel, disabledLabel, enableAction, disableAction, read, change, details, onClose,
}: {
  title: string
  subject: string
  enabledLabel: string
  disabledLabel: string
  enableAction: string
  disableAction?: string
  read: () => Promise<T>
  change: (state: T, enabled: boolean, key: string) => Promise<void>
  details: (state: T) => ReactNode
  onClose: () => void
}) {
  const load = useLoad(read)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const [pending, setPending] = useState<{ state: T; enabled: boolean; key: string } | null>(null)
  const inFlight = useRef(false)
  const current = !load.loading && !load.error && typeof load.data?.enabled === "boolean" ? load.data : null

  async function submit() {
    if (!current || inFlight.current || (current.enabled && !disableAction)) return
    const intent = pending ?? { state: current, enabled: !current.enabled, key: requestId("group-access") }
    inFlight.current = true
    setBusy(true)
    setPending(intent)
    setError("")
    try {
      await change(intent.state, intent.enabled, intent.key)
      setPending(null)
      await load.reload()
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "操作结果待核，请使用原请求重试")
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }

  const action = pending ? "重试原请求" : current?.enabled ? disableAction : enableAction

  return <Dialog open onOpenChange={open => { if (!open && !inFlight.current) onClose() }}>
    <DialogContent closeDisabled={busy}>
      <DialogHeader>
        <DialogTitle>{title}</DialogTitle>
        <DialogDescription>{subject}</DialogDescription>
      </DialogHeader>
      <div className="space-y-3">
        <Status value={current?.enabled} label={current?.enabled ? enabledLabel : disabledLabel}
          readState={load.loading ? "loading" : load.error ? "error" : current ? undefined : "unread"} />
        {current && details(current)}
        <Feedback message={load.error || error} retry={load.error ? load.reload : undefined} />
      </div>
      <DialogFooter>
        <Button type="button" variant="outline" disabled={busy} onClick={onClose}>关闭</Button>
        {action && <Button type="button" disabled={!current || busy}
          actionTone={current?.enabled ? "reject" : "approve"} onClick={() => void submit()}>
          {busy ? "处理中…" : action}
        </Button>}
      </DialogFooter>
    </DialogContent>
  </Dialog>
}
