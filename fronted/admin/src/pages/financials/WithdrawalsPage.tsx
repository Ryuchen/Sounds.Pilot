import { coinUnit, withdrawalPayoutFen } from "@pilot/shared"
import { useState } from "react"
import { useSearchParams } from "react-router"
import { Label } from "@pilot/shared/ui"
import { request } from "@/api/request"
import { AdminFilters } from "@/components/AdminFilters"
import {
  DataPageState,
  DataTable,
  Feedback,
  Field,
  Pagination,
  RefreshButton,
  Status,
  useList,
  useLiveReload,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import { WalletCards } from "@/components/ui/icons"
import { Input } from "@/components/ui/input"
import { useAdminAuth } from "@/lib/auth"
import { PAYEE_METHOD } from "@/lib/dict"
import { formatDateTime } from "@/lib/format"
import { rmb as financialRmb } from "@/lib/payroll"
import {
  displayCoin,
  FilterFields,
  FinancialHeader as PageHeader,
  readAmountTotal,
} from "./FinancialShared"
import { WithdrawConfig } from "./WithdrawConfig"
import {
  claimLabel,
  claimState,
  WithdrawalActionDialog,
  WithdrawalDetailDialog,
} from "./WithdrawalDialogs"

export function WithdrawalsPage() {
  const [searchParams] = useSearchParams()
  const [draft, setDraft] = useState<Row>(() =>
    Object.fromEntries(searchParams.entries()),
  )
  const [query, setQuery] = useState<Row>(draft)
  const list = useList("withdrawals", query)
  const [detail, setDetail] = useState<Row | null>(null)
  const [detailTarget, setDetailTarget] = useState<number | null>(null)
  const [action, setAction] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState("")
  // 非空即展开提现规则；每次打开换新 key 重新挂载，表单从上次关闭时的输入恢复成服务端配置。
  const [configRevision, setConfigRevision] = useState<number | null>(null)
  const auth = useAdminAuth()
  useLiveReload(list.reload)

  async function view(row: Row) {
    setDetailTarget(row.id)
    setLoading(true)
    setError("")
    setDetail(null)
    try {
      setDetail((await request<Row>({ url: `/withdrawals/${row.id}/` })).data)
    } catch (cause: any) {
      setError(cause.message)
    } finally {
      setLoading(false)
    }
  }

  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="withdrawals"
    >
      {
        <div className="fin-page space-y-4">
          <PageHeader
            tone="feature"
            tag="门店初审"
            metrics={[
              {
                label: "本页待审核",
                value: list.data
                  ? list.rows.filter((row) => row.status === "PENDING" && row.workflow_version === 2).length
                  : "—",
              },
              {
                label: "本页待初审应打款",
                value: list.data
                  ? financialRmb(
                      readAmountTotal(
                        list.rows
                          .filter((row) => row.status === "PENDING" && row.workflow_version === 2)
                          .map((row) => ({ payout: withdrawalPayoutFen(row) })),
                        "payout",
                      ),
                    )
                  : "—",
              },
            ]}
            title="提现审核"
            description="先领取并核对申请，初审通过后交平台财务处理。"
          >
            <RefreshButton loading={list.loading} reload={list.reload} />
            {auth.hasPerm("withdraw:config") && (
              <Button
                variant="outline"
                size="sm"
                onClick={() => setConfigRevision((previous) => (previous ?? 0) + 1)}
              >
                提现规则
              </Button>
            )}
          </PageHeader>

          <Feedback message={list.error || error} retry={list.reload} />
          <div className="fin-records-group">
            <DataTable
              toolbar={
                <form
                  className="w-full"
                  onSubmit={(event) => {
                    event.preventDefault()
                    setQuery({ ...draft })
                  }}
                >
                  <AdminFilters
                    primary={
                      <>
                        <div className="space-y-2">
                          <Label htmlFor="withdraw-keyword">陪玩 / 账号</Label>
                          <Input
                            id="withdraw-keyword"
                            value={draft.keyword || ""}
                            onChange={(event) =>
                              setDraft({ ...draft, keyword: event.target.value })
                            }
                          />
                        </div>
                        <Field
                          field={{
                            key: "withdraw-status",
                            label: "审核状态",
                            type: "select",
                            options: [
                              ["PENDING", "待审核"],
                              ["STORE_APPROVED", "门店初审通过"],
                              ["PLATFORM_APPROVED", "平台终审通过，待打款"],
                              ["PAYMENT_UNKNOWN", "打款结果待核实"],
                              ["PAID", "已打款"],
                              ["APPROVED", "历史已通过"],
                              ["REJECTED", "已驳回"],
                              ["CANCELLED", "已取消"],
                            ],
                          }}
                          value={draft.status}
                          onChange={(value) => setDraft({ ...draft, status: value })}
                        />
                        <Field
                          field={{
                            key: "claim_scope",
                            label: "领取范围",
                            type: "select",
                            options: [
                              ["unclaimed", "未领取"],
                              ["mine", "我已领取"],
                              ["other", "其他客服已领取"],
                            ],
                          }}
                          value={draft.claim_scope}
                          onChange={(value) => setDraft({ ...draft, claim_scope: value })}
                        />
                        <Field
                          field={{
                            key: "payee-method",
                            label: "收款方式",
                            type: "select",
                            options: Object.entries(PAYEE_METHOD).map(([key, item]) => [
                              key,
                              item.label,
                            ]),
                          }}
                          value={draft.payee_method}
                          onChange={(value) => setDraft({ ...draft, payee_method: value })}
                        />
                      </>
                    }
                    actions={
                      <Button type="submit" size="sm" variant="outline">
                        查询
                      </Button>
                    }
                  >
                    <FilterFields
                      fields={[
                        { key: "provider_username", label: "陪玩账号" },
                        { key: "provider_nickname", label: "陪玩昵称" },
                        { key: "payee_name", label: "收款人" },
                        { key: "payee_account", label: "收款账号" },
                      ]}
                      value={draft}
                      onChange={setDraft}
                    />
                  </AdminFilters>
                </form>
              }
              title="提现申请记录"
              titleIcon={WalletCards}
              description={`本页 ${list.data ? list.rows.length : "—"} 项`}
              minWidth={1060}
              rows={list.rows}
              error={list.error}
              retry={list.reload}
              loading={list.loading}
              columns={[
                {
                  key: "identity",
                  label: "申请 / 陪玩",
                  render: (row) => (
                    <div className="fin-identity">
                      <span className="fin-avatar">{(row.user_name || "?").slice(0, 1)}</span>
                      <div>
                        <p className="font-medium">{row.user_name}</p>
                        <Button variant="link" size="sm" onClick={() => void view(row)}>
                          #{row.id}
                        </Button>
                        <small>{row.provider_username}</small>
                      </div>
                    </div>
                  ),
                },
                {
                  key: "amount",
                  label: "提现金额",
                  render: (row) => (
                    <div>
                      <p className="fin-inline-amount">
                        {displayCoin(row.amount, row.coin_units_per_coin)} {coinUnit()}
                      </p>
                      <p className="mt-1 text-xs text-muted-foreground">
                        扣除费用 {displayCoin(row.tax_amount, row.coin_units_per_coin)} {coinUnit()} · {row.tax_rate}%
                      </p>
                    </div>
                  ),
                },
                {
                  key: "actual_amount",
                  label: "应打款",
                  render: (row) => (
                    <strong className="fin-inline-amount">
                      {financialRmb(withdrawalPayoutFen(row))}
                    </strong>
                  ),
                },
                {
                  key: "status",
                  label: "状态 / 领取",
                  render: (row) => (
                    <div>
                      <Status value={row.status} label={row.status_display} />
                      <div className="mt-1">
                        {row.status === "PENDING" && row.workflow_version === 1 ? (
                          <Status label="历史申请待核实" tone="warning" />
                        ) : (
                          <Status
                            label={claimLabel(row)}
                            tone={
                              claimState(row) === "mine"
                                ? "primary"
                                : claimState(row) === "unknown"
                                  ? "warning"
                                  : "muted"
                            }
                          />
                        )}
                      </div>
                    </div>
                  ),
                },
                {
                  key: "payee_method",
                  label: "收款信息",
                  render: (row) => (
                    <div>
                      <p>
                        {PAYEE_METHOD[row.payee_method]?.label} · {row.payee_name}
                      </p>
                      <p className="mt-1 text-xs text-muted-foreground">{row.payee_account}</p>
                    </div>
                  ),
                },
                {
                  key: "created_at",
                  label: "提交时间",
                  render: (row) => formatDateTime(row.created_at),
                },
                {
                  key: "actions",
                  label: "操作",
                  render: (row) => (
                    <Button
                      actionTone="read"
                      size="sm"
                      variant="outline"
                      disabled={loading}
                      onClick={() => void view(row)}
                    >
                      核对处理
                    </Button>
                  ),
                },
              ]}
            />
          </div>
          <Pagination
            page={list.page}
            total={list.total}
            loading={list.loading}
            onChange={list.setPage}
            pageSize={list.pageSize}
            onPageSizeChange={list.setPageSize}
          />
          <WithdrawalDetailDialog
            detail={detail}
            detailTarget={detailTarget}
            loading={loading}
            error={error}
            hasPerm={auth.hasPerm}
            onClose={() => {
              setDetail(null)
              setDetailTarget(null)
            }}
            onView={view}
            onOpenAction={(kind) => setAction(kind)}
          />
          {action && detail && (
            <WithdrawalActionDialog
              key={`${action}-${detail.id}-${detail.claimed_at ?? ""}`}
              action={action}
              detail={detail}
              onClose={() => setAction(null)}
              onUpdated={(next) => {
                setDetail(next)
                void list.reload()
              }}
            />
          )}
          {configRevision !== null && (
            <WithdrawConfig key={configRevision} onClose={() => setConfigRevision(null)} />
          )}
        </div>
      }
    </DataPageState>
  )
}
