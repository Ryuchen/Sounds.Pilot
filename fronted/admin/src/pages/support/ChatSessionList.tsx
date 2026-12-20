import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import { MessageCircleMore, Search, X } from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Avatar, AvatarFallback, AvatarImage, Label } from "@pilot/shared/ui"
import { Feedback, type Row } from "@/components/business"
import { formatDateTime } from "@/lib/format"

export function ChatSessionList({
  keyword,
  onKeywordChange,
  unreadOnly,
  onToggleUnreadOnly,
  sessionId,
  onSelectSession,
  rows,
  loading,
  hasData,
  error,
  reload,
  page,
  total,
  onPageChange,
}: {
  keyword: string
  onKeywordChange: (value: string) => void
  unreadOnly: boolean
  onToggleUnreadOnly: () => void
  sessionId: number | null
  onSelectSession: (id: number) => void
  rows: Row[]
  loading: boolean
  hasData: boolean
  error: string
  reload: () => void
  page: number
  total: number
  onPageChange: (page: number) => void
}) {
  return (
    <section className="flex min-h-0 flex-col border-r">
      <div className="space-y-3 border-b p-4">
        <div>
          <h2 className="text-sm font-semibold">站内会话</h2>
          <p className="mt-1 text-[11px] text-muted-foreground">
            按最后消息时间倒序
          </p>
        </div>
        <div className="space-y-2">
          <Label htmlFor="chat-session-keyword">搜索会话</Label>
          <div className="admin-chat-search relative">
            <Search className="absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              id="chat-session-keyword"
              data-search-input
              className="h-10 pl-9 pr-9"
              placeholder="输入昵称、账号或手机号…"
              value={keyword}
              onChange={(event) => onKeywordChange(event.target.value)}
            />
            {keyword && (
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="absolute top-1 right-1 size-8"
                onClick={() => onKeywordChange("")}
                aria-label="清除会话搜索"
              >
                <X className="size-3.5" />
              </Button>
            )}
          </div>
        </div>
        <Button
          type="button"
          variant={unreadOnly ? "secondary" : "outline"}
          size="sm"
          className="h-9 w-full justify-start"
          aria-pressed={unreadOnly}
          onClick={onToggleUnreadOnly}
        >
          <MessageCircleMore className="size-4" />
          仅看未读会话
        </Button>
      </div>
      <Feedback message={error} retry={reload} />
      <div
        className={`min-h-0 flex-1 overflow-y-auto ${loading && !hasData ? "" : "space-y-1 p-2"}`}
      >
        {loading && !hasData && (
          <AdminPageSkeleton page="chat-sessions" />
        )}
        {!loading && !error && !rows.length && (
          <div className="p-6 text-center">
            <h3 className="text-sm font-semibold">没有匹配的会话</h3>
            <p className="mt-2 text-xs text-muted-foreground">
              调整搜索条件后重试。
            </p>
            <Button
              className="mt-4"
              size="sm"
              variant="outline"
              onClick={() => onKeywordChange("")}
            >
              清除搜索
            </Button>
          </div>
        )}
        {rows.map((row) => (
          <button
            key={row.id}
            className={`relative flex min-h-[82px] w-full flex-col justify-center gap-1 rounded-lg border border-transparent p-3 pl-16 text-left transition-colors hover:bg-accent/60 active:bg-accent ${sessionId === row.id ? "border-primary/20 bg-accent text-accent-foreground" : ""}`}
            onClick={() => onSelectSession(row.id)}
          >
            <Avatar className="absolute top-3 left-3 size-10 border">
              <AvatarImage src={row.user_avatar || undefined} />
              <AvatarFallback className="bg-primary/10 text-xs font-semibold text-primary">
                {String(
                  row.user_name || row.nickname || row.username || "客"
                ).slice(0, 1)}
              </AvatarFallback>
            </Avatar>
            <div className="flex items-center justify-between gap-2">
              <strong className="text-sm">
                {row.user_name ||
                  row.nickname ||
                  row.username ||
                  `会话 #${row.id}`}
              </strong>
              {row.unread_support > 0 && (
                <span className="rounded-full bg-primary px-2 text-xs text-primary-foreground">
                  {row.unread_support}
                </span>
              )}
            </div>
            <p className="mt-2 truncate text-xs text-muted-foreground">
              {row.last_message || (row.claimed_by ? `接待中：${row.claimed_by_name}` : "待领取")}
            </p>
            <p className="mt-1 text-xs text-muted-foreground">
              {formatDateTime(row.last_message_at)}
            </p>
          </button>
        ))}
      </div>
      <div className="flex items-center justify-between border-t p-3 text-xs">
        <Button
          size="sm"
          variant="ghost"
          disabled={page <= 1 || loading}
          onClick={() => onPageChange(page - 1)}
        >
          上一页
        </Button>
        <span>{page}</span>
        <Button
          size="sm"
          variant="ghost"
          disabled={page * 20 >= total || loading}
          onClick={() => onPageChange(page + 1)}
        >
          下一页
        </Button>
      </div>
    </section>
  )
}
