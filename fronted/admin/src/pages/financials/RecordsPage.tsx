import { useState } from "react"
import { Link, useSearchParams } from "react-router"
import { Label } from "@pilot/shared/ui"
import { AdminFilters } from "@/components/AdminFilters"
import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import { WeChatRechargeReview } from "@/components/WeChatRechargeReview"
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
import { ArrowLeftRight, FileText, ShieldCheck } from "@/components/ui/icons"
import { Input } from "@/components/ui/input"
import { useAdminAuth } from "@/lib/auth"
import { TX_TYPE } from "@/lib/dict"
import {
  FilterFields,
  FinancialHeader as PageHeader,
  FinancialStats,
} from "./FinancialShared"
import {
  buildRecordColumns,
  type RecordKind,
} from "./RecordColumns"
import {
  buildRecordStats,
  RECORD_PAGE_META,
} from "./RecordStats"
import {
  DisposeDetailDialog,
  GiftDecisionDialog,
  OriginalTransactionDialog,
} from "./RecordDialogs"

export function RecordsPage({ kind }: { kind: RecordKind }) {
  const auth = useAdminAuth()
  const [searchParams] = useSearchParams()
  const [draft, setDraft] = useState<Row>(() => ({
    ...Object.fromEntries(searchParams.entries()),
    ...(searchParams.get("order_no")
      ? { order_no_exact: searchParams.get("order_no") }
      : {}),
  }))
  const [query, setQuery] = useState(draft)
  const result = useList(kind, query)
  const [original, setOriginal] = useState<number | null>(null)
  useLiveReload(result.reload)
  const [disposeDetail, setDisposeDetail] = useState<Row | null>(null)
  const [giftDecision, setGiftDecision] = useState<{
    row: Row
    decision: "APPROVED" | "REJECTED"
  } | null>(null)

  const columns = buildRecordColumns({
    kind,
    hasPerm: auth.hasPerm,
    onViewOriginal: setOriginal,
    onViewDisposeDetail: setDisposeDetail,
    onGiftDecision: (row, decision) => setGiftDecision({ row, decision }),
  })
  const statistics = buildRecordStats({
    kind,
    hasData: !!result.data,
    rows: result.rows,
    total: result.total,
  })
  const meta = RECORD_PAGE_META[kind]
  const isTransactions = kind === "transactions"
  const transactionMetrics = isTransactions
    ? statistics.map((item, index) => ({
        label: item.label,
        value: (
          <>
            {item.value}
            {item.unit && <span className="fin-metric-unit">{item.unit}</span>}
            {index === 0 && <small className="fin-metric-note">{item.note}</small>}
          </>
        ),
      }))
    : undefined

  return (
    <DataPageState
      loading={result.loading}
      hasSnapshot={!!result.data}
      error={result.error}
      retry={result.reload}
      skeleton={meta.skeleton}
    >
      {
        <div className="fin-page space-y-4">
          <PageHeader
            tone="feature"
            tag={meta.tag}
            title={meta.title}
            description={meta.description}
            metrics={transactionMetrics}
          >
            {kind === "recharge-records" ? (
              auth.hasPerm("transaction:view") && (
                <Button variant="outline" asChild>
                  <Link
                    to={
                      "/transactions" +
                      (query.wallet_id
                        ? "?wallet_id=" + encodeURIComponent(String(query.wallet_id))
                        : "")
                    }
                  >
                    <ArrowLeftRight size={16} />
                    核对资金流水
                  </Link>
                </Button>
              )
            ) : (
              kind !== "transactions" && (
                <div className="fin-header-readonly">
                  <span>
                    <ShieldCheck size={20} />
                  </span>
                  <div>
                    <p>账务留痕</p>
                    <small>金额方向明确 · 操作人可追溯</small>
                  </div>
                </div>
              )
            )}
            {kind === "recharge-records" && auth.hasPerm("wallet:recharge") && (
              <WeChatRechargeReview onPosted={result.reload} />
            )}
            <RefreshButton loading={result.loading} reload={result.reload} />
          </PageHeader>
          {isTransactions ? (
            <p className="fin-transactions-note">
              {meta.policyBody}
            </p>
          ) : (
            <>
              <FinancialStats items={statistics} />
              <section className="fin-policy">
                <ShieldCheck size={16} />
                <div>
                  <h2>{meta.policyTitle}</h2>
                  <p>{meta.policyBody}</p>
                </div>
              </section>
            </>
          )}

          <Feedback message={result.error} retry={result.reload} />
          <div className="fin-records-group">
            <DataTable
              toolbar={
                <div className="space-y-4">
                  {(query.wallet_id || query.order_no_exact) && (
                    <div className="fin-record-scopes">
                      {[
                        ["wallet_id", "钱包"],
                        ["order_no_exact", "订单"],
                      ].map(
                        ([key = "", scopeTitle = ""]) =>
                          query[key] && (
                            <span key={key}>
                              {scopeTitle} {query[key]}
                              <Button
                                type="button"
                                variant="ghost"
                                size="sm"
                                onClick={() => {
                                  const withoutScope = (old: Row) => {
                                    const next = { ...old }
                                    delete next[key]
                                    if (key === "order_no_exact") delete next.order_no
                                    return next
                                  }
                                  setDraft(withoutScope)
                                  setQuery(withoutScope)
                                }}
                              >
                                清除{scopeTitle}筛选
                              </Button>
                            </span>
                          ),
                      )}
                    </div>
                  )}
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
                          {kind !== "recharge-records" && (
                            <div className="w-72 space-y-2">
                              <Label htmlFor="record-keyword">账号 / 昵称 / 流水号</Label>
                              <Input
                                id="record-keyword"
                                value={draft.keyword || ""}
                                onChange={(event) =>
                                  setDraft({ ...draft, keyword: event.target.value })
                                }
                              />
                            </div>
                          )}
                          {kind === "transactions" && (
                            <Field
                              field={{
                                key: "tx_type",
                                label: "流水类型",
                                type: "select",
                                options: Object.entries(TX_TYPE).map(([key, value]) => [
                                  key,
                                  value.label,
                                ]),
                              }}
                              value={draft.tx_type}
                              onChange={(value) => setDraft({ ...draft, tx_type: value })}
                            />
                          )}
                          {kind === "recharge-records" && (
                            <Field
                              field={{ key: "trade_no", label: "完整收款流水号" }}
                              value={draft.trade_no}
                              onChange={(value) => setDraft({ ...draft, trade_no: value })}
                            />
                          )}
                        </>
                      }
                      actions={
                        <Button type="submit">
                          查询
                        </Button>
                      }
                    >
                      <FilterFields
                        fields={
                          kind === "recharge-records"
                            ? [
                                { key: "boss_no", label: "账户编号" },
                                { key: "nickname", label: "昵称" },
                                { key: "phone", label: "手机号" },
                                { key: "wallet_id", label: "钱包 ID" },
                              ]
                            : kind === "transactions"
                              ? [
                                  { key: "wallet_id", label: "钱包 ID" },
                                  { key: "order_no_exact", label: "完整订单号" },
                                ]
                              : [
                                  { key: "account_id", label: "陪玩业务账户 ID" },
                                  {
                                    key: "dispose_type",
                                    label: "奖罚类型",
                                    type: "select",
                                    options: [
                                      ["REWARD", "奖励"],
                                      ["PENALTY", "处罚"],
                                    ],
                                  },
                                ]
                        }
                        value={draft}
                        onChange={setDraft}
                      />
                    </AdminFilters>
                  </form>
                </div>
              }
              title={meta.tableTitle}
              titleIcon={FileText}
              loadingSkeleton={
                kind === "dispose-records" ? <AdminPageSkeleton page="disposes" /> : undefined
              }
              description={`本页 ${result.data ? result.rows.length : "—"} 条`}
              minWidth={1080}
              rows={result.rows}
              error={result.error}
              retry={result.reload}
              columns={columns}
              loading={result.loading}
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
          <DisposeDetailDialog
            disposeDetail={disposeDetail}
            onClose={() => setDisposeDetail(null)}
          />
          {giftDecision && (
            <GiftDecisionDialog
              key={`${giftDecision.row.id}-${giftDecision.decision}`}
              giftDecision={giftDecision}
              onClose={() => setGiftDecision(null)}
              onReload={result.reload}
            />
          )}
          <OriginalTransactionDialog
            original={original}
            onClose={() => setOriginal(null)}
          />
        </div>
      }
    </DataPageState>
  )
}
