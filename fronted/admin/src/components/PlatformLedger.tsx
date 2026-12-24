import { useId, useState } from "react"
import { useLoad } from "@/components/business"
import { ReadErrorNotice } from "@/components/page-data-state"
import { Status } from "@/components/Status"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { currentMonth } from "@/lib/payroll"
import {
  PlatformRequestError,
  PlatformSessionError,
  platformRequest,
  platformSession,
  type PlatformProfile,
} from "@/lib/platform-session"
import {
  formatLedgerFeeCoins,
  formatLedgerMoney,
  formatLedgerRatio,
  ledgerRequestPath,
  parsePlatformLedger,
  parsePlatformServiceFeeReport,
  platformLedgerAccess,
  platformLedgerScopeMatches,
  validLedgerMonth,
  type PlatformFeeStatus,
  type PlatformFeeStoreStatus,
  type PlatformLedgerReport,
  type PlatformLedgerStore,
  type PlatformLedgerStoreStatus,
  type PlatformServiceFeeReport,
  type PlatformServiceFeeStore,
} from "@/lib/platform-ledger"

type LedgerLoad =
  | { kind: "idle" }
  | { kind: "denied"; message: string }
  | { kind: "session"; message: string }
  | { kind: "ledger"; ledger: PlatformLedgerReport }
  | { kind: "service-fees"; fee: PlatformServiceFeeReport }

type Tone = "success" | "warning" | "muted"

function ledgerStoreMeta(status: PlatformLedgerStoreStatus): {
  label: string
  tone: Tone
} {
  if (status === "OK") return { label: "已核对", tone: "success" }
  if (status === "INCOMPLETE") return { label: "经营待核对", tone: "warning" }
  if (status === "UNAVAILABLE") return { label: "读取不可用", tone: "warning" }
  return { label: "未初始化", tone: "muted" }
}

function feeStoreMeta(status: PlatformFeeStoreStatus): {
  label: string
  tone: Tone
} {
  if (status === "VERIFIED") return { label: "已核对", tone: "success" }
  if (status === "REVIEW") return { label: "待核对", tone: "warning" }
  if (status === "UNAVAILABLE") return { label: "读取不可用", tone: "warning" }
  return { label: "未初始化", tone: "muted" }
}

function feeReportMeta(status: PlatformFeeStatus): {
  label: string
  tone: Tone
} {
  return status === "VERIFIED"
    ? { label: "已核对", tone: "success" }
    : { label: "待核对", tone: "warning" }
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="mt-0.5 font-semibold tabular-nums">{value}</dd>
    </div>
  )
}

function OrderIdDetails({ label, ids }: { label: string; ids: number[] }) {
  if (ids.length === 0) return null
  return (
    <details className="text-xs">
      <summary className="cursor-pointer text-muted-foreground">
        {label} {ids.length} 笔
      </summary>
      <p className="mt-1 break-all font-mono text-[11px] text-muted-foreground">
        {ids.map((id) => `#${id}`).join("、")}
      </p>
    </details>
  )
}

function AccountIdDetails({ label, ids }: { label: string; ids: string[] }) {
  if (ids.length === 0) return null
  return (
    <details className="text-xs">
      <summary className="cursor-pointer text-muted-foreground">
        {label} {ids.length} 人
      </summary>
      <p className="mt-1 break-all font-mono text-[11px] text-muted-foreground">
        {ids.join("、")}
      </p>
    </details>
  )
}

function OperatingPending({ row }: { row: PlatformLedgerStore }) {
  const operating = row.operating
  if (!operating) return <span className="text-muted-foreground">—</span>
  const hasRows =
    operating.unknownCostOrderIds.length > 0 ||
    operating.revenueReviewOrderIds.length > 0 ||
    operating.pointsRefundReviewOrderIds.length > 0 ||
    operating.unknownReferralOrderIds.length > 0 ||
    operating.invalidContinuationRewardIds.length > 0 ||
    operating.salaryUnconfirmedMonths.length > 0
  if (!hasRows) {
    return (
      <span className="text-xs text-muted-foreground">
        {operating.complete ? "—" : "经营或成本待核对"}
      </span>
    )
  }
  return (
    <div className="space-y-1">
      <OrderIdDetails label="成本待核对订单" ids={operating.unknownCostOrderIds} />
      <OrderIdDetails label="收入待核对订单" ids={operating.revenueReviewOrderIds} />
      <OrderIdDetails
        label="积分退还待核对订单"
        ids={operating.pointsRefundReviewOrderIds}
      />
      <OrderIdDetails
        label="推荐分佣待核对订单"
        ids={operating.unknownReferralOrderIds}
      />
      <OrderIdDetails
        label="续单奖励待核对记录"
        ids={operating.invalidContinuationRewardIds}
      />
      {operating.salaryUnconfirmedMonths.length > 0 && (
        <p className="text-xs text-muted-foreground">
          门店薪资待确认月份：{operating.salaryUnconfirmedMonths.join("、")}
        </p>
      )}
    </div>
  )
}

