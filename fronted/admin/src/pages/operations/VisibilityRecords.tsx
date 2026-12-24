import { useState } from "react"
import { toast } from "sonner"
import { request } from "@/api/request"
import {
  DataPageState,
  Feedback,
  Field,
  FormSection,
  MutationDialog,
  Pagination,
  ReadOnlyNotice,
  RefreshButton,
  Status,
  useList,
  type Row,
} from "@/components/business"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Megaphone } from "@/components/ui/icons"
import { Switch } from "@/components/ui/switch"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"
import { enumLabel } from "@/lib/labels"
import {
  SourceDirectoryCard,
  SourcePageHeader,
  useSourceReviewState,
} from "@/pages/Catalog"

function formatLocalDateTimeInput(value: string | null | undefined): string {
  if (!value) return ""
  const date = new Date(value)
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000)
    .toISOString()
    .slice(0, 16)
}

export function broadcastPublicView(row: Row) {
  if (
    typeof row.is_visible !== "boolean" ||
    (row.is_visible && row.published_at === undefined)
  )
    return { readState: "unread" as const }
  if (!row.is_visible) return { label: "已隐藏", tone: "muted" as const }
  if (!row.published_at) return { label: "未发布", tone: "primary" as const }
  if (row.starts_at && Date.parse(row.starts_at) > Date.now())
    return { label: "待展示", tone: "primary" as const }
  if (row.expires_at && Date.parse(row.expires_at) <= Date.now())
    return { label: "已到期", tone: "warning" as const }
  return { label: "公开中", tone: "success" as const }
}

