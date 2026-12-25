import { useCallback, useEffect, useRef, useState, type ReactNode } from "react"
import { Link } from "react-router"
import { ApiError, clearSession, getSession, getStoreSlug, requestId, storeStorageKey, useSession } from "@pilot/shared"
import { Button } from "@pilot/shared/ui/button"
import { api } from "./ui"

const followPath = "/club/store-follow/"

type FollowStatus = { following: boolean; followers_count: number }
type FollowRequest = { following: boolean; client_request_id: string }
type FollowView =
  | { kind: "loading" }
  | { kind: "ready"; follow: FollowStatus; issue: string }
  | { kind: "error"; issue: string; pending: FollowRequest | null; corrupt?: boolean }

export class FollowPendingCorruptError extends Error {
  constructor() {
    super("本机保存的关注核对信息已损坏")
  }
}
export function isFollowPendingCorrupt(error: unknown): boolean {
  return error instanceof FollowPendingCorruptError
}
export function clearFollowPending(key: string): void {
  sessionStorage.removeItem(key)
}

export function readFollowPending(key: string): FollowRequest | null {
  const raw = sessionStorage.getItem(key)
  if (!raw) return null
  let pending: unknown
  try {
    pending = JSON.parse(raw)
  } catch {
    throw new FollowPendingCorruptError()
  }
  const id = (pending as FollowRequest | null)?.client_request_id
  if (typeof (pending as FollowRequest | null)?.following !== "boolean" || typeof id !== "string"
      || !id.startsWith("follow-") || id.length > 64 || id.trim() !== id) {
    throw new FollowPendingCorruptError()
  }
  return { following: (pending as FollowRequest).following, client_request_id: id }
}

function checkedStatus(result: FollowStatus): FollowStatus {
  if (typeof result?.following !== "boolean" || !Number.isSafeInteger(result.followers_count)
      || result.followers_count < 0) {
    throw new Error("关注状态返回不完整")
  }
  return result
}

function FollowSummary({ detail, issue, action }: { detail?: string; issue?: string; action: ReactNode }) {
  return (
    <section aria-labelledby="boss-store-follow-title" className="flex items-center justify-between gap-3 rounded-xl border border-border bg-card p-3">
      <div className="min-w-0">
        <h2 id="boss-store-follow-title" className="text-sm font-semibold">门店关注</h2>
        {detail && <p className="mt-1 text-sm text-muted-foreground" role="status">{detail}</p>}
        {issue && <p className="mt-1 text-sm text-destructive" role="alert">{issue}</p>}
      </div>
      {action}
    </section>
  )
}

const pendingMessage = "上次操作结果尚未确认，请核对原请求。"

function FollowControl({ storeSlug, loginId }: { storeSlug: string; loginId: string }) {
  const [view, setView] = useState<FollowView>({ kind: "loading" })
  const inFlight = useRef<AbortController | null>(null)
  const key = storeStorageKey(`pilot:boss:web:store-follow:${loginId}`, storeSlug)

  const check = useCallback(async (requested?: FollowRequest) => {
    const sameLogin = () => getStoreSlug() === storeSlug && getSession("boss").sessionId === loginId
    if (inFlight.current || !sameLogin()) return
    const controller = new AbortController()
    inFlight.current = controller
    const active = () => inFlight.current === controller && sameLogin()
    const options = { signal: controller.signal }
    let pending: FollowRequest | null = null
    let issue = ""
    setView({ kind: "loading" })

    try {
      pending = readFollowPending(key)
      if (pending && pending.client_request_id !== requested?.client_request_id) {
        setView({ kind: "error", issue: pendingMessage, pending })
        return
      }
      if (requested) {
        const command = pending ?? requested
        sessionStorage.setItem(key, JSON.stringify(command))
        pending = command
        try {
          const receipt = checkedStatus(await api.put<FollowStatus>(followPath, command, options))
          if (receipt.following !== command.following) throw new Error("原关注回执无法核对")
        } catch (error) {
          if (!(error instanceof ApiError) || ![400, 403, 409].includes(error.status)) throw error
          if (!active()) return
          issue = error.message
        }
      }
      if (!active()) return
      // A repeated PUT returns the old receipt. Read the current store state separately.
      const follow = checkedStatus(await api.get<FollowStatus>(followPath, undefined, options))
      if (!active()) return
      if (pending) sessionStorage.removeItem(key)
      setView({ kind: "ready", follow, issue })
    } catch (error) {
      if (!active()) return
      if (error instanceof ApiError && error.status === 401) {
        clearSession("boss")
        return
      }
      const corrupt = isFollowPendingCorrupt(error)
      const readError = corrupt
        ? "本机保存的关注核对信息已损坏，可清除后重新读取关注状态。"
        : error instanceof ApiError ? error.message : "暂时无法核对本店关注状态，请重试。"
      setView({
        kind: "error",
        pending,
        corrupt,
        issue: issue || (corrupt ? readError : pending ? pendingMessage : readError),
      })
    } finally {
      if (inFlight.current === controller) inFlight.current = null
    }
  }, [key, loginId, storeSlug])

  // 挂载即核对关注状态：先 setView 再发请求，属外部系统同步，没有渲染期可替代写法。
  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect -- 首次读取门店关注状态，必须在挂载后发起请求
    void check()
  }, [check])
  useEffect(() => () => {
    inFlight.current?.abort()
    inFlight.current = null
  }, [check])

  if (view.kind === "loading") {
    return <FollowSummary detail="正在核对本店关注状态…" action={<Button variant="outline" className="h-11" disabled>核对中</Button>} />
  }
  if (view.kind === "error") {
    const pending = view.pending
    if (view.corrupt) {
      return <FollowSummary issue={view.issue} action={
        <Button type="button" variant="outline" className="h-11" onClick={() => {
          clearFollowPending(key)
          setView({ kind: "loading" })
          void check()
        }}>清除本地核对记录并重试</Button>
      } />
    }
    return <FollowSummary issue={view.issue} action={
      <Button type="button" variant="outline" className="h-11" onClick={() => void check(pending ?? undefined)}>
        {pending ? "核对原请求" : "重新读取"}
      </Button>
    } />
  }

  const { following, followers_count } = view.follow
  return <FollowSummary
    detail={`${following ? "已关注" : "未关注"} · ${followers_count.toLocaleString("zh-CN")} 人关注本店`}
    issue={view.issue}
    action={<Button type="button" variant={following ? "outline" : "default"} className="h-11" onClick={() => void check({
      following: !following,
      client_request_id: requestId("follow"),
    })}>
      {following ? "取消关注" : "关注本店"}
    </Button>}
  />
}

export function StoreFollow({ storeSlug }: { storeSlug: string }) {
  const { token, sessionId } = useSession("boss")
  if (!token || !sessionId) {
    return <FollowSummary detail="登录本店当前账号后可关注" action={
      <Button asChild variant="outline" className="h-11"><Link to="/login?next=%2Fhome">登录后关注</Link></Button>
    } />
  }
  return <FollowControl key={`${storeSlug}:${sessionId}`} storeSlug={storeSlug} loginId={sessionId} />
}
