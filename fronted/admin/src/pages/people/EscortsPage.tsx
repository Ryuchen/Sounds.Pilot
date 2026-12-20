import { COIN_UNIT } from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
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
import QualificationFilters from "@/components/QualificationFilters"
import { Button } from "@/components/ui/button"
import { Plus, Search } from "@/components/ui/icons"
import { Input } from "@/components/ui/input"
import { useAdminAuth } from "@/lib/auth"
import {
  RecordHeading as PageHeader,
  RecordNotice,
} from "../OrderRecordVisual"
import { buildEscortColumns } from "./EscortColumns"
import { CashDepositTopup } from "./EscortDepositTopupDialog"
import { EscortDetail } from "./EscortDetailDialog"
import { EscortEditor } from "./EscortEditorDialog"
import { EscortMutation } from "./EscortMutationDialog"
import { AccountAction } from "./PeopleShared"
import {
  INITIAL_ESCORT_FILTERS,
  countEscortAdvancedFilters,
} from "./people-helpers"

export function EscortsPage() {
  const [draft, setDraft] = useState<Row>(INITIAL_ESCORT_FILTERS)
  const [query, setQuery] = useState(draft)
  const list = useList("escorts", query)
  const auth = useAdminAuth()
  const [operation, setOperation] = useState<{
    kind: string
    row?: Row
  } | null>(null)
  useLiveReload(list.reload)
  const columns = buildEscortColumns({
    onSelectDetail: (row) => setOperation({ kind: "detail", row }),
  })
  const resetFilters = () => {
    const empty = { ...INITIAL_ESCORT_FILTERS }
    setDraft(empty)
    setQuery(empty)
  }
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="providers"
    >
      <div className="admin-providers-page space-y-4">
        <PageHeader
          title="陪玩档案"
          description="管理入驻陪玩的资质、服务范围、状态与业绩。"
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
          {auth.hasPerm("escort:edit") && (
            <Button size="sm" onClick={() => setOperation({ kind: "edit" })}>
              <Plus size={16} />
              创建陪玩账号
            </Button>
          )}
        </PageHeader>
        <RecordNotice title="档案状态不等于可接单">
          账号、认证、押金、档期、具体服务资格与名额均需核验，请进入档案复核。
        </RecordNotice>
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
                activeCount={countEscortAdvancedFilters(draft)}
                primary={
                  <>
                    <div className="space-y-2">
                      <Label htmlFor="escort-keyword">搜索陪玩</Label>
                      <div className="admin-record-search">
                        <Search size={16} />
                        <Input
                          id="escort-keyword"
                          aria-label="搜索陪玩"
                          placeholder="输入昵称、编号、账号或手机号…"
                          value={draft.keyword ?? ""}
                          onChange={(event) =>
                            setDraft({ ...draft, keyword: event.target.value })
                          }
                        />
                      </div>
                    </div>
                    <Field
                      field={{
                        key: "escort-status",
                        label: "接单状态",
                        type: "select",
                        options: [
                          ["AVAILABLE", "空闲"],
                          ["BUSY", "忙碌"],
                          ["OFFLINE", "离线"],
                        ],
                      }}
                      value={draft.status}
                      onChange={(value) => setDraft({ ...draft, status: value })}
                    />
                    <Field
                      field={{
                        key: "escort-verified",
                        label: "认证状态",
                        type: "select",
                        options: [
                          ["true", "已认证"],
                          ["false", "未认证"],
                        ],
                      }}
                      value={draft.is_verified}
                      onChange={(value) =>
                        setDraft({ ...draft, is_verified: value })
                      }
                    />
                  </>
                }
                actions={
                  <>
                    <Button className="h-11">查询</Button>
                    <Button
                      type="button"
                      variant="ghost"
                      className="h-11"
                      onClick={resetFilters}
                    >
                      清除条件
                    </Button>
                  </>
                }
              >
                <Field
                  field={{
                    key: "escort-gender",
                    label: "性别",
                    type: "select",
                    options: [
                      ["MALE", "男陪"],
                      ["FEMALE", "女陪"],
                      ["UNKNOWN", "未知"],
                    ],
                  }}
                  value={draft.gender}
                  onChange={(value) => setDraft({ ...draft, gender: value })}
                />
                <QualificationFilters
                  embedded
                  value={draft}
                  onChange={setDraft}
                />
              </AdminFilters>
              {JSON.stringify(draft) !== JSON.stringify(query) && (
                <p className="admin-record-draft-note">
                  筛选输入已更改，请点击查询更新列表。
                </p>
              )}
            </form>
          }
          title="陪玩列表"
          description={`本页 ${list.rows.length} 人`}
          empty="没有匹配的陪玩"
          emptyDescription="调整关键词或清除筛选后再查看。"
          emptyAction={
            <Button variant="outline" onClick={resetFilters}>
              清除全部条件
            </Button>
          }
          minWidth={1120}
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
        {operation?.kind === "detail" && operation.row && (
          <EscortDetail
            key={operation.row.id}
            id={operation.row.id}
            onClose={() => setOperation(null)}
            onEdit={(row) => setOperation({ kind: "edit", row })}
            onOperation={(kind, row) => setOperation({ kind, row })}
          />
        )}
        {operation?.kind === "edit" && (
          <EscortEditor
            key={operation.row?.id ?? "new"}
            row={operation.row}
            storeUnits={list.data?.coin_units_per_coin ?? COIN_UNIT}
            onClose={() => setOperation(null)}
            onSaved={list.reload}
          />
        )}
        {operation?.kind === "deposit-topup" && operation.row && (
          <CashDepositTopup
            key={operation.row.id}
            row={operation.row}
            onClose={() => setOperation(null)}
            onSaved={list.reload}
          />
        )}
        {operation &&
          ["dispose", "deposit-refund", "verify"].includes(operation.kind) &&
          operation.row && (
            <EscortMutation
              key={`${operation.kind}-${operation.row.id}`}
              kind={operation.kind}
              row={operation.row}
              onClose={() => setOperation(null)}
              onSaved={list.reload}
            />
          )}
        {operation &&
          ["ban", "unban", "ban-history"].includes(operation.kind) &&
          operation.row && (
            <AccountAction
              key={`${operation.kind}-${operation.row.id}`}
              resource="escorts"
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
