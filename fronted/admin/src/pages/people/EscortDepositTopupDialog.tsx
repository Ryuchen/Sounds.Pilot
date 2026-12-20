import { formatRmb, parseRmbFen } from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
import { useState } from "react"
import { toast } from "sonner"
import { request, requestId } from "@/api/request"
import { Feedback, MutationDialog, useLoad, type Row } from "@/components/business"
import PrivateImage from "@/components/PrivateImage"
import { Input } from "@/components/ui/input"
import { Textarea } from "@/components/ui/textarea"
import { formatDateTime } from "@/lib/format"
import { extractErrorStatus } from "./people-helpers"

export function CashDepositTopup({
  row,
  onClose,
  onSaved,
}: {
  row: Row
  onClose: () => void
  onSaved: () => void
}) {
  const [amount, setAmount] = useState("")
  const [reason, setReason] = useState("")
  const [reference, setReference] = useState("")
  const [proof, setProof] = useState<File | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const [intent] = useState(() => requestId("cash-deposit"))
  const records = useLoad(
    async () =>
      (await request<Row[]>({ url: `/escorts/${row.id}/deposit-topups/` }))
        .data,
    [row.id],
  )
  return (
    <MutationDialog
      title="登记线下现金押金补差"
      onClose={onClose}
      disabled={
        !confirmed ||
        unknown ||
        !amount ||
        !reason.trim() ||
        (!reference.trim() && !proof)
      }
      description={`${row.display_name} · 当前已缴 ¥${formatRmb(row.deposit_paid)}，目标 ¥${formatRmb(row.effective_deposit_required ?? row.deposit_required)}。请先核验实际收款。`}
      onSubmit={async () => {
        const raw = parseRmbFen(amount)
        if (!raw)
          throw new Error("请输入大于零的人民币金额，最多两位小数。")
        const data = new FormData()
        data.append("amount", String(raw))
        data.append("reason", reason.trim())
        data.append("reference", reference.trim())
        data.append("client_request_id", intent)
        if (proof) data.append("proof_image", proof)
        try {
          await request({
            url: `/escorts/${row.id}/deposit-topups/`,
            method: "POST",
            data,
          })
        } catch (cause: unknown) {
          const status = extractErrorStatus(cause)
          if (!status || status >= 500 || status === 408) setUnknown(true)
          throw cause
        }
        toast.success("押金补差已登记")
        onSaved()
      }}
    >
      <div className="grid gap-4 sm:grid-cols-2">
        <div className="space-y-2">
          <Label htmlFor="cash-deposit-amount">实收金额（人民币元）</Label>
          <Input
            id="cash-deposit-amount"
            type="number"
            min="0.01"
            step="0.01"
            value={amount}
            onChange={(e) => {
              setAmount(e.target.value)
              setConfirmed(false)
            }}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="cash-deposit-reference">收款凭据编号</Label>
          <Input
            id="cash-deposit-reference"
            value={reference}
            onChange={(e) => {
              setReference(e.target.value)
              setConfirmed(false)
            }}
          />
        </div>
      </div>
      <div className="space-y-2">
        <Label htmlFor="cash-deposit-proof">
          凭证图片（与编号至少提供一项）
        </Label>
        <Input
          id="cash-deposit-proof"
          type="file"
          accept="image/png,image/jpeg,image/webp"
          onChange={(e) => {
            setProof(e.target.files?.[0] || null)
            setConfirmed(false)
          }}
        />
      </div>
      <div className="space-y-2">
        <Label htmlFor="cash-deposit-reason">登记原因</Label>
        <Textarea
          id="cash-deposit-reason"
          value={reason}
          onChange={(e) => {
            setReason(e.target.value)
            setConfirmed(false)
          }}
        />
      </div>
      <label className="flex items-start gap-2 text-sm">
        <input
          type="checkbox"
          checked={confirmed}
          onChange={(e) => setConfirmed(e.target.checked)}
        />
        已核验本店陪玩身份、线下收款金额及凭据。
      </label>
      {unknown && (
        <Feedback message="登记结果未确认，请关闭后重新查看补差记录，避免重复登记。" />
      )}
      <div className="space-y-2">
        <h3 className="font-semibold">最近现金押金登记</h3>
        <Feedback message={records.error} retry={records.reload} />
        {records.loading && <p className="text-sm">正在读取记录…</p>}
        {records.data?.map((item: Row) => (
          <div key={item.id} className="rounded-md border p-3 text-sm">
            <p>
              {item.kind_label} · ¥{formatRmb(item.amount)} ·{" "}
              {formatDateTime(item.created_at)} · {item.operator_name}
            </p>
            <p>
              {item.reason}
              {item.reference ? ` · 凭据 ${item.reference}` : ""}
            </p>
            {item.proof_image_url && (
              <PrivateImage
                urls={[item.proof_image_url]}
                label="现金押金补差凭证"
              />
            )}
            {item.registration_id && (
              <p className="text-xs text-muted-foreground">
                入驻凭证保存在注册审核记录 #{item.registration_id}。
              </p>
            )}
          </div>
        ))}
        {records.data && !records.data.length && (
          <p className="text-sm text-muted-foreground">暂无现金押金登记</p>
        )}
      </div>
    </MutationDialog>
  )
}
