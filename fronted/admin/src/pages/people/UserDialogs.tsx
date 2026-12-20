import { ApiError, coinUnit } from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
import { useId, useState } from "react"
import { toast } from "sonner"
import { request } from "@/api/request"
import {
  Details,
  Feedback,
  Field,
  MutationDialog,
  OptionPicker,
  useLoad,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import { Textarea } from "@/components/ui/textarea"
import { parseBossRetirementPreview } from "@/lib/boss-retirement"
import { amountToPilotCoin } from "@/lib/format"

export function UserEditor({
  row,
  onClose,
  onSaved,
}: {
  row: Row
  onClose: () => void
  onSaved: () => void
}) {
  const [form, setForm] = useState<Row>({ ...row })
  return (
    <MutationDialog
      title="编辑老板资料"
      description={`${row.nickname || row.username} · ${row.boss_no || row.id}。VIP 等级按已确认实销核定。`}
      onClose={onClose}
      onSubmit={async () => {
        if (
          !Number.isInteger(form.inviter_commission_rate) ||
          form.inviter_commission_rate < 0 ||
          form.inviter_commission_rate > 100
        )
          throw new Error("推荐返佣须为 0 到 100 的整数。")
        await request({
          url: `/users/${row.id}/`,
          method: "PATCH",
          data: {
            nickname: form.nickname,
            real_name: form.real_name,
            phone: form.phone,
            inviter: form.inviter || null,
            inviter_commission_rate: form.inviter_commission_rate,
            ...(form.boss_type !== row.boss_type
              ? { boss_type: form.boss_type || null }
              : {}),
          },
        })
        toast.success("资料已保存")
        onSaved()
      }}
    >
      <div className="grid grid-cols-2 gap-4">
        {[
          ["nickname", "昵称"],
          ["real_name", "姓名"],
          ["phone", "手机号"],
        ].map(([key = "", label = ""]) => (
          <Field
            key={key}
            field={{ key, label }}
            value={form[key]}
            onChange={(value) => setForm((old) => ({ ...old, [key]: value }))}
          />
        ))}
        <Field
          field={{
            key: "inviter_commission_rate",
            label: "推荐返佣（%）",
            type: "number",
            min: 0,
            max: 100,
            step: 1,
          }}
          value={form.inviter_commission_rate}
          onChange={(value) =>
            setForm((old) => ({ ...old, inviter_commission_rate: value }))
          }
        />
        <OptionPicker
          resource="users"
          endpoint="/users/"
          label="推荐人"
          value={form.inviter}
          onChange={(value) => setForm((old) => ({ ...old, inviter: value }))}
        />
        <OptionPicker
          resource="boss-types"
          label="老板分级"
          value={form.boss_type}
          onChange={(value) => setForm((old) => ({ ...old, boss_type: value }))}
        />
      </div>
    </MutationDialog>
  )
}

export function BossRetirement({
  row,
  onClose,
  onSaved,
}: {
  row: Row
  onClose: () => void
  onSaved: () => void
}) {
  const [reason, setReason] = useState("")
  const [confirmedToken, setConfirmedToken] = useState<string | null>(null)
  const reasonId = useId()
  const endpoint = `/users/${row.id}`
  const load = useLoad(async () => {
    const { data } = await request<unknown>({ url: `${endpoint}/retire-preview/` })
    return parseBossRetirementPreview(data, Number(row.id))
  }, [endpoint])
  const preview = load.loading || load.error ? null : load.data
  const facts = preview?.facts
  const canRetire = preview?.can_retire === true
  const confirmed =
    preview !== null && confirmedToken === preview.confirmation_token

  function refresh() {
    setConfirmedToken(null)
    void load.reload()
  }

  return (
    <MutationDialog
      title="退店清空业务权益"
      description={`${row.nickname || row.display_name || row.username} · #${row.id}`}
      onClose={onClose}
      submitVariant="destructive"
      submitText="确认退店清空"
      disabled={!canRetire || !confirmed || reason.trim().length < 2}
      onSubmit={async () => {
        if (!preview || !canRetire || !confirmed || reason.trim().length < 2)
          throw new Error("请先核对退店范围并确认")
        let result
        try {
          result = await request<{ business_cycle: number }>({
            url: `${endpoint}/retire/`,
            method: "POST",
            data: {
              reason: reason.trim(),
              confirm: true,
              confirmation_token: preview.confirmation_token,
            },
          })
        } catch (cause) {
          const error = cause instanceof ApiError ? cause : null
          if (
            error?.errorCode === "WALLET_BOOK_WRITE_PAUSED" ||
            error?.errorCode === "WALLET_BOOK_GATE_UNAVAILABLE"
          )
            throw cause
          refresh()
          if (!error || error.status === 0 || error.status >= 500) {
            throw new Error("退店结果待核对，请查看重新读取的老板状态", {
              cause,
            })
          }
          throw cause
        }
        if (result.data?.business_cycle !== preview.facts.business_cycle + 1) {
          refresh()
          throw new Error("退店回执待核对，请查看重新读取的老板状态")
        }
        toast.success("退店清空已完成")
        onSaved()
      }}
    >
      {load.loading && (
        <p className="text-sm text-muted-foreground">正在核对退店范围…</p>
      )}
      <Feedback message={load.error} />
      {load.error && (
        <Button type="button" variant="outline" onClick={refresh}>
          重试
        </Button>
      )}
      {preview && facts && (
        <>
          <p className="text-sm">
            退店会清空下列权益，历史订单、资金流水和实付凭证仍可查询。
          </p>
          <Details
            data={{
              cycle: facts.business_cycle,
              balance: `${amountToPilotCoin(facts.wallet_balance, preview.coin_units_per_coin)} ${coinUnit()}`,
              frozen: `${amountToPilotCoin(facts.wallet_frozen, preview.coin_units_per_coin)} ${coinUnit()}`,
              points: `${new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 2 }).format(facts.points / 100)} 分`,
              tier:
                facts.boss_type_id == null
                  ? "无"
                  : row.boss_type === facts.boss_type_id && row.boss_type_name
                    ? row.boss_type_name
                    : `编号 ${facts.boss_type_id}`,
              coupons: `${facts.unused_coupons.length} 张`,
              makeup: `${facts.unused_makeup_cards.count} 张`,
              claims:
                facts.undelivered_claims
                  .map(({ name_snapshot }) => name_snapshot)
                  .join("、") || "无",
              tags:
                facts.active_tags.map(({ title }) => title).join("、") || "无",
              selected: `${facts.selected_tags.length} 项`,
              namings:
                facts.active_namings.map(({ title }) => title).join("、") ||
                "无",
            }}
            fields={[
              ["cycle", "当前在店周期"],
              ["balance", "钱包余额"],
              ["frozen", "冻结资金"],
              ["points", "将清零的积分余额"],
              ["tier", "将清空的老板分级"],
              ["coupons", "未使用券"],
              ["makeup", "本月未使用补签卡"],
              ["claims", "未交付权益"],
              ["tags", "有效标签"],
              ["selected", "已选标签"],
              ["namings", "生效冠名"],
            ]}
          />
          {facts.blocking_reasons.length > 0 && (
            <div className="space-y-2">
              <ul className="list-disc space-y-1 rounded-lg border border-destructive/30 bg-destructive/5 py-3 pl-8 pr-4 text-sm">
                {facts.blocking_reasons.map((message) => (
                  <li key={message}>{message}</li>
                ))}
              </ul>
              <Button type="button" variant="outline" onClick={refresh}>
                重新核对
              </Button>
            </div>
          )}
        </>
      )}
      {canRetire && (
        <>
          <div className="space-y-2">
            <Label htmlFor={reasonId}>退店原因</Label>
            <Textarea
              id={reasonId}
              value={reason}
              minLength={2}
              maxLength={500}
              required
              onChange={(event) => setReason(event.target.value)}
            />
          </div>
          <label className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              className="mt-1 size-4 accent-blue-600"
              checked={confirmed}
              required
              onChange={(event) =>
                setConfirmedToken(
                  event.target.checked
                    ? preview?.confirmation_token ?? null
                    : null,
                )
              }
            />
            已核对目标账号和清空范围，并向账号持有人说明
          </label>
        </>
      )}
    </MutationDialog>
  )
}