function FeePending({ store }: { store: PlatformServiceFeeStore }) {
  const fees = store.fees
  if (!fees) {
    return (
      <span className="text-xs text-muted-foreground">
        {store.status === "NOT_INITIALIZED" ? "门店未初始化" : "费用数据未读取"}
      </span>
    )
  }
  const partial: string[] = []
  if (
    fees.accruedCoinHundredths === null &&
    fees.verifiedAccruedCoinHundredths !== null
  ) {
    partial.push(
      `已核计提 ${formatLedgerFeeCoins(fees.verifiedAccruedCoinHundredths, fees.coinUnitsPerCoin)}`,
    )
  }
  if (
    fees.reversedCoinHundredths === null &&
    fees.verifiedReversedCoinHundredths !== null
  ) {
    partial.push(
      `已核冲回 ${formatLedgerFeeCoins(fees.verifiedReversedCoinHundredths, fees.coinUnitsPerCoin)}`,
    )
  }
  const hasRows =
    fees.snapshotChanged ||
    fees.pendingAccrualOrderIds.length > 0 ||
    fees.pendingRefundOrderIds.length > 0 ||
    partial.length > 0
  if (!hasRows) return <span className="text-muted-foreground">—</span>
  return (
    <div className="space-y-1">
      {fees.snapshotChanged && (
        <p className="text-xs text-muted-foreground">扫描期间数据变化，待重新核对</p>
      )}
      <OrderIdDetails
        label="待核对计提订单"
        ids={fees.pendingAccrualOrderIds}
      />
      <OrderIdDetails
        label="待核对冲回订单"
        ids={fees.pendingRefundOrderIds}
      />
      {partial.map((item) => (
        <p key={item} className="text-xs text-muted-foreground">
          {item}
        </p>
      ))}
    </div>
  )
}

function SalaryBlock({ ledger }: { ledger: PlatformLedgerReport }) {
  const closed = ledger.platformSalaryPeriodClosed
  return (
    <section className="space-y-2" aria-label="平台公共工资">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">平台公共工资</h3>
        <Status
          value={closed ? "VERIFIED" : "REVIEW"}
          label={closed ? "已关账" : "待核对"}
          tone={closed ? "success" : "warning"}
        />
      </div>
      <dl className="flex flex-wrap gap-x-8 gap-y-2 text-sm">
        <Metric
          label="公共工资（含补发）"
          value={formatLedgerMoney(ledger.platformSalaryConfirmedFen)}
        />
        <Metric
          label="其中补发"
          value={formatLedgerMoney(ledger.platformSalarySupplementFen)}
        />
      </dl>
      <p className="text-xs text-muted-foreground">
        仅计入平台总成本一次，不分摊门店；补发已包含在公共工资内，不重复计入。
      </p>
      {!closed && (
        <p role="status" className="text-xs text-muted-foreground">
          未关账时公共工资仅含已确认部分与已登记补发，待确认人员未计入。
        </p>
      )}
      {!ledger.platformSalaryRosterRecorded && (
        <p role="status" className="text-xs text-muted-foreground">
          本月应发名单未登记。
        </p>
      )}
      <AccountIdDetails
        label="待配置方案"
        ids={ledger.platformSalaryMissingPlans}
      />
      <AccountIdDetails
        label="待确认工资"
        ids={ledger.platformSalaryUnconfirmedAccounts}
      />
    </section>
  )
}

