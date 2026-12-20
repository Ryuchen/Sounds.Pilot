import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@pilot/shared/ui"
import { COIN_UNIT, HUNDREDTH_COIN_UNIT, type CoinUnitsPerCoin } from "@pilot/shared"
import type { ReactNode } from "react"
import {
  Field,
  PageHeader as SharedPageHeader,
  type FormField,
  type Row,
} from "@/components/business"
import { DataValue } from "@/components/page-data-state"
import type { LucideIcon } from "@/components/ui/icons"
import { amountToPilotCoin } from "@/lib/format"
import { hasMoneyAmount } from "@/lib/payroll"

// Missing money fields are unknown, including within an otherwise readable row.
export const displayCoin = (value: unknown, units?: CoinUnitsPerCoin) =>
  hasMoneyAmount(value) ? amountToPilotCoin(Number(value), units) : "—"

export const readAmountTotal = (rows: Row[], key: string) =>
  rows.every((row) => hasMoneyAmount(row[key]))
    ? rows.reduce((sum, row) => sum + Number(row[key]), 0)
    : undefined

export const coinHundredthsTotal = (rows: Row[], key: string) =>
  rows.every((row) => hasMoneyAmount(row[key]))
    ? rows.reduce(
        (sum, row) =>
          sum + Number(row[key]) * (HUNDREDTH_COIN_UNIT / (row.coin_units_per_coin ?? COIN_UNIT)),
        0,
      )
    : undefined

export function FilterFields({
  fields,
  value,
  onChange,
}: {
  fields: FormField[]
  value: Row
  onChange: (value: Row) => void
}) {
  return (
    <>
      {fields.map((field) => (
        <Field
          key={field.key}
          field={field}
          value={value[field.key]}
          onChange={(next) => onChange({ ...value, [field.key]: next })}
        />
      ))}
    </>
  )
}

export function FinancialHeader(props: {
  title: string
  description?: string
  children?: ReactNode
  tone?: "plain" | "feature"
  tag?: string
  metrics?: Array<{ label: string; value: ReactNode }>
  metricsColumns?: number
  filters?: ReactNode
  filterDescription?: string
}) {
  return <SharedPageHeader {...props} tone="feature" />
}

export function FinancialStats({
  items,
  wallet = false,
  columns = 4,
  snapshotAvailable,
}: {
  snapshotAvailable?: boolean
  items: Array<{
    label: string
    value: ReactNode
    unit?: string
    note: string
    icon: LucideIcon
    tone?: string
  }>
  wallet?: boolean
  columns?: number
}) {
  if (wallet)
    return (
      <section
        className="fin-stat-grid fin-wallet-stats"
        style={{ gridTemplateColumns: `repeat(${columns}, minmax(0, 1fr))` }}
      >
        {items.map((item) => (
          <Card key={item.label} className="fin-wallet-stat gap-0 py-4">
            <CardContent>
              <div>
                <p className="fin-wallet-stat-label">{item.label}</p>
                <p className={"fin-wallet-stat-amount " + (item.tone || "")}>
                  <DataValue known={snapshotAvailable}>{item.value}</DataValue>
                  {item.unit && <span>{item.unit}</span>}
                </p>
                <p className="fin-wallet-stat-note">{item.note}</p>
              </div>
              <span className="fin-wallet-stat-icon">
                <item.icon size={16} />
              </span>
            </CardContent>
          </Card>
        ))}
      </section>
    )
  return (
    <dl
      className={"fin-stat-grid" + (wallet ? " fin-wallet-stats" : "")}
      style={{ gridTemplateColumns: `repeat(${columns}, minmax(0, 1fr))` }}
    >
      {items.map((item) => (
        <div key={item.label}>
          <div>
            <dt>{item.label}</dt>
            <item.icon className={item.tone || "text-primary"} size={16} />
          </div>
          <dd className={item.tone}>
            <DataValue known={snapshotAvailable}>{item.value}</DataValue>
            {item.unit && <span>{item.unit}</span>}
          </dd>
          <p>{item.note}</p>
        </div>
      ))}
    </dl>
  )
}

export function FinancialSection({
  title,
  description,
  icon: Icon,
  action,
  children,
  className = "",
}: {
  title: string
  description?: ReactNode
  icon?: LucideIcon
  action?: ReactNode
  children: ReactNode
  className?: string
}) {
  return (
    <Card className={"fin-section " + className}>
      <CardHeader>
        <div>
          <CardTitle>
            {Icon && <Icon size={16} />}
            {title}
          </CardTitle>
          {description && <CardDescription>{description}</CardDescription>}
        </div>
        {action}
      </CardHeader>
      <CardContent>{children}</CardContent>
    </Card>
  )
}
