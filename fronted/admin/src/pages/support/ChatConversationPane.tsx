import type { RefObject, UIEventHandler } from "react"
import { Link } from "react-router"
import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import {
  ExternalLink,
  Headset,
  ImagePlus,
  LoaderCircle,
  MessageCircleMore,
  RefreshCw,
  Send,
} from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { Avatar, AvatarFallback, AvatarImage } from "@pilot/shared/ui"
import { Feedback, Status, type Row } from "@/components/business"
import PrivateImage from "@/components/PrivateImage"
import ConsultationAddonCase from "@/components/ConsultationAddonCase"
import { formatDateTime } from "@/lib/format"

export type PendingChatMessage = {
  id: string
  content: string
  file: File | null
}

export function ChatConversationPane({
  sessionId,
  sessionInfo,
  selectedSession,
  mayManage,
  canReply,
  canViewOrder,
  canEditSupport,
  canSupervise,
  profileId,
  authRevision,
  assignmentBusy,
  receivers,
  target,
  onTargetChange,
  onChangeAssignment,
  onChooseReceiver,
  loading,
  error,
  onReload,
  messages,
  hasOlder,
  historyBrowsing,
  viewportRef,
  bottomRef,
  onViewportScroll,
  onBackToLatest,
  pending,
  sending,
  draft,
  file,
  listError,
  onDraftChange,
  onFileChange,
  onSend,
  onCheckPending,
  onOpenAbandon,
}: {
  sessionId: number | null
  sessionInfo: Row | null
  selectedSession: Row | undefined
  mayManage: boolean
  canReply: boolean
  canViewOrder: boolean
  canEditSupport: boolean
  canSupervise: boolean
  profileId: string | number | undefined
  authRevision: number
  assignmentBusy: boolean
  receivers: Row[]
  target: string
  onTargetChange: (value: string) => void
  onChangeAssignment: (action: "claim" | "release" | "transfer") => void
  onChooseReceiver: () => void
  loading: boolean
  error: string
  onReload: (older?: boolean) => void
  messages: Row[]
  hasOlder: boolean
  historyBrowsing: boolean
  viewportRef: RefObject<HTMLDivElement | null>
  bottomRef: RefObject<HTMLDivElement | null>
  onViewportScroll: UIEventHandler<HTMLDivElement>
  onBackToLatest: () => void
  pending: PendingChatMessage | null
  sending: boolean
  draft: string
  file: File | null
  listError: string
  onDraftChange: (value: string) => void
  onFileChange: (file: File | null) => void
  onSend: () => void
  onCheckPending: () => void
  onOpenAbandon: () => void
}) {
  return (
    <section className="relative flex min-h-0 min-w-0 flex-col bg-muted/15">
      {sessionId ? (
        <>
          <header className="flex min-h-[73px] shrink-0 flex-wrap items-center gap-3 border-b bg-card px-4 py-3">
            <Avatar className="size-10 border">
              <AvatarImage src={selectedSession?.user_avatar || undefined} />
              <AvatarFallback className="bg-primary/10 text-sm font-semibold text-primary">
                {String(selectedSession?.user_name || "客").slice(0, 1)}
              </AvatarFallback>
            </Avatar>
            <div className="min-w-0 flex-1">
              <h2 className="truncate text-sm font-semibold">
                {selectedSession?.user_name || `会话 #${sessionId}`}
              </h2>
              <p className="mt-1 text-xs text-muted-foreground">
                {selectedSession?.user_role_display || "站内咨询"} ·{" "}
                {selectedSession?.claimed_by ? `接待：${selectedSession.claimed_by_name}` : "待领取"}
              </p>
            </div>
            {sessionInfo && !sessionInfo.claimed_by && canReply && (
              <Button size="sm" disabled={assignmentBusy} onClick={() => onChangeAssignment("claim")}>
                领取会话
              </Button>
            )}
            {mayManage && sessionInfo?.claimed_by && (
              <Button size="sm" variant="outline" disabled={assignmentBusy} onClick={() => onChangeAssignment("release")}>
                交还
              </Button>
            )}
            {mayManage && (
              <Button size="sm" variant="outline" disabled={assignmentBusy} onClick={onChooseReceiver}>
                转交／分配
              </Button>
            )}
            <Button size="sm" variant="outline" onClick={() => onReload()} disabled={loading}>
              <RefreshCw className={"size-4 " + (loading ? "animate-spin" : "")} />
              重新读取
            </Button>
          </header>
          {!!receivers.length && (
            <div className="flex items-center gap-2 border-b p-3">
              <select
                autoComplete="off"
                name="选择接待客服"
                aria-label="选择接待客服"
                className="h-9 rounded border bg-background px-2 text-sm"
                value={target}
                onChange={(event) => onTargetChange(event.target.value)}
              >
                <option value="">选择接待客服</option>
                {receivers.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.name}
                  </option>
                ))}
              </select>
              <Button size="sm" disabled={!target || assignmentBusy} onClick={() => onChangeAssignment("transfer")}>
                确认分配
              </Button>
            </div>
          )}
          <Feedback message={error} retry={() => onReload()} />
          {sessionInfo && !sessionInfo.can_read && (
            <p className="p-5 text-sm text-muted-foreground">
              {sessionInfo.claimed_by
                ? "该会话由其他客服接待，聊天内容仅接待人和主管可查看。"
                : "请先领取会话，再查看和回复。"}
            </p>
          )}
          <div
            ref={viewportRef}
            onScroll={onViewportScroll}
            className={`min-h-0 flex-1 overflow-y-auto ${loading && !messages.length ? "" : "space-y-5 p-5"}`}
          >
            {hasOlder && (
              <div className="text-center">
                <Button
                  size="sm"
                  variant="outline"
                  disabled={loading}
                  onClick={() => onReload(true)}
                >
                  {loading ? "正在读取…" : "读取更早消息"}
                </Button>
              </div>
            )}
            {loading && !messages.length && (
              <AdminPageSkeleton page="chat-messages" />
            )}
            {messages.map((message) => (
              <div
                key={message.id}
                className={`flex gap-2 ${message.is_from_support ? "flex-row-reverse" : ""}`}
              >
                <span
                  className={`grid size-8 shrink-0 place-items-center rounded-full border text-[11px] font-semibold ${message.is_from_support ? "bg-primary text-primary-foreground" : "bg-card"}`}
                >
                  {message.is_from_support ? (
                    <Headset className="size-4" />
                  ) : (
                    String(message.sender_name || "客").slice(0, 1)
                  )}
                </span>
                <div className="max-w-[75%] space-y-1">
                  <p className="text-xs text-muted-foreground">
                    {message.sender_name ||
                      (message.is_from_support ? "客服" : "咨询人")}{" "}
                    · {formatDateTime(message.created_at)}
                  </p>
                  {message.content && (
                    <p
                      className={`rounded-xl border px-3 py-2 text-sm leading-6 break-words whitespace-pre-wrap shadow-sm ${message.is_from_support ? "rounded-tr-sm border-primary/20 bg-primary text-primary-foreground" : "rounded-tl-sm bg-card"}`}
                    >
                      {String(message.content)
                        .split(/(\bORD[0-9A-F]{20}\b)/gi)
                        .map((part, index) =>
                          /^ORD[0-9A-F]{20}$/i.test(part) &&
                          canViewOrder ? (
                            <Link
                              key={index}
                              to={`/orders?order_no_exact=${part.toUpperCase()}`}
                              className="inline-flex items-center gap-1 underline decoration-current/40 underline-offset-2"
                            >
                              {part}
                              <ExternalLink className="size-3" />
                            </Link>
                          ) : (
                            part
                          )
                        )}
                    </p>
                  )}
                  {message.order_card && (message.order_card.available ? (
                    <Link
                      to={`/orders?order_no_exact=${encodeURIComponent(message.order_card.order_no)}`}
                      className="block rounded-lg border bg-card p-2 text-sm underline"
                    >
                      订单 {message.order_card.order_no} · {message.order_card.service_name}
                      <br />
                      发送时：<Status value={message.order_card.status} label={message.order_card.status_display} /> · 查看订单和售后
                    </Link>
                  ) : (
                    <p className="rounded-lg border p-2 text-xs">关联订单当前不可查看</p>
                  ))}
                  {sessionInfo?.id === sessionId &&
                    sessionInfo?.can_read === true &&
                    Number.isSafeInteger(sessionInfo.claimed_by) &&
                    sessionInfo.claimed_by > 0 &&
                    (sessionInfo.claimed_by === profileId || canSupervise) &&
                    message.is_from_support === false &&
                    message.order_card?.available === true &&
                    canViewOrder &&
                    canEditSupport && (
                      <ConsultationAddonCase
                        key={`${authRevision}:${sessionId}:${message.id}`}
                        sessionId={sessionId}
                        messageId={message.id}
                        orderId={message.order_card.id}
                      />
                    )}
                  {message.image_url && (
                    <PrivateImage
                      label="聊天图片"
                      urls={[message.image_url]}
                    />
                  )}
                </div>
              </div>
            ))}
            <div ref={bottomRef} />
          </div>
          {historyBrowsing && (
            <div className="flex justify-center pb-3">
              <Button
                size="sm"
                variant="secondary"
                onClick={onBackToLatest}
              >
                回到最新消息
              </Button>
            </div>
          )}
          {sessionInfo?.can_read && (
            <footer className="space-y-3 border-t bg-card p-4">
              {pending && (
                <div className="flex items-center justify-between gap-3 rounded-lg border bg-muted/40 p-3 text-xs">
                  <span>
                    {pending.id
                      ? "发送结果待核对，草稿已保留。"
                      : "本地记录缺少发送编号，请先查看当前消息再解除限制。"}
                  </span>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={onCheckPending}
                    disabled={sending || !pending.id}
                  >
                    核对发送状态
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={sending}
                    onClick={onOpenAbandon}
                  >
                    放弃本地核对
                  </Button>
                </div>
              )}
              <Textarea
                aria-label="客服回复内容"
                placeholder="输入回复内容，例如已为您核实…"
                value={draft}
                disabled={
                  !canReply ||
                  !!listError ||
                  sending ||
                  !!pending
                }
                maxLength={1000}
                onChange={(event) => onDraftChange(event.target.value)}
              />
              <div className="flex flex-wrap items-center justify-between gap-3">
                <label className={"inline-flex min-h-9 cursor-pointer items-center gap-2 rounded-lg border px-3 text-sm transition-colors hover:bg-accent " + (!canReply || !!listError || sending || !!pending ? "pointer-events-none opacity-50" : "")}>
                  <ImagePlus className="size-4" />
                  附加图片
                  <Input
                    aria-label="附加聊天图片"
                    className="sr-only"
                    type="file"
                    accept="image/*"
                    disabled={
                      !canReply ||
                      !!listError ||
                      sending ||
                      !!pending
                    }
                    onChange={(event) =>
                      onFileChange(event.target.files?.[0] || null)
                    }
                  />
                </label>
                {file && (
                  <span className="max-w-64 truncate text-xs text-muted-foreground" title={file.name}>
                    {file.name}
                  </span>
                )}
                <Button
                  aria-busy={sending}
                  onClick={onSend}
                  disabled={
                    !canReply ||
                    !!listError ||
                    sending ||
                    !!pending ||
                    (!draft.trim() && !file)
                  }
                >
                  {sending ? <LoaderCircle className="size-4 animate-spin" /> : <Send className="size-4" />}
                  {sending ? "正在发送" : "发送回复"}
                </Button>
              </div>
            </footer>
          )}
        </>
      ) : (
        <div className="grid flex-1 place-items-center p-8 text-center">
          <div>
            <MessageCircleMore className="mx-auto size-9 text-muted-foreground" />
            <h2 className="mt-4 text-base font-semibold">选择一条会话开始接待</h2>
            <p className="mt-2 text-xs text-muted-foreground">当前会话的草稿会单独保留</p>
          </div>
        </div>
      )}
    </section>
  )
}