function OperatingTable({ stores }: { stores: PlatformLedgerStore[] }) {
  return (
    <div className="overflow-hidden rounded-lg border">
      <Table aria-label="门店经营">
        <TableHeader>
          <TableRow>
            <TableHead scope="col">门店</TableHead>
            <TableHead scope="col">经营状态</TableHead>
            <TableHead scope="col" className="text-right">付款消费</TableHead>
            <TableHead scope="col" className="text-right">退款</TableHead>
            <TableHead scope="col" className="text-right">净消费</TableHead>
            <TableHead scope="col" className="text-right">经营成本</TableHead>
            <TableHead scope="col" className="text-right">经营利润</TableHead>
            <TableHead scope="col">待核对</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {stores.length === 0 && (
            <TableRow>
              <TableCell colSpan={8} className="text-muted-foreground">
                当前授权范围内暂无俱乐部。
              </TableCell>
            </TableRow>
          )}
          {stores.map((store) => {
            const meta = ledgerStoreMeta(store.status)
            const operating = store.operating
            return (
              <TableRow key={store.slug}>
                <TableCell className="whitespace-normal">
                  <span className="font-medium">{store.name}</span>
                  <span className="block font-mono text-xs text-muted-foreground">
                    {store.slug}
                  </span>
                </TableCell>
                <TableCell>
                  <Status
                    value={store.status}
                    label={meta.label}
                    tone={meta.tone}
                  />
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {operating
                    ? formatLedgerMoney(operating.paidConsumptionFen)
                    : "未读取"}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {operating
                    ? formatLedgerMoney(operating.refundedConsumptionFen)
                    : "未读取"}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {operating
                    ? formatLedgerMoney(operating.netConsumptionFen)
                    : "未读取"}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {operating
                    ? formatLedgerMoney(operating.totalCostFen)
                    : "未读取"}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {operating ? formatLedgerMoney(operating.profitFen) : "未读取"}
                </TableCell>
                <TableCell className="align-top whitespace-normal">
                  <OperatingPending row={store} />
                </TableCell>
              </TableRow>
            )
          })}
        </TableBody>
      </Table>
    </div>
  )
}

function FeeTable({ report }: { report: PlatformServiceFeeReport }) {
  return (
    <div className="overflow-hidden rounded-lg border">
      <Table aria-label="门店服务费">
        <TableHeader>
          <TableRow>
            <TableHead scope="col">门店</TableHead>
            <TableHead scope="col">服务费状态</TableHead>
            <TableHead scope="col" className="text-right">计提（店币）</TableHead>
            <TableHead scope="col" className="text-right">冲回（店币）</TableHead>
            <TableHead scope="col" className="text-right">净费额（店币）</TableHead>
            <TableHead scope="col">待核对</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {report.stores.length === 0 && (
            <TableRow>
              <TableCell colSpan={6} className="text-muted-foreground">
                当前授权范围内暂无门店。
              </TableCell>
            </TableRow>
          )}
          {report.stores.map((store) => {
            const meta = feeStoreMeta(store.status)
            const fees = store.fees
            return (
              <TableRow key={store.slug}>
                <TableCell className="whitespace-normal">
                  <span className="font-medium">{store.name}</span>
                  <span className="block font-mono text-xs text-muted-foreground">
                    {store.slug}
                  </span>
                </TableCell>
                <TableCell>
                  <Status
                    value={store.status}
                    label={meta.label}
                    tone={meta.tone}
                  />
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {fees
                    ? formatLedgerFeeCoins(
                        fees.accruedCoinHundredths,
                        fees.coinUnitsPerCoin,
                      )
                    : "未读取"}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {fees
                    ? formatLedgerFeeCoins(
                        fees.reversedCoinHundredths,
                        fees.coinUnitsPerCoin,
                      )
                    : "未读取"}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {fees
                    ? formatLedgerFeeCoins(
                        fees.netCoinHundredths,
                        fees.coinUnitsPerCoin,
                      )
                    : "未读取"}
                </TableCell>
                <TableCell className="align-top whitespace-normal">
                  <FeePending store={store} />
                </TableCell>
              </TableRow>
            )
          })}
        </TableBody>
      </Table>
    </div>
  )
}

