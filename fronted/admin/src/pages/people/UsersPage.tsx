import { useState } from "react"
import { AdminFilters } from "@/components/AdminFilters"
import {
  DataPageState,
  DataTable,
  Feedback,
  Field,
  Pagination,
  RefreshButton,
  useList,
  useLiveReload,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import { useAdminAuth } from "@/lib/auth"
import { RecordHeading as PageHeader } from "../OrderRecordVisual"
import { AccountAction } from "./PeopleShared"
import { buildUserColumns } from "./UserColumns"
import { BossRetirement, UserEditor } from "./UserDialogs"

export function UsersPage() {
  const auth = useAdminAuth()
  const [draft, setDraft] = useState<Row>({
    boss_no: "",
    nickname: "",
    phone: "",
    is_active: "",
  })
  const [query, setQuery] = useState(draft)
  const list = useList("users", query)
  const [operation, setOperation] = useState<{ kind: string; row: Row } | null>(
    null,
  )
  useLiveReload(list.reload)
  const columns = buildUserColumns({
    hasPerm: auth.hasPerm,
    onOperation: setOperation,
  })
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="users"
    >
      <div className="admin-users-page space-y-4">
        <PageHeader
          title="老板资料"
          description="维护老板资料与推荐关系。账户停用和登录封禁通过专用流程记录原因。"
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
        </PageHeader>
        <Feedback message={list.error} retry={list.reload} />
        <DataTable
          snapshotAvailable={!!list.data}
          toolbar={
            <form
              onSubmit={(event) => {
                event.preventDefault()
                setQuery({ ...draft })
              }}
            >
              <AdminFilters
                activeCount={Number(!!draft.phone)}
                primary={
                  <>
                    {[
                      ["boss_no", "账户编号"],
                      ["nickname", "昵称"],
                    ].map(([key = "", label = ""]) => (
                      <Field
                        key={key}
                        field={{ key, label }}
                        value={draft[key]}
                        onChange={(value) =>
                          setDraft({ ...draft, [key]: value })
                        }
                      />
                    ))}
                    <Field
                      field={{
                        key: "user-active",
                        label: "账户状态",
                        type: "select",
                        options: [
                          ["1", "正常"],
                          ["0", "停用"],
                        ],
                      }}
                      value={draft.is_active}
                      onChange={(value) =>
                        setDraft({ ...draft, is_active: value })
                      }
                    />
                  </>
                }
                actions={<Button>查询</Button>}
              >
                <Field
                  field={{ key: "phone", label: "手机号" }}
                  value={draft.phone}
                  onChange={(value) => setDraft({ ...draft, phone: value })}
                />
              </AdminFilters>
            </form>
          }
          title="老板列表"
          description={`本页 ${list.rows.length} 人`}
          minWidth={1080}
          rows={list.rows}
          error={list.error}
          retry={list.reload}
          loading={list.loading}
          columns={columns}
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
        {operation?.kind === "edit" && (
          <UserEditor
            key={operation.row.id}
            row={operation.row}
            onClose={() => setOperation(null)}
            onSaved={list.reload}
          />
        )}
        {operation?.kind === "retire" && (
          <BossRetirement
            key={operation.row.id}
            row={operation.row}
            onClose={() => setOperation(null)}
            onSaved={list.reload}
          />
        )}
        {operation && !["edit", "retire"].includes(operation.kind) && (
          <AccountAction
            key={`${operation.kind}-${operation.row.id}`}
            resource="users"
            kind={operation.kind}
            row={operation.row}
            onClose={() => setOperation(null)}
            onSaved={list.reload}
          />
        )}
      </div>
    </DataPageState>
  )
}
