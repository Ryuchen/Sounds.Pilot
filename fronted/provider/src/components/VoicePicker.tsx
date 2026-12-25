import { useCallback, useEffect, useState } from "react"
import { api, message, requestId, useViewGuard } from "@/lib/provider"
import { shouldClearPendingOnSelection } from "@/lib/voice-pending"
import { Button } from "@pilot/shared/ui/button"
import { PrivateAudio, storeStorageKey, useSession } from "@pilot/shared"

type Recording = { id: number; title: string; duration_ms: number; audio_url: string; available: boolean }
type Page = { list: Recording[]; page: number; has_more: boolean }
type Resolution = { status: "FOUND" | "NOT_FOUND" | "REMOVED"; recording?: Recording }
function readPending(prefix: string): string | null {
  try {
    const ids: string[] = []
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i)
      if (!key?.startsWith(prefix)) continue
      const id = key.slice(prefix.length)
      if (/^[a-z0-9_-]{8,64}$/.test(id)) ids.push(id)
    }
    return ids.sort()[0] || null
  } catch { return null }
}

export function VoicePicker({ value, onChange, onBusyChange, disabled = false }: {
  value: number | null; onChange: (id: number | null) => void; onBusyChange: (busy: boolean) => void; disabled?: boolean
}) {
  const session = useSession("provider")
  const guardView = useViewGuard()
  const legacyKey = storeStorageKey(`pilot:voice-upload:v1:${session.user?.id || ""}`)
  const pendingPrefix = storeStorageKey(`pilot:voice-upload:v2:${session.user?.id || ""}:`)
  const [pending, setPending] = useState<string | null>(() => readPending(pendingPrefix))
  useEffect(() => {
    // Preserve an unfinished upload from the earlier per-tab implementation。
    try {
      const old = sessionStorage.getItem(legacyKey)
      if (old && /^[a-z0-9_-]{8,64}$/.test(old)) {
        localStorage.setItem(pendingPrefix + old, "1")
        sessionStorage.removeItem(legacyKey)
      }
    } catch { /* Uploading remains disabled if recovery storage is unavailable. */ }
    // 初值已由 useState 初始化函数读取；这里只迁移旧版按标签页保存的记录，不再立即回写状态
    const refresh = () => setPending(readPending(pendingPrefix))
    const listener = (event: StorageEvent) => {
      if (!event.key || event.key.startsWith(pendingPrefix)) refresh()
    }
    window.addEventListener("storage", listener)
    return () => window.removeEventListener("storage", listener)
  }, [legacyKey, pendingPrefix])
  const [rows, setRows] = useState<Recording[]>([])
  const [page, setPage] = useState(1)
  const [more, setMore] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState("")
  // 已选录音被移除时回落到未选择：状态里记下回落的来源，选中别的录音或记录重新
  // 变为可用后自然失效，用渲染期派生取代 effect 里的 setState。
  const [dropped, setDropped] = useState<number | null>(null)
  const selected = value !== null && dropped === value && rows.some(row => row.id === value && !row.available)
    ? null
    : value
  const load = useCallback(async (next: number) => {
    const current = guardView()
    setLoading(true)
    setError("")
    try {
      const result = await api<Page>(`/users/recordings/?page=${next}`)
      if (!current()) return
      setRows(old => next === 1 ? result.list : [...old, ...result.list])
      setPage(next)
      setMore(result.has_more)
    } catch (cause) { if (current()) setError(message(cause)) }
    finally { if (current()) setLoading(false) }
  }, [guardView])
  // 首屏加载：放到下一轮任务里执行，effect 体内不同步 setState
  useEffect(() => {
    const timer = window.setTimeout(() => void load(1), 0)
    return () => window.clearTimeout(timer)
  }, [load])
  useEffect(() => { onBusyChange(!!pending); return () => onBusyChange(false) }, [pending, onBusyChange])
  // 已选录音不可用时不回写父组件状态：用户改选时记下回落的来源，select 与提示都直接
  // 用渲染期算出的 selected，父组件随后传入新值后 selected 自然恢复一致。
  function changeSelection(id: number | null) {
    setDropped(selected === null ? value : null)
    // 改选了一条可用录音即视为放弃核对原上传：清掉待核对记录，确认按钮随之恢复。
    if (pending && shouldClearPendingOnSelection(id, rows)) clearPending(pending)
    onChange(id)
  }
  function clearPending(id: string) {
    try { localStorage.removeItem(pendingPrefix + id) } catch { /* already saved; the next lookup can recover */ }
    setPending(readPending(pendingPrefix))
  }
  async function accept(result: Recording, id: string) {
    clearPending(id)
    onChange(result.id)
    await load(1)
    setRows(old => old.some(row => row.id === result.id) ? old : [result, ...old])
  }
  async function resolve() {
    if (!pending || disabled) return
    const current = guardView()
    setLoading(true); setError("")
    try {
      const result = await api<Resolution>(`/users/recordings/resolve/?client_request_id=${encodeURIComponent(pending)}`)
      if (!current()) return
      if (result.status === "FOUND" && result.recording) await accept(result.recording, pending)
      else if (result.status === "REMOVED") { clearPending(pending); setError("该录音已移除，请重新选择。") }
      else setError("暂未查到上传结果；请求可能仍在处理中。可稍后核对，或选择同一文件重试。")
    } catch (cause) { if (current()) setError(`${message(cause)}，请稍后再次核对。`) }
    finally { if (current()) setLoading(false) }
  }
  async function upload(file: File) {
    if (disabled) return
    const current = guardView()
    const id = pending || requestId("voice")
    try { localStorage.setItem(pendingPrefix + id, "1") } catch {
      setError("无法保存上传恢复信息，请检查浏览器存储后重试。")
      return
    }
    setPending(id)
    setLoading(true)
    onBusyChange(true)
    setError("")
    try {
      const form = new FormData()
      form.append("audio", file)
      form.append("client_request_id", id)
      const result = await api<Recording>("/users/recordings/", { method: "POST", data: form })
      if (!current()) return
      await accept(result, id)
    } catch (cause) {
      if (!current()) return
      // Keep the key even for validation failures: a previous attempt with
      // this key may still be in flight and commit after a retry is rejected.
      setError(`${message(cause)}，请核对上传结果；若原文件无效，可重新选择音频重试，或从列表改选已有录音。`)
    }
    finally { if (current()) setLoading(false) }
  }
  const chosen = rows.find(row => row.id === selected)
  const locked = loading || disabled
  return <div className="space-y-2 rounded-md border p-3">
    <label className="block text-sm font-medium" htmlFor="audition-recording">选择本人试音录音</label>
    <select id="audition-recording" className="h-10 w-full rounded-md border bg-background px-2 text-sm" value={selected ?? ""}
      disabled={locked} onChange={event => changeSelection(event.target.value ? Number(event.target.value) : null)}>
      <option value="">请选择录音</option>
      {rows.map(row => <option key={row.id} value={row.id} disabled={!row.available}>{row.title} · {Math.ceil(row.duration_ms / 1000)} 秒{!row.available ? " · 暂不可用" : ""}</option>)}
    </select>
    {chosen?.available && <PrivateAudio role="provider" className="w-full" src={chosen.audio_url} label="试听本人录音" />}
    {chosen && !chosen.available && <p role="alert" className="text-sm text-destructive">录音暂不可用，请选择其他录音或重新上传。</p>}
    {more && <Button type="button" variant="outline" disabled={locked} onClick={() => void load(page + 1)}>加载更多录音</Button>}
    {pending && <div className="space-y-2"><p className="text-sm">上次上传结果待核对。</p>
      <Button type="button" variant="outline" disabled={locked} onClick={() => void resolve()}>核对上传结果</Button></div>}
    <label className="block text-sm">上传新录音
      <input className="mt-1 block w-full text-sm" type="file" accept=".mp3,.m4a,.wav,.ogg,.opus,audio/*" disabled={locked}
        onChange={event => { const file = event.target.files?.[0]; event.target.value = ""; if (file) void upload(file) }} />
    </label>
    <p className="text-xs text-muted-foreground">上传成功后保存到本人录音库，可再次使用。</p>
    {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
  </div>
}
