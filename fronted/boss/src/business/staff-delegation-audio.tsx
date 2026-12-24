import { useEffect, useLayoutEffect, useRef, useState } from "react"
import { ApiError, getSession, getStoreSlug, privateMediaTicket, sessionChangedError } from "@pilot/shared"
import { Button } from "@pilot/shared/ui/button"
import { api } from "./ui"

const firstSegmentEnd = 64 * 1024 - 1

function mediaPath(source: string) {
  const url = new URL(source, window.location.origin)
  if (url.origin !== window.location.origin || !url.pathname.startsWith("/api/media/private/") ||
    !privateMediaTicket(url.pathname)) {
    throw new Error("录音地址无效")
  }
  return url.pathname + url.search
}

async function readRecording(source: string, signal: AbortSignal, currentToken: () => string) {
  const path = mediaPath(source)

  async function segment(start: number, requestedEnd: number) {
    const response = await fetch(path, {
      headers: { Authorization: `Bearer ${currentToken()}`, Range: `bytes=${start}-${requestedEnd}` },
      mode: "same-origin",
      credentials: "same-origin",
      redirect: "error",
      cache: "no-store",
      signal,
    })
    currentToken()
    if (response.status !== 206) throw new ApiError("录音暂时无法播放", response.status)
    const range = /^bytes (\d+)-(\d+)\/(\d+)$/.exec(response.headers.get("content-range") || "")
    const total = Number(range?.[3])
    const end = Number(range?.[2])
    if (!range || Number(range[1]) !== start || !Number.isSafeInteger(total) || total <= start ||
      end !== Math.min(requestedEnd, total - 1)) {
      throw new Error("录音分段不完整")
    }
    const part = await response.blob()
    currentToken()
    if (part.size !== end - start + 1 || !part.type.startsWith("audio/")) {
      throw new Error("录音分段不完整")
    }
    return { part, end, total }
  }

  const first = await segment(0, firstSegmentEnd)
  if (first.end + 1 === first.total) return first.part
  const rest = await segment(first.end + 1, first.total - 1)
  if (rest.total !== first.total || rest.part.type !== first.part.type) {
    throw new Error("录音在读取期间变化")
  }
  return new Blob([first.part, rest.part], { type: first.part.type })
}

function releaseAudio(element: HTMLAudioElement | null, url: string) {
  if (element) {
    element.pause()
    element.removeAttribute("src")
    element.load()
  }
  URL.revokeObjectURL(url)
}

export function StaffDelegationAudio({ src, label }: { src: string; label: string }) {
  const request = useRef<AbortController | null>(null)
  const objectUrl = useRef("")
  const player = useRef<HTMLAudioElement>(null)
  const [url, setUrl] = useState("")
  const [state, setState] = useState<"idle" | "loading" | "failed">("idle")

  useLayoutEffect(() => {
    const element = player.current
    return () => {
      request.current?.abort()
      request.current = null
      if (objectUrl.current) {
        const previous = objectUrl.current
        objectUrl.current = ""
        releaseAudio(element, previous)
      }
    }
  }, [])

  useEffect(() => {
    if (url) void player.current?.play().catch(() => {
      // Some mobile browsers require another tap on the visible native control.
    })
  }, [url])

  async function listen() {
    if (request.current) return
    const { revision } = getSession("boss")
    const store = getStoreSlug()
    const controller = new AbortController()
    const { signal } = controller
    request.current = controller
    setState("loading")
    const currentToken = () => {
      signal.throwIfAborted()
      const current = getSession("boss")
      if (getStoreSlug() !== store || current.revision !== revision || !current.token) throw sessionChangedError()
      return current.token
    }

    try {
      let blob: Blob
      try {
        blob = await readRecording(src, signal, currentToken)
      } catch (error) {
        if (!(error instanceof ApiError) || error.status !== 404) throw error
        currentToken()
        const ticket = privateMediaTicket(mediaPath(src))
        const renewed = await api.post<{ url: string }>("/media/renew/", { ticket }, { signal })
        blob = await readRecording(renewed.url, signal, currentToken)
      }
      currentToken()
      objectUrl.current = URL.createObjectURL(blob)
      setUrl(objectUrl.current)
      setState("idle")
    } catch {
      if (!signal.aborted && getStoreSlug() === store && getSession("boss").revision === revision) setState("failed")
    } finally {
      controller.abort()
      if (request.current === controller) request.current = null
    }
  }

  return <div>
    {!url && <Button type="button" variant="outline" className="min-h-11" aria-label={label} disabled={state === "loading"}
      onClick={() => void listen()}>
      {state === "loading" ? "正在加载录音" : state === "failed" ? "重新加载" : "试听"}
    </Button>}
    {state === "failed" && <p role="alert">录音暂时无法播放。</p>}
    <audio ref={player} hidden={!url} controls preload="none" className="max-w-full" src={url || undefined}
      aria-label={label} onError={() => {
        if (!objectUrl.current) return
        const previous = objectUrl.current
        objectUrl.current = ""
        releaseAudio(player.current, previous)
        setUrl("")
        setState("failed")
      }} />
  </div>
}