function ServiceFeeBlock({ report }: { report: PlatformServiceFeeReport }) {
  const meta = feeReportMeta(report.status)
  return (
    <section className="space-y-2" aria-label="平台服务费">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">平台服务费（按优惠前原价 1%）</h3>
        <Status value={report.status} label={meta.label} tone={meta.tone} />
      </div>
      <dl className="flex flex-wrap gap-x-8 gap-y-2 text-sm">
        <Metric
          label="计提（店币）"
          value={formatLedgerFeeCoins(
            report.accruedCoinHundredths,
            report.coinUnitsPerCoin,
          )}
        />
        <Metric
          label="冲回（店币）"
          value={formatLedgerFeeCoins(
            report.reversedCoinHundredths,
            report.coinUnitsPerCoin,
          )}
        />
        <Metric
          label="净额（店币）"
          value={formatLedgerFeeCoins(
            report.netCoinHundredths,
            report.coinUnitsPerCoin,
          )}
        />
      </dl>
      <p className="text-xs text-muted-foreground">
        服务费按店币向下取整展示，不与人民币金额合并；合计按原始金额汇总后取整，可能与各店显示值之和不同；待核对金额不按 0 计。
      </p>
      <FeeTable report={report} />
    </section>
  )
}

function LedgerBody({ ledger }: { ledger: PlatformLedgerReport }) {
  return (
    <div className="space-y-4">
      <dl className="flex flex-wrap gap-x-8 gap-y-3 border-y py-3 text-sm">
        <Metric
          label="平台总成本（人民币）"
          value={formatLedgerMoney(ledger.totalCostFen)}
        />
        <Metric
          label="平台利润（人民币）"
          value={formatLedgerMoney(ledger.profitFen)}
        />
        <Metric
          label="平台 ROI"
          value={formatLedgerRatio(ledger.roi, ledger.complete)}
        />
        <Metric
          label="平台服务费净额（店币）"
          value={formatLedgerFeeCoins(
            ledger.platformServiceFee.netCoinHundredths,
            ledger.platformServiceFee.coinUnitsPerCoin,
          )}
        />
      </dl>
      {!ledger.complete && (
        <p role="status" className="text-xs text-muted-foreground">
          总成本、利润与 ROI 存在待核对项，不按 0 计。
        </p>
      )}
      {!platformLedgerScopeMatches(ledger) && (
        <p role="status" className="text-xs text-muted-foreground">
          门店经营与服务费返回的门店范围不一致，请分别核对。
        </p>
      )}
      <SalaryBlock ledger={ledger} />
      <section className="space-y-2" aria-label="门店经营">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-sm font-semibold">门店经营（人民币）</h3>
          <span className="text-xs text-muted-foreground">
            门店经营不含平台公共工资。
          </span>
        </div>
        <OperatingTable stores={ledger.stores} />
      </section>
      <ServiceFeeBlock report={ledger.platformServiceFee} />
    </div>
  )
}

function ServiceFeeBody({ fee }: { fee: PlatformServiceFeeReport }) {
  return (
    <div className="space-y-3">
      <p role="status" className="text-xs text-muted-foreground">
        当前账号仅获授权查看平台授权门店的 1% 服务费，不展示平台总账与公共工资。
      </p>
      <ServiceFeeBlock report={fee} />
    </div>
  )
}

