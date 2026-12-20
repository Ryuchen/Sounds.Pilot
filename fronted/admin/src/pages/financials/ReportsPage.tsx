import { coinUnit } from "@pilot/shared"
import { useState } from "react"
import { Link, useSearchParams } from "react-router"
import { Label } from "@pilot/shared/ui"
import { AdminFilters } from "@/components/AdminFilters"
import DefaultCommission from "@/components/CommissionEditor"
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
import { FileCheck2 } from "@/components/ui/icons"
import { Input } from "@/components/ui/input"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"
import { reportPayoutDisplay } from "@/lib/reports"
import { displayCoin, FilterFields, FinancialHeader as PageHeader } from "./FinancialShared"
import { ReportActionDialog, ReportDetailDialog, ReportSettlement } from "./ReportDialogs"

export function ReportsPage() {
  const [searchParams] = useSearchParams()
  const [draft, setDraft] = useState<Row>(() =>
    Object.fromEntries(searchParams.entries()),
  )
  const [query, setQuery] = useState<Row>(draft)
  const result = useList("reports", query)
  const [commission, setCommission] = useState(false)
  const [detail, setDetail] = useState<number | null>(null)
  const [action, setAction] = useState<{
    kind: "approve" | "reject"
    row: Row
  } | null>(null)
  const auth = useAdminAuth()
  useLiveReload(result.reload)
  return (
    <DataPageState
      loading={result.loading}
      hasSnapshot={!!result.data}
      error={result.error}
      retry={result.reload}
      skeleton="reports"
    >
      {
        <div className="fin-page space-y-4">
          <PageHeader
            tone="feature"
            tag="订单分账快照"
            metrics={[
              {
                label: "本页待审核",
                value: result.data
                  ? result.rows.filter((row) => row.status === "PENDING").length
                  : "—",
              },
              {
                label: "本页订单待核对",
                value: result.data
                  ? result.rows.filter((row) => !!row.order_approval_block_reason)
                      .length
                  : "—",
              },
              {
                label: "本页已通过",
                value: result.data ? result.rows.filter((row) => row.status === "APPROVED").length : "—",
              },
            ]}
            title="履约凭证审核"
            description="按逐人履约凭证核验。通过不代表立即入账，结算仍遵循售后窗口与报单规则。"
          >
            <RefreshButton loading={result.loading} reload={result.reload} />
            {auth.hasPerm("report:audit") && (
              <Button
                size="sm"
                variant="outline"
                onClick={() => setCommission(true)}
              >
                订单默认抽成配置
              </Button>
            )}
          </PageHeader>

          <Feedback message={result.error} retry={result.reload} />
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
                        <div className="w-72 space-y-2">
                          <Label htmlFor="report-keyword">订单、陪玩或编号</Label>
                          <Input
                            id="report-keyword"
                            value={draft.keyword || ""}
                            onChange={(event) =>
                              setDraft({ ...draft, keyword: event.target.value })
                            }
                          />
                        </div>
                        <Field
                          field={{
                            key: "report-status",
                            label: "审核状态",
                            type: "select",
                            options: [
                              ["PENDING", "待审核"],
                              ["APPROVED", "已通过"],
                              ["REJECTED", "已驳回"],
                            ],
                          }}
                          value={draft.status}
                          onChange={(value) => setDraft({ ...draft, status: value })}
                        />
                      </>
                    }
                    actions={
                      <Button size="sm" variant="outline" type="submit">
                        查询
                      </Button>
                    }
                  >
                    <FilterFields
                      fields={[
                        { key: "game_name", label: "游戏 / 项目" },
                        { key: "provider_username", label: "陪玩账号" },
                        { key: "provider_nickname", label: "陪玩昵称 / 编号" },
                        {
                          key: "order_blocked",
                          label: "订单状态待核对",
                          type: "select",
                          options: [["1", "只看待核对"]],
                        },
                        {
                          key: "exclude_direct_test",
                          label: "直接支付测试单",
                          type: "select",
                          options: [["1", "排除测试单"]],
                        },
                      ]}
                      value={draft}
                      onChange={setDraft}
                    />
                  </AdminFilters>
                </form>
              }
              title="报单审核队列"
              titleIcon={FileCheck2}
              description={`本页 ${result.data ? result.rows.length : "—"} 条 · 收益以分账快照为准`}
              minWidth={1240}
              rows={result.rows}
              error={result.error}
              retry={result.reload}
              loading={result.loading}
              columns={[
                {
                  key: "id",
                  label: "报单 / 状态",
                  render: (row) => (
                    <div>
                      <Button variant="link" size="sm" onClick={() => setDetail(row.id)}>
                        #{row.id}
                      </Button>
                      <Status value={row.status} label={row.status_display} />
                      {row.status === "APPROVED" && (
                        <div className="mt-1">
                          <ReportSettlement row={row} />
                        </div>
                      )}
                    </div>
                  ),
                },
                {
                  key: "provider_name",
                  label: "陪玩",
                  render: (row) => (
                    <div className="fin-identity">
                      <span className="fin-avatar">{(row.provider_name || "?").slice(0, 1)}</span>
                      <div>
                        <p className="font-medium">{row.provider_name}</p>
                        <small>{row.provider_no}</small>
                        <small>{row.provider_username}</small>
                      </div>
                    </div>
                  ),
                },
                {
                  key: "order_no",
                  label: "关联订单",
                  className: "text-xs leading-4",
                  render: (row) => {
                    const orderNo = row.order_entity_no || row.order_no
                    return orderNo && auth.hasPerm("order:view") ? (
                      <Link
                        className="inline-flex min-h-6 items-center text-primary hover:underline"
                        to={"/orders?keyword=" + encodeURIComponent(orderNo)}
                      >
                        {orderNo}
                      </Link>
                    ) : (
                      orderNo || "独立报单"
                    )
                  },
                },
                { key: "game_name", label: "服务 / 玩法", className: "text-xs leading-4" },
                {
                  key: "amount",
                  label: "报单金额",
                  className: "text-xs leading-4",
                  render: (row) => (
                    <span className="fin-inline-amount">
                      {displayCoin(row.amount, row.coin_units_per_coin)} {coinUnit()}
                    </span>
                  ),
                },
                {
                  key: "payout_amount",
                  label: "预计 / 核定收益",
                  className: "text-xs leading-4 [&_span]:whitespace-nowrap",
                  render: reportPayoutDisplay,
                },
                {
                  key: "commission_source_label",
                  label: "抽成来源",
                  className: "text-xs leading-4",
                  render: (row) => (
                    <span className="text-xs text-muted-foreground">
                      {row.commission_source_label || "以分账快照为准"}
                    </span>
                  ),
                },
                {
                  key: "created_at",
                  label: "提交时间",
                  className: "text-xs leading-4 whitespace-nowrap text-muted-foreground",
                  render: (row) => formatDateTime(row.submitted_at || row.created_at),
                },
                {
                  key: "actions",
                  label: "操作",
                  render: (row) => (
                    <div className="flex flex-wrap gap-1">
                      <Button
                        actionTone="read"
                        size="sm"
                        variant="ghost"
                        onClick={() => setDetail(row.id)}
                      >
                        凭证详情
                      </Button>
                      {row.status === "PENDING" &&
                        auth.hasPerm("report:audit") && (
                          <>
                            <Button
                              actionTone="approve"
                              size="sm"
                              variant="outline"
                              disabled={
                                !!row.order_approval_block_reason ||
                                !!row.settlement_review_reason
                              }
                              onClick={() => setAction({ kind: "approve", row })}
                            >
                              通过
                            </Button>
                            <Button
                              actionTone="reject"
                              size="sm"
                              variant="ghost"
                              onClick={() => setAction({ kind: "reject", row })}
                            >
                              驳回
                            </Button>
                          </>
                        )}
                    </div>
                  ),
                },
              ]}
            />
          </div>
          <Pagination
            page={result.page}
            total={result.total}
            loading={result.loading}
            onChange={result.setPage}
            pageSize={result.pageSize}
            onPageSizeChange={result.setPageSize}
          />
          {commission && (
            <DefaultCommission onClose={() => setCommission(false)} />
          )}
          <ReportDetailDialog detail={detail} onClose={() => setDetail(null)} />
          {action && (
            <ReportActionDialog
              key={`${action.kind}-${action.row.id}`}
              action={action}
              onClose={() => setAction(null)}
              onReload={result.reload}
            />
          )}
        </div>
      }
    </DataPageState>
  )
}
