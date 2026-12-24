import { useState } from "react"
import { useSearchParams } from "react-router"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { AdminFilters } from "@/components/AdminFilters"
import { Label } from "@pilot/shared/ui"
import {
  DataPageState,
  DataTable,
  Feedback,
  Field,
  MutationDialog,
  Pagination,
  RefreshButton,
  Status,
  useList,
  useLiveReload,
  type Row,
  type FormField,
} from "@/components/business"
import { request } from "@/api/request"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"
import { SupportHeader } from "./SupportHeader"

export function EvaluationsPage() {
  const [params] = useSearchParams()
  // 筛选草稿和生效条件都跟着地址栏参数走：参数没变保留用户改动，参数变了自动回落为新的地址栏条件。
  const paramsKey = params.toString()
  const [formState, setFormState] = useState<{ key: string; draft: Row; query: Row } | null>(null)
  const fromParams = {
    keyword: "",
    only_unreplied: "",
    score: "",
    ...Object.fromEntries(params.entries()),
  } as Row
  const activeForm = formState && formState.key === paramsKey ? formState : null
  const draft = activeForm ? activeForm.draft : fromParams
  const setDraft = (update: Row | ((old: Row) => Row)) =>
    setFormState(() => ({ key: paramsKey, draft: typeof update === "function" ? update(draft) : update, query: activeForm ? activeForm.query : draft }))
  const setQuery = (next: Row) =>
    setFormState({ key: paramsKey, draft: activeForm ? activeForm.draft : draft, query: next })
  const query = activeForm ? activeForm.query : draft
  const list = useList("evaluations", query)
  const [operation, setOperation] = useState<{
    kind: "reply" | "delete"
    row: Row
  } | null>(null)
  const [content, setContent] = useState("")
  const [blocked, setBlocked] = useState(false)
  const auth = useAdminAuth()
  useLiveReload(list.reload)
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="evaluations"
    >
      {
        <div className="space-y-4">
          <SupportHeader
            title="订单评价"
            description="查看综合与技术、态度、沟通评分。回复和作废均核对当前版本。"
          >
            <RefreshButton loading={list.loading} reload={list.reload} />
          </SupportHeader>
          <Feedback message={list.error} retry={list.reload} />
          <DataTable snapshotAvailable={!!list.data}
            toolbar={
              <form
                onSubmit={(event) => {
                  event.preventDefault()
                  setQuery({ ...draft })
                }}
              >
                <AdminFilters activeCount={["order_no", "customer_username", "customer_nickname", "provider_username", "provider_nickname", "exclude_direct_test"].filter((key) => !!draft[key]).length} primary={<>
                <div className="w-80 space-y-2">
                  <Label htmlFor="evaluation-keyword">订单 / 老板 / 陪玩</Label>
                  <Input
                    id="evaluation-keyword"
                    value={draft.keyword ?? ""}
                    onChange={(event) =>
                      setDraft({ ...draft, keyword: event.target.value })
                    }
                  />
                </div>
                <Field
                  field={{
                    key: "evaluation-score",
                    label: "综合评分",
                    type: "select",
                    options: [1, 2, 3, 4, 5].map((score) => [score, `${score} 星`]),
                  }}
                  value={draft.score}
                  onChange={(value) => setDraft({ ...draft, score: value })}
                />
                <Field
                  field={{
                    key: "evaluation-reply",
                    label: "回复状态",
                    type: "select",
                    options: [["1", "仅未回复"]],
                  }}
                  value={draft.only_unreplied}
                  onChange={(value) =>
                    setDraft({ ...draft, only_unreplied: value })
                  }
                />
                </>} actions={<Button size="sm">查询</Button>}>
                  {[
                    { key: "order_no", label: "订单号" },
                    { key: "customer_username", label: "老板账号" },
                    { key: "customer_nickname", label: "老板昵称" },
                    { key: "provider_username", label: "陪玩账号" },
                    { key: "provider_nickname", label: "陪玩昵称" },
                    {
                      key: "exclude_direct_test",
                      label: "测试单范围",
                      type: "select",
                      options: [["1", "排除直接支付测试单"]],
                    },
                  ].map((field) => <Field key={field.key} field={field as FormField} value={draft[field.key]} onChange={(value) => setDraft((old) => ({ ...old, [field.key]: value }))} />)}
                </AdminFilters>
              </form>
            }
            rows={list.rows}
            error={list.error}
            retry={list.reload}
            loading={list.loading}
            columns={[
              {
                key: "order_no",
                label: "订单 / 服务",
                render: (row) => (
                  <>
                    <p>{row.order_no}</p>
                    <p className="text-xs text-muted-foreground">
                      {row.service_name}
                    </p>
                  </>
                ),
              },
              { key: "customer_name", label: "老板" },
              { key: "provider_name", label: "陪玩" },
              {
                key: "score",
                label: "评分",
                render: (row) => (
                  <>
                    <p>综合 {row.score} / 5</p>
                    <p className="text-xs text-muted-foreground">
                      技术 {row.skill_score} · 态度 {row.attitude_score} · 沟通{" "}
                      {row.communication_score}
                    </p>
                    {row.low_rating_aftersale_state && <p className="text-xs text-muted-foreground">
                      <Status value={row.low_rating_aftersale_state} label={({ OPENED: "低星：已创建售后", ATTACHED: "低星：已关联售后", CLOSED: "低星：售后已结案",
                          EXPIRED: "低星：售后期已结束", INELIGIBLE: "低星：订单不可发起售后" } as Record<string, string>)[row.low_rating_aftersale_state] || "低星待核对"} tone={row.low_rating_aftersale_state === "CLOSED" ? "muted" : undefined} />
                    </p>}
                    {row.voided_at && <p className="text-xs text-muted-foreground"><Status value="VOIDED" label="已作废" tone="muted" /> {row.void_reason}</p>}
                  </>
                ),
              },
              {
                key: "content",
                label: "评价 / 回复",
                render: (row) => (
                  <div className="max-w-lg space-y-2">
                    <p className="whitespace-pre-wrap">
                      {row.content || "未填写文字"}
                    </p>
                    {row.reply_content && (
                      <div className="rounded-md bg-muted p-2 text-xs leading-5">
                        <p>{row.reply_content}</p>
                        <p className="mt-1 text-muted-foreground">
                          {row.reply_author} · {formatDateTime(row.replied_at)}
                        </p>
                      </div>
                    )}
                  </div>
                ),
              },
              {
                key: "created_at",
                label: "评价时间",
                render: (row) => formatDateTime(row.created_at),
              },
              {
                key: "actions",
                label: "操作",
                render: (row) => (
                  <div className="flex gap-1">
                    {auth.hasPerm("evaluation:reply") && !row.voided_at && (
                      <Button
                        actionTone="edit"
                        variant="outline"
                        size="sm"
                        onClick={() => {
                          setOperation({ kind: "reply", row })
                          setContent(row.reply_content || "")
                          setBlocked(false)
                        }}
                      >
                        回复
                      </Button>
                    )}
                    {auth.hasPerm("evaluation:delete") && row.void_supported === true && !row.voided_at && (
                      <Button
                        actionTone="reject"
                        variant="ghost"
                        size="sm"
                        onClick={() => {
                          setOperation({ kind: "delete", row })
                          setContent("")
                          setBlocked(false)
                        }}
                      >
                        作废
                      </Button>
                    )}
                  </div>
                ),
              },
            ]}
          />
          <Pagination snapshotAvailable={!!list.data}
            page={list.page}
            total={list.total}
            loading={list.loading}
            onChange={list.setPage}
            pageSize={list.pageSize}
            onPageSizeChange={list.setPageSize}
          />
          {operation && (
            <MutationDialog
              title={operation.kind === "reply" ? "回复评价" : "作废评价"}
              description={`${operation.row.order_no} · ${operation.row.customer_name} → ${operation.row.provider_name} · 综合 ${operation.row.score} 星`}
              onClose={() => setOperation(null)}
              disabled={
                blocked || (operation.kind === "reply" ? !content.trim() : content.trim().length < 2)
              }
              onSubmit={async () => {
                try {
                  await request({
                    url: `/evaluations/${operation.row.id}/${operation.kind === "reply" ? "reply/" : ""}`,
                    method: operation.kind === "reply" ? "POST" : "DELETE",
                    data: {
                      reply_version: operation.row.reply_version,
                      ...(operation.kind === "reply"
                        ? { reply_content: content.trim() }
                        : { void_reason: content.trim() }),
                    },
                  })
                  toast.success(
                    operation.kind === "reply" ? "回复已保存" : "评价已作废"
                  )
                  void list.reload()
                } catch (cause: any) {
                  if (
                    cause.code === 409 ||
                    !cause.status ||
                    cause.status >= 500
                  )
                    setBlocked(true)
                  throw cause
                }
              }}
            >
              <p className="rounded-lg border bg-muted/40 p-4 text-sm leading-6">
                {operation.row.content || "未填写评价文字"}
              </p>
              {operation.kind === "reply" && (
                <Field
                  field={{
                    key: "evaluation-content",
                    label: "回复内容",
                    type: "textarea",
                    required: true,
                  }}
                  value={content}
                  onChange={setContent}
                />
              )}
              {operation.kind === "delete" && (
                <Field field={{ key: "evaluation-void-reason", label: "作废原因", type: "textarea", required: true }}
                  value={content} onChange={setContent} />
              )}
              {blocked && (
                <Feedback message="评价版本或处理结果已变化。请返回列表刷新，核对最新评价与回复后继续。" />
              )}
            </MutationDialog>
          )}
        </div>
      }
    </DataPageState>
  )
}