export function VisibilityRecords({ kind }: { kind: string }) {
  const resource = kind === "feed" ? "broadcasts" : "provider-namings"
  const list = useList(resource)
  const auth = useAdminAuth()
  const review = useSourceReviewState(`/admin/${resource}/`)
  const locked = list.loading || !!list.error || review.locked
  const [editing, setEditing] = useState<Row | null>(null)
  const [form, setForm] = useState<Row>({})

  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton={kind === "feed" ? "broadcast-records" : "provider-namings"}
    >
      <div className="admin-source-page space-y-4" data-resource={resource}>
        <SourcePageHeader
          title={kind === "feed" ? "播报记录" : "陪玩冠名"}
          description="管理运营记录的展示状态。"
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
        </SourcePageHeader>
        <ReadOnlyNotice
          canEdit={auth.hasPerm("engagement:edit")}
          subject={kind === "feed" ? "播报记录" : "陪玩冠名"}
        />
        <Feedback message={list.error} retry={list.reload} />
        <SourceDirectoryCard
          snapshotAvailable={!!list.data}
          retry={list.reload}
          title={kind === "feed" ? "播报记录" : "冠名记录"}
          minWidth={1040}
          rows={list.rows}
          error={list.error}
          loading={list.loading}
          columns={
            kind === "feed"
              ? [
                  {
                    key: "content",
                    label: "动态正文",
                    render: (row) => (
                      <div className="flex items-start gap-3">
                        <span className="grid size-10 shrink-0 place-items-center rounded-xl border bg-primary/5 text-primary">
                          <Megaphone className="size-5" />
                        </span>
                        <div>
                          <p className="max-w-sm text-sm leading-6 break-words whitespace-pre-wrap">
                            {row.content}
                          </p>
                          <p className="mt-1 text-[11px] text-muted-foreground">
                            动态 #{row.id} · 排序 {row.sort_order}
                          </p>
                        </div>
                      </div>
                    ),
                  },
                  {
                    key: "kind",
                    label: "播报事件",
                    render: (row) => (
                      <Badge variant="outline">{enumLabel(row.kind)}</Badge>
                    ),
                  },
                  {
                    key: "created_at",
                    label: "创建 / 发布",
                    className: "whitespace-nowrap",
                    render: (row) => (
                      <div className="text-xs leading-5">
                        <p>{formatDateTime(row.created_at)}</p>
                        <p className="text-muted-foreground">
                          发布 {formatDateTime(row.published_at)}
                        </p>
                      </div>
                    ),
                  },
                  {
                    key: "expires_at",
                    label: "展示窗口",
                    className: "whitespace-nowrap",
                    render: (row) => (
                      <div className="text-xs leading-5">
                        <p>
                          {row.starts_at
                            ? formatDateTime(row.starts_at)
                            : "立即展示"}
                        </p>
                        <p className="text-muted-foreground">
                          至{" "}
                          {row.expires_at
                            ? formatDateTime(row.expires_at)
                            : "长期展示"}
                        </p>
                      </div>
                    ),
                  },
                  {
                    key: "public_status",
                    label: "实际公开状态",
                    align: "center",
                    render: (row) => {
                      const view = broadcastPublicView(row)
                      return <Status {...view} />
                    },
                  },
                  {
                    key: "is_visible",
                    label: "前台显示",
                    align: "center",
                    render: (row) => (
                      <div className="flex items-center justify-center gap-2">
                        <Switch
                          name={`动态 #${row.id}前台显示`}
                          aria-label={`动态 #${row.id}前台显示`}
                          checked={row.is_visible}
                          disabled={!auth.hasPerm("engagement:edit") || locked}
                          onCheckedChange={(value) => {
                            setEditing(row)
                            setForm({
                              is_visible: value,
                              sort_order: row.sort_order,
                              expires_at: formatLocalDateTimeInput(
                                row.expires_at
                              ),
                            })
                          }}
                        />
                        <span className="text-xs text-muted-foreground">
                          {row.is_visible ? "开启" : "关闭"}
                        </span>
                      </div>
                    ),
                  },
                  {
                    key: "actions",
                    label: "操作",
                    align: "right",
                    render: (row) =>
                      auth.hasPerm("engagement:edit") && (
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={locked}
                          onClick={() => {
                            setEditing(row)
                            setForm({
                              is_visible: row.is_visible,
                              sort_order: row.sort_order,
                              expires_at: formatLocalDateTimeInput(
                                row.expires_at
                              ),
                            })
                          }}
                        >
                          编辑展示
                        </Button>
                      ),
                  },
                ]
              : [
                  { key: "provider_name", label: "陪玩" },
                  { key: "sponsor_name", label: "冠名老板" },
                  { key: "title", label: "冠名内容" },
                  {
                    key: "expires_at",
                    label: "到期",
                    render: (row) => formatDateTime(row.expires_at),
                  },
                  {
                    key: "is_visible",
                    label: "展示",
                    render: (row) => (row.is_visible ? "可见" : "隐藏"),
                  },
                  {
                    key: "actions",
                    label: "操作",
                    render: (row) =>
                      auth.hasPerm("engagement:edit") && (
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => {
                            setEditing(row)
                            setForm({
                              title: row.title,
                              is_visible: row.is_visible,
                            })
                          }}
                        >
                          编辑展示
                        </Button>
                      ),
                  },
                ]
          }
        />
        <Pagination
          snapshotAvailable={!!list.data}
          page={list.page}
          total={list.total}
          loading={list.loading}
          onChange={list.setPage}
          pageSize={list.pageSize}
          onPageSizeChange={list.setPageSize}
        />
        {editing && (
          <MutationDialog
            confirmDiscard
            dirty={
              kind === "feed"
                ? form.is_visible !== editing.is_visible ||
                  String(form.sort_order) !== String(editing.sort_order) ||
                  (form.expires_at || "") !==
                    formatLocalDateTimeInput(editing.expires_at)
                : form.title !== editing.title ||
                  form.is_visible !== editing.is_visible
            }
            contentClassName="sm:max-w-5xl"
            readOnly={locked}
            title="编辑展示记录"
            description={editing.content || editing.title}
            onClose={() => setEditing(null)}
            onSubmit={async () => {
              await request({
                url: `/${resource}/${editing.id}/`,
                method: "PATCH",
                data: {
                  ...form,
                  ...(kind === "feed"
                    ? {
                        expires_at: form.expires_at
                          ? new Date(form.expires_at).toISOString()
                          : null,
                      }
                    : {}),
                },
              })
              toast.success("展示记录已更新")
              void list.reload()
            }}
          >
            <div className="grid items-start gap-6 lg:grid-cols-[minmax(0,1fr)_310px]">
              <div className="space-y-5">
                {kind === "feed" && (
                  <FormSection title="业务事件快照" className="bg-muted/25">
                    <Status value={editing.kind} />
                    <p className="mt-3 text-sm leading-6 font-medium break-words whitespace-pre-wrap">
                      {editing.content}
                    </p>
                    <dl className="mt-4 grid grid-cols-2 gap-3 text-xs">
                      <div>
                        <dt className="text-muted-foreground">发布时间</dt>
                        <dd className="mt-2">
                          {formatDateTime(editing.published_at)}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-muted-foreground">开始展示</dt>
                        <dd className="mt-2">
                          {formatDateTime(editing.starts_at)}
                        </dd>
                      </div>
                    </dl>
                  </FormSection>
                )}
                <FormSection title="公开展示设置">
                  {kind === "namings" ? (
                    <Field
                      field={{ key: "naming-title", label: "冠名内容" }}
                      value={form.title}
                      onChange={(value) =>
                        setForm((old) => ({ ...old, title: value }))
                      }
                    />
                  ) : (
                    <>
                      <Field
                        field={{
                          key: "broadcast-order",
                          label: "排序",
                          type: "number",
                        }}
                        value={form.sort_order}
                        onChange={(value) =>
                          setForm((old) => ({ ...old, sort_order: value }))
                        }
                      />
                      <Field
                        field={{
                          key: "broadcast-expires",
                          label: "展示截止",
                          type: "datetime-local",
                        }}
                        value={form.expires_at}
                        onChange={(value) =>
                          setForm((old) => ({ ...old, expires_at: value }))
                        }
                      />
                    </>
                  )}
                  <label className="flex min-h-14 items-center justify-between gap-3 rounded-lg border p-3">
                    <span className="text-sm font-medium">前台显示</span>
                    <Switch
                      name="前台显示"
                      aria-label="前台显示"
                      checked={form.is_visible}
                      onCheckedChange={(value) =>
                        setForm((old) => ({ ...old, is_visible: value }))
                      }
                    />
                  </label>
                </FormSection>
              </div>
              <aside className="space-y-3">
                <p className="text-xs font-medium text-muted-foreground">
                  俱乐部动态预览
                </p>
                <div className="overflow-hidden rounded-xl border bg-card shadow-sm">
                  <header className="border-b bg-[#10285b] p-5 text-white">
                    <p className="text-[11px] text-blue-100/80">俱乐部动态</p>
                    <h3 className="mt-4 text-xl font-semibold">
                      {editing.title || enumLabel(editing.kind) || "陪玩冠名"}
                    </h3>
                  </header>
                  <div className="space-y-4 p-4">
                    <p className="text-sm leading-6 break-words whitespace-pre-wrap">
                      {editing.content || form.title}
                    </p>
                    {kind === "feed" ? (
                      <Status
                        {...broadcastPublicView({ ...editing, ...form })}
                      />
                    ) : (
                      <Status
                        tone={form.is_visible ? "success" : "muted"}
                        label={form.is_visible ? "显示已开启" : "显示已关闭"}
                        readState={
                          typeof form.is_visible === "boolean"
                            ? undefined
                            : "unread"
                        }
                      />
                    )}
                    <p className="border-t pt-3 text-[11px] text-muted-foreground">
                      截止 {formatDateTime(form.expires_at || editing.expires_at)}
                    </p>
                  </div>
                </div>
              </aside>
            </div>
          </MutationDialog>
        )}
      </div>
    </DataPageState>
  )
}
