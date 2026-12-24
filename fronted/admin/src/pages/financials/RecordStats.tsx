import { HUNDREDTH_COIN_UNIT, coinUnit } from "@pilot/shared"
import type { ReactNode } from "react"
import type { Row } from "@/components/business"
import {
  ArrowDownLeft,
  ArrowLeftRight,
  ArrowUpRight,
  Banknote,
  CircleMinus,
  Gift,
  Medal,
  ReceiptText,
  WalletCards,
  type LucideIcon,
} from "@/components/ui/icons"
import { rmb as financialRmb } from "@/lib/payroll"
import { coinHundredthsTotal, displayCoin, readAmountTotal } from "./FinancialShared"
import type { RecordKind } from "./RecordColumns"

export const RECORD_PAGE_META: Record<
  RecordKind,
  {
    title: string
    tag: string
    description: string
    policyTitle: string
    policyBody: string
    tableTitle: string
    skeleton: "transactions" | "recharges" | "disposes"
  }
> = {
  transactions: {
    title: "资金流水",
    tag: "只读审计",
    description: "按账户、流水类型或关联订单核对余额变动。",
    policyTitle: "冻结与解冻不是普通收支",
    policyBody:
      "本页净变动不等于门店经营收入。冻结或解冻需核对可用与冻结余额，冲正需追溯原流水。失败记录不计入收支。",
    tableTitle: "资金变动明细",
    skeleton: "transactions",
  },
  "recharge-records": {
    title: "充值记录",
    tag: "只读台账",
    description: "按账户或完整收款流水号核对客服确认的到账记录。",
    policyTitle: "实收、赠送与到账分口径核对",
    policyBody:
      "实收人民币不等同到账虚拟币。合计到账由实充和赠送组成，缺失凭证不会使用其他记录代替。",
    tableTitle: "充值与赠送明细",
    skeleton: "recharges",
  },
  "dispose-records": {
    title: "奖惩记录",
    tag: "只读台账",
    description: "查看奖励、处罚及经办记录。",
    policyTitle: "记录与钱包同步留痕",
    policyBody:
      "本页为已发生记账的只读审计记录；新增奖惩从陪玩档案发起，并单独确认记账内容。",
    tableTitle: "陪玩奖惩明细",
    skeleton: "disposes",
  },
}

type RecordStat = {
  label: string
  value: ReactNode
  unit?: string
  note: string
  icon: LucideIcon
  tone?: string
}

export function buildRecordStats({
  kind,
  hasData,
  rows,
  total,
}: {
  kind: RecordKind
  hasData: boolean
  rows: Row[]
  total: number
}): RecordStat[] {
  const successful = rows.filter((row) => row.status === "SUCCESS")
  const income =
    coinHundredthsTotal(
      successful.filter((row) => Number(row.amount) > 0),
      "amount",
    ) ?? 0
  const expense = -(
    coinHundredthsTotal(
      successful.filter((row) => Number(row.amount) < 0),
      "amount",
    ) ?? 0
  )
  const reward =
    coinHundredthsTotal(
      rows.filter((row) => row.dispose_type === "REWARD"),
      "amount",
    ) ?? 0
  const penalty =
    coinHundredthsTotal(
      rows.filter((row) => row.dispose_type === "PENALTY"),
      "amount",
    ) ?? 0
  const snapshot = (value: ReactNode) => (hasData ? value : "—")
  const amountSnapshot = (value: ReactNode, key = "amount") =>
    hasData && readAmountTotal(rows, key) != null ? value : "—"

  if (kind === "transactions") {
    return [
      {
        label: "本页记录",
        value: snapshot(rows.length),
        unit: "笔",
        note: `符合条件共 ${hasData ? total : "—"} 笔`,
        icon: ReceiptText,
      },
      {
        label: "本页成功流入",
        value: amountSnapshot("+" + displayCoin(income, HUNDREDTH_COIN_UNIT)),
        unit: coinUnit(),
        note: "仅本页成功记录",
        icon: ArrowUpRight,
        tone: "text-success",
      },
      {
        label: "本页成功流出",
        value: amountSnapshot(displayCoin(-expense, HUNDREDTH_COIN_UNIT)),
        unit: coinUnit(),
        note: "仅本页成功记录",
        icon: ArrowDownLeft,
      },
      {
        label: "本页净变动",
        value: amountSnapshot(
          (income >= expense ? "+" : "") + displayCoin(income - expense, HUNDREDTH_COIN_UNIT),
        ),
        unit: coinUnit(),
        note: "不等于平台经营收入",
        icon: ArrowLeftRight,
      },
    ]
  }
  if (kind === "recharge-records") {
    return [
      {
        label: "本页充值记录",
        value: snapshot(rows.length),
        unit: "笔",
        note: `符合条件共 ${hasData ? total : "—"} 笔`,
        icon: ReceiptText,
      },
      {
        label: "本页实收人民币",
        value: snapshot(financialRmb(readAmountTotal(rows, "paid_fen"))),
        note: "实际收款与虚拟币分开核对",
        icon: Banknote,
      },
      {
        label: "本页充值赠送",
        value: snapshot(
          displayCoin(coinHundredthsTotal(rows, "gift_amount"), HUNDREDTH_COIN_UNIT),
        ),
        unit: coinUnit(),
        note: "独立关联赠送流水",
        icon: Gift,
      },
      {
        label: "本页合计到账",
        value: amountSnapshot(
          "+" +
            displayCoin(
              coinHundredthsTotal(rows, "total_amount"),
              HUNDREDTH_COIN_UNIT,
            ),
          "total_amount",
        ),
        unit: coinUnit(),
        note: "实充与赠送的内部账务合计",
        icon: WalletCards,
        tone: "text-success",
      },
    ]
  }
  return [
    {
      label: "本页奖惩记录",
      value: snapshot(rows.length),
      unit: "笔",
      note: `符合条件共 ${hasData ? total : "—"} 笔`,
      icon: ReceiptText,
    },
    {
      label: "本页奖励",
      value: amountSnapshot("+" + displayCoin(reward, HUNDREDTH_COIN_UNIT)),
      unit: coinUnit(),
      note: "正向钱包记账",
      icon: Medal,
      tone: "text-success",
    },
    {
      label: "本页处罚",
      value: amountSnapshot(displayCoin(-penalty, HUNDREDTH_COIN_UNIT)),
      unit: coinUnit(),
      note: "负向钱包记账",
      icon: CircleMinus,
      tone: "text-destructive",
    },
    {
      label: "本页净变动",
      value: amountSnapshot(
        (reward >= penalty ? "+" : "") + displayCoin(reward - penalty, HUNDREDTH_COIN_UNIT),
      ),
      unit: coinUnit(),
      note: "仅为本页记录合计",
      icon: ArrowLeftRight,
    },
  ]
}
