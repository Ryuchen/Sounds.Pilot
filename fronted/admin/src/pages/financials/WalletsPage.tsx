import { HUNDREDTH_COIN_UNIT, coinText, coinUnit } from "@pilot/shared"
import { useState } from "react"
import { useNavigate } from "react-router"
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
  useLoad,
  type Row,
} from "@/components/business"
import { DataValue, PageDataContext } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  BanknoteArrowDown,
  Gift,
  LockKeyhole,
  ShieldCheck,
  WalletCards,
} from "@/components/ui/icons"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { useAdminAuth } from "@/lib/auth"
import { amountToPilotCoin } from "@/lib/format"
import {
  coinHundredthsTotal,
  displayCoin,
  FilterFields,
  FinancialHeader as PageHeader,
  FinancialStats,
} from "./FinancialShared"
import { buildWalletColumns } from "./WalletColumns"
import { WalletMutation } from "./WalletMutation"

export function WalletsPage() {
  const [draft, setDraft] = useState<Row>({
    keyword: "",
    account_type: "BOSS",
    is_active: "",
  })
  const [query, setQuery] = useState<Row>(draft)
  const list = useList("wallets", query)
  const auth = useAdminAuth()
  const navigate = useNavigate()
  const [pendingOpen, setPendingOpen] = useState(false),
    [pendingPage, setPendingPage] = useState(1)
  const pendingLedger = useLoad(
    async () =>
      pendingOpen
        ? (
            await request<Row>({
              url: "/wallets/platform-funds/",
              params: { pending_page: pendingPage },
            })
          ).data
        : null,
    [pendingOpen, pendingPage],
  )
  const [operation, setOperation] = useState<{
    kind: string
    row?: Row
  } | null>(null)
  const platform = useLoad(
    async () => (await request<Row>({ url: "/wallets/platform-funds/" })).data,
  )
  const walletReadError = [
    list.error && `钱包列表：${list.error}`,
    platform.error && `平台资金：${platform.error}`,
  ]
    .filter(Boolean)
    .join("；")
  const fundsLocked =
    !list.data ||
    !platform.data ||
    list.loading ||
    platform.loading ||
    !!list.error ||
    !!platform.error
  useLiveReload(() =>
    Promise.all([
      list.reload(),
      platform.reload(),
      ...(pendingOpen ? [pendingLedger.reload()] : []),
    ]),
  )
  const columns = buildWalletColumns({
    hasPerm: auth.hasPerm,
    fundsLocked,
    onNavigate: navigate,
    onOperation: setOperation,
  })
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={() => {
        void list.reload()
        void platform.reload()
      }}
      skeleton="wallets"
    >
      {
        <div className="fin-page space-y-4">
          <PageDataContext.Provider
            value={{
              loading: platform.loading,
              hasSnapshot: !!platform.data,
              error: platform.error,
              retry: platform.reload,
              noticeTarget: "region",
            }}
          >
            <PageHeader
              tone="feature"
              tag="资金快照"
              metricsColumns={2}
              metrics={
                platform.data?.enabled !== false
                  ? [
                      ["available", coinText("可用于补贴 · 浪花")],
                      ["balance", coinText("平台资金余额 · 浪花")],
                      ["deposits", "陪玩押金 · 不可补贴"],
                      ["pending", coinText("待结算金额 · 浪花")],
                    ].map(([key = "", label = ""]) => ({
                      label,
                      value: (
                        <DataValue
                          known={
                            typeof (key === "pending"
                              ? platform.data?.pending?.amount
                              : platform.data?.[key]) === "number"
                          }
                          loading={platform.loading}
                        >
                          {amountToPilotCoin(
                            key === "pending"
                              ? platform.data?.pending?.amount
                              : platform.data?.[key],
                            platform.data?.coin_units_per_coin,
                          )}
                        </DataValue>
                      ),
                    }))
                  : undefined
              }
              title="钱包台账"
              description="核对账户身份和余额。充值、赠送与调账均写入真实账务流水。"
            >
              <RefreshButton
                loading={list.loading || platform.loading}
                reload={() => {
                  void list.reload()
                  void platform.reload()
                }}
              />
              {platform.data?.enabled && (
                <Button
                  variant="outline"
                  onClick={() => {
                    setPendingPage(1)
                    setPendingOpen(true)
                  }}
                >
                  待结算订单
                </Button>
              )}
              {platform.data?.enabled && auth.hasPerm("wallet:adjust") && (
                <Button
                  variant="outline"
                  disabled={fundsLocked}
                  onClick={() => setOperation({ kind: "platform" })}
                >
                  平台线下补入
                </Button>
              )}
            </PageHeader>
          </PageDataContext.Provider>
          <FinancialStats
            wallet
            snapshotAvailable={!!list.data}
            items={[
              {
                label: `${query.account_type === "PROVIDER" ? "陪玩" : "老板"}本页钱包余额`,
                value: list.data
                  ? displayCoin(coinHundredthsTotal(list.rows, "balance"), HUNDREDTH_COIN_UNIT)
                  : "—",
                unit: coinUnit(),
                note: `本页 ${list.data ? list.rows.length : "—"} 个钱包 · 不含冻结`,
                icon: WalletCards,
              },
              {
                label: "本页冻结金额",
                value: list.data
                  ? displayCoin(
                      coinHundredthsTotal(list.rows, "frozen_amount"),
                      HUNDREDTH_COIN_UNIT,
                    )
                  : "—",
                unit: coinUnit(),
                note: "订单或提现处理中",
                icon: LockKeyhole,
              },
              {
                label: "本页累计实充",
                value: list.data
                  ? displayCoin(
                      coinHundredthsTotal(list.rows, "total_recharge"),
                      HUNDREDTH_COIN_UNIT,
                    )
                  : "—",
                unit: coinUnit(),
                note: "仅客服实充，不含赠送",
                icon: BanknoteArrowDown,
              },
              {
                label: "本页累计赠送",
                value: list.data
                  ? displayCoin(coinHundredthsTotal(list.rows, "total_gift"), HUNDREDTH_COIN_UNIT)
                  : "—",
                unit: coinUnit(),
                note: "与实充分开记账",
                icon: Gift,
              },
            ]}
          />
          <section className="fin-policy">
            <ShieldCheck size={16} />
            <div>
              <h2>平台资金与陪玩押金分口径展示</h2>
              <p>
                可用于补贴金额不包含陪玩押金；待结算金额与订单单独核对。调账、充值和线下补入均需确认并保留凭据。
              </p>
            </div>
          </section>
          <Feedback
            message={walletReadError}
            retry={() => {
              if (list.error) void list.reload()
              if (platform.error) void platform.reload()
            }}
          />
          {platform.data?.enabled !== true && (
            <section className="fin-policy">
              <LockKeyhole size={16} />
              <div>
                <h2 className="flex items-center gap-2">
                  平台补贴功能{" "}
                  <Status
                    label="未开放"
                    readState={
                      platform.data?.enabled === false
                        ? undefined
                        : platform.loading
                          ? "loading"
                          : platform.error
                            ? "error"
                            : "unread"
                    }
                  />
                </h2>
                {platform.data?.enabled === false && (
                  <p>仅显示已授权的钱包与账务功能，平台线下补入暂不可用。</p>
                )}
              </div>
            </section>
          )}
          {platform.data?.enabled && (
            <Dialog open={pendingOpen} onOpenChange={setPendingOpen}>
              <DialogContent className="sm:max-w-4xl">
                <DialogHeader>
                  <DialogTitle>待结算订单</DialogTitle>
                  <DialogDescription>
                    平台可用资金与待结算报酬分别核对，不能当作利润。
                  </DialogDescription>
                </DialogHeader>
                <Feedback
                  message={pendingLedger.data ? pendingLedger.error : ""}
                  retry={pendingLedger.reload}
                />
                {!auth.hasPerm("order:view") ? (
                  <p className="text-sm text-muted-foreground">
                    当前无订单查看权限，可核对资金总额；订单明细需对应授权。
                  </p>
                ) : (
                  <>
                    <DataTable
                      rows={pendingLedger.data?.pending?.orders || []}
                      snapshotAvailable={Array.isArray(pendingLedger.data?.pending?.orders)}
                      loading={pendingLedger.loading}
                      error={pendingLedger.error}
                      retry={pendingLedger.reload}
                      columns={[
                        { key: "order_no", label: "待结算订单" },
                        { key: "service_name", label: "服务" },
                        {
                          key: "amount",
                          label: "报酬",
                          render: (row) =>
                            `${displayCoin(row.amount, pendingLedger.data?.coin_units_per_coin)} ${coinUnit()}`,
                        },
                        {
                          key: "status",
                          label: "订单状态",
                          render: (row) => <Status value={row.status} label={row.status_display} />,
                        },
                      ]}
                    />
                    <Pagination
                      snapshotAvailable={Number.isSafeInteger(pendingLedger.data?.pending?.order_count)}
                      page={pendingLedger.data?.pending?.page || pendingPage}
                      pageSize={10}
                      total={pendingLedger.data?.pending?.order_count ?? 0}
                      loading={pendingLedger.loading}
                      onChange={setPendingPage}
                    />
                  </>
                )}
              </DialogContent>
            </Dialog>
          )}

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
                    description="仅筛选账户列表及本页钱包统计，不影响平台资金和待结算台账。"
                    primary={
                      <>
                        <div className="space-y-2">
                          <Label htmlFor="wallet-account-type">账户类型</Label>
                          <Select
                            value={query.account_type}
                            onValueChange={(value) => {
                              setDraft((old) => ({ ...old, account_type: value }))
                              setQuery((old) => ({ ...old, account_type: value }))
                            }}
                          >
                            <SelectTrigger id="wallet-account-type" className="w-full">
                              <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                              <SelectItem value="BOSS">老板钱包</SelectItem>
                              <SelectItem value="PROVIDER">陪玩钱包</SelectItem>
                            </SelectContent>
                          </Select>
                        </div>
                        <div className="w-80 space-y-2">
                          <Label htmlFor="wallet-keyword">账号 / 昵称 / 编号 / 手机</Label>
                          <Input
                            id="wallet-keyword"
                            value={draft.keyword ?? ""}
                            onChange={(event) =>
                              setDraft({ ...draft, keyword: event.target.value })
                            }
                          />
                        </div>

                        <Field
                          field={{
                            key: "wallet-active",
                            label: "账户状态",
                            type: "select",
                            options: [
                              ["1", "正常"],
                              ["0", "停用"],
                            ],
                          }}
                          value={draft.is_active}
                          onChange={(value) => setDraft({ ...draft, is_active: value })}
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
                        { key: "boss_no", label: "账户编号" },
                        { key: "nickname", label: "昵称" },
                        { key: "phone", label: "手机号" },
                      ]}
                      value={draft}
                      onChange={setDraft}
                    />
                  </AdminFilters>
                </form>
              }
              title="账户资金列表"
              titleIcon={WalletCards}
              description={`本页 ${list.data ? list.rows.length : "—"} 项 · 余额与冻结分开核对`}
              minWidth={960}
              rows={list.rows}
              error={list.error}
              retry={list.reload}
              loading={list.loading}
              columns={columns}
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
          {operation && (
            <WalletMutation
              kind={operation.kind}
              locked={fundsLocked}
              wallet={operation.row}
              platformUnits={platform.data?.coin_units_per_coin}
              onClose={() => setOperation(null)}
              onSaved={() => {
                void list.reload()
                void platform.reload()
              }}
            />
          )}
        </div>
      }
    </DataPageState>
  )
}