export function PlatformLedger({ profile }: { profile: PlatformProfile }) {
  const monthInputId = useId()
  const monthHelpId = useId()
  const access = platformLedgerAccess(profile)
  const session = platformSession()
  const sessionMatches = !!session && session.profile.id === profile.id
  const sessionId = session?.sessionId ?? ""
  const grantKey = profile.grants
    .map((grant) => `${grant.role}:${grant.scope_slug}`)
    .sort()
    .join("|")
  const [monthInput, setMonthInput] = useState<string>(currentMonth)
  const month = validLedgerMonth(monthInput) ? monthInput : ""
  const monthValid = month !== ""

  const read = useLoad<LedgerLoad>(
    async (): Promise<LedgerLoad> => {
      if (access === "none") {
        return {
          kind: "denied",
          message: "当前平台账号没有平台总账或服务费查看权限。",
        }
      }
      if (!session || session.profile.id !== profile.id) {
        return {
          kind: "session",
          message: "平台登录状态已失效，请重新登录后核对。",
        }
      }
      if (!month) return { kind: "idle" }
      const requestAccess = access
      const startedSessionId = session.sessionId
      try {
        const raw = await platformRequest<unknown>(
          ledgerRequestPath(requestAccess, month),
        )
        const current = platformSession()
        if (
          !current ||
          current.profile.id !== profile.id ||
          current.sessionId !== startedSessionId
        ) {
          return {
            kind: "session",
            message: "平台登录状态已变化，请重新进入后核对。",
          }
        }
        if (requestAccess === "ledger") {
          return { kind: "ledger", ledger: parsePlatformLedger(raw, month) }
        }
        return {
          kind: "service-fees",
          fee: parsePlatformServiceFeeReport(raw, month),
        }
      } catch (cause) {
        if (
          cause instanceof PlatformRequestError &&
          (cause.status === 403 || cause.status === 401)
        ) {
          return {
            kind: "denied",
            message: `${cause.message || "平台授权已失效"}；已清除本页数据。`,
          }
        }
        if (cause instanceof PlatformSessionError) {
          return { kind: "session", message: cause.message }
        }
        throw cause
      }
    },
    [access, profile.id, sessionId, grantKey, month],
  )

  const title =
    access === "ledger"
      ? "平台总账"
      : access === "service-fees"
        ? "平台服务费"
        : "平台收支与服务费"

  if (access === "none") {
    return (
      <section className="min-w-0 space-y-3" aria-label={title}>
        <p role="alert" className="text-sm text-destructive">
          当前平台账号没有平台总账或服务费查看权限。
        </p>
      </section>
    )
  }

  if (!sessionMatches) {
    return (
      <section className="min-w-0 space-y-3" aria-label={title}>
        <p role="alert" className="text-sm text-destructive">
          平台登录状态已失效，请重新登录后核对。
        </p>
      </section>
    )
  }

  const result = read.data
  if (result && (result.kind === "denied" || result.kind === "session")) {
    return (
      <section className="min-w-0 space-y-3" aria-label={title}>
        <p role="alert" className="text-sm text-destructive">
          {result.message}
        </p>
      </section>
    )
  }

  const hasSnapshot =
    result?.kind === "ledger" || result?.kind === "service-fees"

  return (
    <section
      className="min-w-0 space-y-4"
      aria-label={title}
      aria-busy={read.loading || undefined}
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <form
          className="flex items-center gap-2"
          onSubmit={(event) => {
            event.preventDefault()
            if (!monthValid || read.loading) return
            void read.reload()
          }}
        >
          <label
            className="text-sm text-muted-foreground"
            htmlFor={monthInputId}
          >
            查询月份
          </label>
          <Input
            id={monthInputId}
            type="month"
            className="w-40"
            value={monthInput}
            aria-invalid={!monthValid}
            aria-describedby={!monthValid ? monthHelpId : undefined}
            onChange={(event) => setMonthInput(event.target.value)}
          />
          <Button
            type="submit"
            variant="outline"
            disabled={!monthValid || read.loading}
          >
            查询
          </Button>
        </form>
        {result?.kind === "ledger" && (
          <>
            <Status
              value={result.ledger.complete ? "VERIFIED" : "REVIEW"}
              label={
                result.ledger.complete ? "总账合计已核对" : "总账合计待核对"
              }
              tone={result.ledger.complete ? "success" : "warning"}
            />
            <span className="text-xs text-muted-foreground">
              {result.ledger.month} · 人民币 CNY
            </span>
          </>
        )}
        {result?.kind === "service-fees" && (
          <Status
            value={result.fee.status}
            label={feeReportMeta(result.fee.status).label}
            tone={feeReportMeta(result.fee.status).tone}
          />
        )}
      </div>
      {!monthValid && (
        <p id={monthHelpId} role="status" className="text-xs text-muted-foreground">
          请选择查询月份（YYYY-MM）。
        </p>
      )}
      {monthValid && (
        <>
          {read.error && (
            <ReadErrorNotice
              error={read.error}
              retry={() => void read.reload()}
              hasSnapshot={hasSnapshot}
            />
          )}
          {read.loading && hasSnapshot && (
            <p role="status" className="text-xs text-muted-foreground">
              正在刷新当前月份数据…
            </p>
          )}
          {read.loading && !hasSnapshot && !read.error && (
            <p role="status" className="text-sm text-muted-foreground">
              正在读取{access === "ledger" ? "平台总账" : "服务费"}…
            </p>
          )}
          {result?.kind === "ledger" && <LedgerBody ledger={result.ledger} />}
          {result?.kind === "service-fees" && <ServiceFeeBody fee={result.fee} />}
        </>
      )}
    </section>
  )
}
