import { privateMediaTicket } from "@pilot/shared"
import { useRef, useState, type ReactNode } from "react"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@pilot/shared/ui"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { adminClient } from "@/api/request"

export default function PrivateImage({
  urls,
  label = "查看凭证",
  previewSkeleton,
}: {
  urls: Array<string | null | undefined>
  label?: string
  previewSkeleton?: ReactNode
}) {
  const sources = urls.filter(Boolean) as string[]
  const key = sources.join("|")
  // 状态跟着来源走：记录「这份状态属于哪个来源」，来源一变就直接回落到初始值，
  // 不再用 effect 里 setState 去追赶 props（那会多渲染一轮，也容易和异步回调抢写）。
  const [current, setCurrent] = useState({ key, urls: sources })
  const [selected, setSelected] = useState<{ key: string; index: number | null }>({ key, index: null })
  const [failed, setFailed] = useState<{ key: string; items: Record<number, boolean> }>({ key, items: {} })
  const [loaded, setLoaded] = useState<{ key: string; items: Record<number, boolean> }>({ key, items: {} })
  const renewed = useRef<{ key: string; indexes: Set<number> }>({ key, indexes: new Set<number>() })
  const currentUrls = current.key === key ? current.urls : sources
  const selectedIndex = selected.key === key ? selected.index : null
  const failedItems = failed.key === key ? failed.items : {}
  const loadedItems = loaded.key === key ? loaded.items : {}
  async function renew(index: number) {
    if (renewed.current.key !== key) renewed.current = { key, indexes: new Set<number>() }
    if (renewed.current.indexes.has(index)) {
      setFailed(old => ({ key, items: { ...old.items, [index]: true } }))
      return
    }
    renewed.current.indexes.add(index)
    const ticket = privateMediaTicket(sources[index] || "")
    if (!ticket) {
      setFailed(old => ({ key, items: { ...old.items, [index]: true } }))
      return
    }
    try {
      const response = await adminClient.request<{ url: string }>(
        "/media/renew/",
        { method: "POST", data: { ticket } }
      )
      setCurrent(old => ({
        key,
        urls: old.key === key ? old.urls.map((url, i) => (i === index ? response.url : url)) : sources.flatMap((url, i) => (i === index ? [response.url] : [url])),
      }))
    } catch {
      setFailed(old => ({ key, items: { ...old.items, [index]: true } }))
    }
  }
  if (!sources.length)
    return <span className="text-xs text-muted-foreground">未提供凭证</span>
  return (
    <>
      <div className="flex flex-wrap gap-2">
        {currentUrls.map((url, index) => (
          <button
            key={index}
            type="button"
            className="relative flex min-h-20 w-24 items-center justify-center overflow-hidden rounded-lg border bg-muted text-xs"
            onClick={() => setSelected({ key, index })}
            aria-label={`${label} ${index + 1}`}
          >
            {failedItems[index] ? (
              "图片加载失败，重试"
            ) : (
              <>
              {!loadedItems[index] && <Skeleton className="absolute inset-0 h-20 w-full" aria-label="正在读取凭证图片" />}
              <img
                src={url}
                alt={`${label} ${index + 1}`}
                width={96}
                height={80}
                className="h-20 w-full object-cover"
                onLoad={() => setLoaded(old => ({ key, items: { ...old.items, [index]: true } }))}
                onError={() => void renew(index)}
              />
              </>
            )}
          </button>
        ))}
      </div>
      <Dialog
        open={selectedIndex !== null}
        onOpenChange={(value) => {
          if (!value) setSelected({ key, index: null })
        }}
      >
        <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-4xl">
          <DialogHeader>
            <DialogTitle>{label}</DialogTitle>
            <DialogDescription>
              {selectedIndex === null ? "" : `${selectedIndex + 1} / ${currentUrls.length}`}
            </DialogDescription>
          </DialogHeader>
          {selectedIndex !== null &&
            (failedItems[selectedIndex] ? (
              <div className="space-y-3 py-12 text-center">
                <p>图片暂时无法查看</p>
                <Button
                  variant="outline"
                  onClick={() => {
                    if (renewed.current.key === key) renewed.current.indexes.delete(selectedIndex)
                    setFailed(old => ({ key, items: { ...old.items, [selectedIndex]: false } }))
                    void renew(selectedIndex)
                  }}
                >
                  重试图片
                </Button>
              </div>
            ) : (
              <>
              {previewSkeleton && !loadedItems[selectedIndex] && previewSkeleton}
              <img
                src={currentUrls[selectedIndex]}
                alt={label}
                width={960}
                height={640}
                className={previewSkeleton && !loadedItems[selectedIndex] ? "hidden" : "mx-auto max-h-[68vh] object-contain"}
                onLoad={() => setLoaded(old => ({ key, items: { ...old.items, [selectedIndex]: true } }))}
                onError={() => void renew(selectedIndex)}
              />
              </>
            ))}
          <DialogFooter style={{ justifyContent: "space-between" }}>
            <Button
              variant="outline"
              disabled={selectedIndex === null || selectedIndex === 0}
              onClick={() =>
                setSelected(old => ({ key, index: Math.max(0, (old.index ?? 0) - 1) }))
              }
            >
              上一张
            </Button>
            <Button
              variant="outline"
              disabled={selectedIndex === null || selectedIndex >= currentUrls.length - 1}
              onClick={() =>
                setSelected(old => ({ key, index: Math.min(currentUrls.length - 1, (old.index ?? 0) + 1) }))
              }
            >
              下一张
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  )
}
