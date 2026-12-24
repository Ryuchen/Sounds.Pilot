import { Link } from "react-router"
import { Percent, ShieldCheck, FileClock, RefreshCw } from "@/components/ui/icons"
import { Button } from "@/components/ui/button"
import { Status } from "@/components/Status"
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from "@pilot/shared/ui"
import { Label } from "@pilot/shared/ui"
import { useAdminAuth } from "@/lib/auth"
import { coinText } from "@pilot/shared"
import { AdminPageSkeleton } from "@/components/AdminPageSkeleton"
import { useState } from "react"
import { toast } from "sonner"
import {
  Feedback,
  Field,
  MutationDialog,
  useLoad,
  type Row,
} from "@/components/business"
import { request } from "@/api/request"
import { amountToCoinNumber, amountToPilotCoin, pilotCoinToAmount } from "@/lib/format"

export default function DefaultCommission({
  onClose,
}: {
  onClose: () => void
}) {
  const result = useLoad(
    async () => (await request<Row>({ url: "/config/commission" })).data
  )
  const [form, setForm] = useState<Row | null>(null)
  const [blocked, setBlocked] = useState(false)
  // 表单只记录用户改过的值；没改过就照服务端当前配置渲染。
  // 服务端换了数据（重新读取）时 edited 自然对不上，直接显示新数据，不要 effect 兜底。
  const savedForm: Row | null = result.data
    ? {
        commission_type: result.data.commission_type,
        rate: result.data.rate,
        fixed: amountToCoinNumber(result.data.commission_fixed),
      }
    : null
  const [editedFrom, setEditedFrom] = useState<Row | null>(null)
  const shownForm = form && editedFrom === savedForm ? form : savedForm
  const edit = (next: (old: Row) => Row) => {
    if (!savedForm) return
    setEditedFrom(savedForm)
    setForm(current => next(current ?? savedForm))
    setBlocked(false)
  }
  const auth = useAdminAuth(), locked = !savedForm || result.loading || !!result.error || blocked || !auth.hasPerm("report:audit")
  const dirty = !!savedForm && !!form && shownForm === form && (shownForm?.commission_type !== savedForm.commission_type || Number(shownForm?.rate) !== Number(savedForm.rate) || (shownForm?.commission_type === "FIXED" && Number(shownForm?.fixed) !== Number(savedForm.fixed)))
  return (
    <MutationDialog
      contentClassName="fin-commission-dialog sm:max-w-5xl"
      title="订单默认抽成"
      description={coinText("按比例或固定浪花设置默认抽成，后续新订单按适用规则生成快照，已有订单收益不变。")}
      onClose={onClose}
      disabled={locked || !dirty}
      readOnly={!auth.hasPerm("report:audit")}
      confirmDiscard
      submitText="保存默认配置"
      onSubmit={async () => {
        if (
          shownForm?.commission_type === "PERCENT" &&
          (!Number.isInteger(shownForm?.rate) || shownForm?.rate < 0 || shownForm?.rate > 100)
        )
          throw new Error("抽成比例须为 0–100 的整数。")
        const fixed = pilotCoinToAmount(shownForm?.fixed)
        if (
          shownForm?.commission_type === "FIXED" &&
          (!Number.isSafeInteger(fixed) ||
            fixed < 0 ||
            Math.abs(amountToCoinNumber(fixed) - Number(shownForm?.fixed)) > 1e-7)
        )
          throw new Error(coinText("固定抽成须为非负浪花，最多一位小数。"))
        try {
          await request({
            url: "/config/commission",
            method: "PUT",
            data: {
              commission_type: shownForm?.commission_type,
              commission_fixed: shownForm?.commission_type === "FIXED" ? fixed : 0,
              rate: shownForm?.rate,
            },
          })
          toast.success("默认抽成已保存")
        } catch (cause) {
          const status = (cause as { status?: number } | null)?.status
          if (!status || status >= 500) setBlocked(true)
          throw cause
        }
      }}
    >
      <Feedback
        variant={result.data ? "inline" : "panel"}
        message={result.error}
        retry={result.reload}
      />
      {blocked && (
        <Feedback
          message="保存结果未确认，请重新读取并核对当前配置。"
          retry={result.reload}
        />
      )}
      {result.loading && !result.data ? (
        <AdminPageSkeleton page="commission-config" />
      ) : (
        result.data && (
          <div className="space-y-4 fin-commission-body">
            <section className="fin-policy">
              <ShieldCheck size={16} />
              <div>
                <h2>默认配置按适用规则生效</h2>
                <p>商品、活动及业务专属规则优先，礼物使用独立规则；保存只影响后续适用订单，已有订单按自身分账快照结算。</p>
              </div>
            </section>
            <dl className="fin-commission-snapshot"><div><dt>已保存默认</dt><dd>{result.data.commission_type === "FIXED" ? `${amountToPilotCoin(result.data.commission_fixed)} ${coinText("浪花")}` : `${result.data.rate}%`}</dd></div><div><dt>旧手工报单保留比例</dt><dd>{result.data.rate}%</dd></div><div><dt>历史订单口径</dt><dd>分账快照</dd></div></dl>
            <div className="fin-form-split">
              <Card className="fin-section"><CardHeader><div><CardTitle><Percent size={16} />全局默认配置</CardTitle><CardDescription>当前读取的配置；多人修改时请重新核对后保存</CardDescription></div><Status label={!auth.hasPerm("report:audit") ? "只读权限" : dirty ? "有未保存修改" : "配置已读取"} tone={dirty ? "warning" : "muted"} readState={result.error ? "error" : result.loading ? "loading" : undefined} /></CardHeader><CardContent><fieldset disabled={locked} className="space-y-5"><div className="space-y-2"><Label>抽成方式</Label><div className="fin-commission-types" role="group" aria-label="订单默认抽成方式">{[["PERCENT", "百分比"], ["FIXED", "整单固定金额"]].map(([value, title]) => <Button key={value} type="button" variant={shownForm?.commission_type === value ? "secondary" : "ghost"} aria-pressed={shownForm?.commission_type === value} onClick={() => edit(old => ({ ...old, commission_type: value }))}>{title}</Button>)}</div></div>
                {shownForm?.commission_type === "FIXED" ? <Field field={{ key: "default-fixed", label: coinText("整单固定抽成（浪花）"), type: "number", min: 0, step: 0.1 }} value={shownForm?.fixed} onChange={value => edit(old => ({ ...old, fixed: value }))} /> : <Field field={{ key: "default-rate", label: "平台抽成（%）", type: "number", min: 0, max: 100, step: 1 }} value={shownForm?.rate} onChange={value => edit(old => ({ ...old, rate: value }))} />}
                <p className="text-xs leading-5 text-muted-foreground">{shownForm?.commission_type === "FIXED" ? "整笔订单仅扣一次，实际分摊以订单报价和分账快照为准。" : "比例范围为 0–100 的整数，实际派单仍核对业务适用规则。"}</p>
                <dl className="grid grid-cols-2 gap-3 rounded-xl border bg-muted/20 p-4 text-xs"><div><dt className="text-muted-foreground">旧手工报单默认比例</dt><dd className="mt-2 font-medium">{shownForm?.rate}% · {shownForm?.commission_type === "FIXED" ? "保留比例" : "与默认比例一致"}</dd></div><div><dt className="text-muted-foreground">生效范围</dt><dd className="mt-2 font-medium">后续适用订单 · 不回写历史</dd></div></dl>
              </fieldset></CardContent></Card>
              <Card className="fin-section">
                <CardHeader>
                  <div>
                    <CardTitle>
                      <FileClock size={16} />
                      规则与快照
                    </CardTitle>
                    <CardDescription>优先核对实际订单返回的命中规则</CardDescription>
                  </div>
                  <Button
                    variant="outline"
                    type="button"
                    onClick={result.reload}
                    disabled={result.loading}
                  >
                    <RefreshCw className={result.loading ? "animate-spin" : ""} size={16} />
                    重新读取配置
                  </Button>
                </CardHeader>
                <CardContent className="space-y-4">
                  <div className="divide-y">
                    {[
                      ["历史订单", "保留订单已有分账快照，不读取新默认值回写。"],
                      ["礼物与专属业务", "使用各自适用规则，不按本页默认值推测收益。"],
                      ["全局默认", "未命中优先规则时使用；以真实派单报价为准。"],
                    ].map(([title, text]) => (
                      <section className="py-3 first:pt-0 last:pb-0" key={title}>
                        <h3 className="text-sm font-semibold">{title}</h3>
                        <p className="mt-2 text-xs leading-5 text-muted-foreground">{text}</p>
                      </section>
                    ))}
                  </div>
                  <div className="flex items-center justify-between gap-3 border-t pt-4">
                    <p className="text-xs leading-5 text-muted-foreground">
                      实际派单报价需选择老板、服务与陪玩，具体适用规则以真实报价为准。
                    </p>
                    {auth.hasPerm("order:view") && (
                      <Button asChild variant="outline">
                        <Link to="/orders">查看订单</Link>
                      </Button>
                    )}
                  </div>
                </CardContent>
              </Card>
            </div>
          </div>
        )
      )}
    </MutationDialog>
  )
}
