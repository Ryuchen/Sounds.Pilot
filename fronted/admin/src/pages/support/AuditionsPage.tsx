import { useState } from "react"
import {
  ClipboardCheck,
  Headset,
  Link2,
  Search,
} from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { AdminFilters } from "@/components/AdminFilters"
import { Label } from "@pilot/shared/ui"
import {
  DataPageState,
  DataTable,
  Feedback,
  Field,
  OptionPicker,
  Pagination,
  ReadOnlyNotice,
  RefreshButton,
  useList,
  type Row,
} from "@/components/business"
import { useAdminAuth } from "@/lib/auth"
import { buildLinkColumns, buildSignupColumns } from "./AuditionColumns"
import { AuditionAction, AuditionEditor } from "./AuditionDialogs"
import { SupportHeader } from "./SupportHeader"

export function AuditionsPage({ signups = false }: { signups?: boolean }) {
  const auth = useAdminAuth()
  const [keyword, setKeyword] = useState("")
  const [query, setQuery] = useState<Row>({
    keyword: "",
    status: "",
    is_active: "",
    link: "",
  })
  const list = useList(signups ? "audition-signups" : "audition-links", query)
  const [editing, setEditing] = useState<Row | null>(null)
  const [operation, setOperation] = useState<{ kind: string; row: Row } | null>(
    null
  )
  const locked = list.loading || !!list.error
  const clearFilters = () => {
    setKeyword("")
    setQuery({ keyword: "", status: "", is_active: "", link: "" })
  }
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton={signups ? "audition-signups" : "audition-links"}
    >
      <div className="space-y-4">
        <SupportHeader
          tone="feature"
          title={signups ? "试音报名审核" : "试音招募"}
          metrics={[
            {
              label: signups ? "符合条件报名" : "符合条件活动",
              value: list.total,
            },
            {
              label: signups ? "本页待审核" : "本页有效入口",
              value: list.rows.filter((row) =>
                signups
                  ? row.status === "PENDING"
                  : row.entry_status === "ACTIVE"
              ).length,
            },
          ]}
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
          {!signups && auth.hasPerm("audition:edit") && (
            <Button
              size="sm"
              variant="secondary"
              disabled={locked}
              onClick={() =>
                setEditing({
                  title: "",
                  remark: "",
                  expire_at: "",
                  is_active: true,
                })
              }
            >
              创建招募
            </Button>
          )}
        </SupportHeader>
        <ReadOnlyNotice
          canEdit={
            signups
              ? auth.hasPerm("audition:signup_audit")
              : [
                  "audition:edit",
                  "audition:delete",
                  "audition:bind_boss",
                  "audition:bind_provider",
                ].some(auth.hasPerm)
          }
          subject={signups ? "试音报名" : "试音招募"}
        />
        <Feedback message={list.error} retry={list.reload} />
        <DataTable snapshotAvailable={!!list.data}
          title={signups ? "试音报名记录" : "试音活动与双入口"}
          titleIcon={Headset}
          description={`本页 ${list.rows.length} 项 · 按创建时间倒序`}
          minWidth={signups ? 960 : 1080}
          rows={list.rows}
          error={list.error}
          retry={list.reload}
          loading={list.loading}
          empty={
            signups
              ? "没有符合筛选条件的试音报名"
              : "没有符合筛选条件的试音活动"
          }
          emptyDescription="清除关键词与状态筛选后查看全部记录。"
          emptyIcon={signups ? ClipboardCheck : Link2}
          emptyAction={
            <Button variant="outline" onClick={clearFilters}>
              清除筛选
            </Button>
          }
          toolbar={
            <form
              onSubmit={(event) => {
                event.preventDefault()
                setQuery((old) => ({ ...old, keyword: keyword.trim() }))
              }}
            >
              <AdminFilters activeCount={Number(!!query.link)} primary={<>
              <div className="min-w-56 flex-1 space-y-2">
                <Label htmlFor="audition-keyword">
                  {signups ? "搜索报名" : "搜索活动"}
                </Label>
                <div className="relative">
                  <Search className="absolute top-3 left-3 size-4 text-muted-foreground" />
                  <Input
                    id="audition-keyword"
                    className="pl-9"
                    value={keyword}
                    placeholder={
                      signups
                        ? "账号编号、昵称、游戏或联系方式"
                        : "活动标题或备注"
                    }
                    onChange={(event) => {
                      setKeyword(event.target.value)
                      if (!event.target.value)
                        setQuery((old) => ({ ...old, keyword: "" }))
                    }}
                  />
                </div>
              </div>
              <div className="w-36">
                <Field
                  field={
                    signups
                      ? {
                          key: "audition-status",
                          label: "审核状态",
                          type: "select",
                          options: [
                            ["PENDING", "待审核"],
                            ["APPROVED", "已通过"],
                            ["REJECTED", "已驳回"],
                          ],
                        }
                      : {
                          key: "audition-status",
                          label: "启用状态",
                          type: "select",
                          options: [
                            ["true", "启用"],
                            ["false", "停用"],
                          ],
                        }
                  }
                  value={signups ? query.status : query.is_active}
                  onChange={(value) =>
                    setQuery((old) => ({
                      ...old,
                      [signups ? "status" : "is_active"]: value,
                    }))
                  }
                />
              </div>
              </>} actions={<>
              <Button type="submit" variant="outline">
                查询
              </Button>
              <Button type="button" variant="ghost" onClick={clearFilters}>清除筛选</Button>
              </>}>
              {signups ? (auth.hasPerm("audition:view") ? (
                <OptionPicker label="试音活动" resource="audition-links" endpoint="/audition-links/" value={query.link} onChange={(value) => setQuery((old) => ({ ...old, link: value || "" }))} />
              ) : (
                <Field field={{ key: "audition-link", label: "活动编号", type: "number", min: 1 }} value={query.link} onChange={(value) => setQuery((old) => ({ ...old, link: value }))} />
              )) : undefined}
              </AdminFilters>
            </form>
          }
          columns={
            signups
              ? buildSignupColumns({ hasPerm: auth.hasPerm, onAction: setOperation })
              : buildLinkColumns({ hasPerm: auth.hasPerm, onEdit: setEditing, onAction: setOperation })
          }
        />
        <Pagination snapshotAvailable={!!list.data}
          page={list.page}
          total={list.total}
          loading={list.loading}
          onChange={list.setPage}
          pageSize={list.pageSize}
          onPageSizeChange={list.setPageSize}
        />
        {editing && (
          <AuditionEditor
            row={editing}
            locked={locked}
            onClose={() => setEditing(null)}
            onSaved={list.reload}
          />
        )}
        {operation && (
          <AuditionAction
            operation={operation}
            onClose={() => setOperation(null)}
            onSaved={list.reload}
          />
        )}
      </div>
    </DataPageState>
  )
}
