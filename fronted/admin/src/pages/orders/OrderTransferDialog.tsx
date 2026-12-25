import { HUNDREDTH_COIN_UNIT } from "@pilot/shared"
import { Label } from "@pilot/shared/ui"
import { useRef, useState } from "react"
import { toast } from "sonner"
import { request, requestId, reviewedFundRequest } from "@/api/request"
import { Feedback, MutationDialog, type Row } from "@/components/business"
import { Textarea } from "@/components/ui/textarea"
import {
  LegacyMinimumReviewSection,
  TransferProviderRowCard,
} from "./OrderTransferFormParts"
import {
  isUnknownNetworkOrServerError,
  pendingTransfer,
  transferPath,
} from "./order-helpers"
import {
  buildInitialTransferRows,
  buildTransferBasePayload,
  validateTransferInputs,
  validateTransferLatestSnapshot,
} from "./order-transfer-helpers"

export function TransferDialog({
  order,
  onClose,
  onSaved,
}: {
  order: Row
  onClose: () => void
  onSaved: () => void
}) {
  const beforeStart = order.status === "GRABBED"
  const [rows, setRows] = useState<Row[]>(() => buildInitialTransferRows(order))
  const [reason, setReason] = useState("")
  const [minimumChoice, setMinimumChoice] = useState("")
  const [minimumLevel, setMinimumLevel] = useState("")
  const [originalRequirement, setOriginalRequirement] = useState("")
  const [minimumEvidence, setMinimumEvidence] = useState("")
  const needsMinimumReview =
    beforeStart && !!order.prestart_legacy_minimum?.required
  const needsOriginalAgreement =
    !beforeStart && order.original_attribution?.status === "ACTIVE"
  const segmentCapture =
    !beforeStart &&
    (!!order.original_attribution?.financial_capture ||
      order.provider_income == null)
  const integerPenalty = order.coin_units_per_coin === HUNDREDTH_COIN_UNIT
  const [reviewed, setReviewed] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const [pending, setPending] = useState(() => pendingTransfer(order.id))
  const ordinaryRequestIdRef = useRef<string | null>(null)
  const selected = rows.filter((row) => row.enabled)

  function change(index: number, patch: Row) {
    setRows((previous) =>
      previous.map((row, i) => (i === index ? { ...row, ...patch } : row)),
    )
    setReviewed(false)
  }

  if (pending) {
    return (
      <MutationDialog
        title="核对原转单"
        onClose={onClose}
        submitText="重试原请求"
        description="按原操作编号核对接替人员和资金记录。"
        onSubmit={async () => {
          try {
            await reviewedFundRequest(transferPath(order.id), pending, "resume")
            toast.success("原转单已核对")
            onSaved()
          } catch (error) {
            setPending(pendingTransfer(order.id))
            throw error
          }
        }}
      >
        <p role="status">原转单结果待核对。</p>
      </MutationDialog>
    )
  }

  return (
    <MutationDialog
      contentClassName="sm:max-w-4xl"
      title={beforeStart ? "开始服务前更换陪玩" : "转单与收益分配"}
      description={
        beforeStart
          ? `${order.entity_no || order.order_no} · 保留原付款，新陪玩按接入时门店规则计算收益。`
          : `${order.entity_no || order.order_no} · 转出原陪玩并保留其已约定收益，新陪玩承接剩余份额。`
      }
      onClose={onClose}
      submitText="确认转单"
      disabled={
        !selected.length ||
        !reviewed ||
        (beforeStart && !reason.trim()) ||
        (needsMinimumReview &&
          (!minimumChoice ||
            (minimumChoice === "LEVEL" && !minimumLevel) ||
            originalRequirement.trim().length < 2 ||
            minimumEvidence.trim().length < 3)) ||
        (needsOriginalAgreement &&
          selected.some(
            (row) =>
              !row.original_segment ||
              row.original_retained === "" ||
              row.original_transferred === "" ||
              row.original_agreement.trim().length < 3,
          )) ||
        unknown ||
        selected.some(
          (row) => !row.new_provider_id || row.new_provider_id === row.provider,
        )
      }
      onSubmit={async () => {
        validateTransferInputs({ selected, integerPenalty })
        const latest = (await request<Row>({ url: `/orders/${order.id}/` })).data
        const hasPenalty =
          !beforeStart && selected.some((row) => Number(row.penalty) > 0)
        validateTransferLatestSnapshot({
          order,
          latest,
          selected,
          beforeStart,
          hasPenalty,
          needsMinimumReview,
          needsOriginalAgreement,
        })
        const preciseHandoff =
          beforeStart &&
          latest.precise_income?.coin_units_per_coin === HUNDREDTH_COIN_UNIT
        const precisePenalty =
          hasPenalty && latest.coin_units_per_coin === HUNDREDTH_COIN_UNIT
        const preciseTransfer =
          !beforeStart && latest.native_wallet_transfer === true
        const base = buildTransferBasePayload({
          reason,
          selected,
          needsMinimumReview,
          minimumChoice,
          minimumLevel,
          originalRequirement,
          minimumEvidence,
          needsOriginalAgreement,
          precisePenalty,
        })
        try {
          if (preciseHandoff) {
            await reviewedFundRequest(
              transferPath(order.id),
              {
                ...base,
                prestart_handoff: true,
                coin_units_per_coin: HUNDREDTH_COIN_UNIT,
                client_request_id: requestId("prestart-handoff"),
              },
              "capture",
            )
          } else if (precisePenalty || preciseTransfer) {
            await reviewedFundRequest(
              transferPath(order.id),
              {
                ...base,
                penalty_coin_units_per_coin: HUNDREDTH_COIN_UNIT,
                ...(preciseTransfer ? { native_wallet_transfer: true } : {}),
                client_request_id: requestId(
                  precisePenalty ? "transfer-penalty" : "service-transfer",
                ),
              },
              "capture",
            )
          } else {
            if (!ordinaryRequestIdRef.current) {
              ordinaryRequestIdRef.current = requestId("ordinary-transfer")
            }
            await request({
              url: `/orders/${order.id}/transfer/`,
              method: "POST",
              data: { ...base, client_request_id: ordinaryRequestIdRef.current },
            })
          }
          ordinaryRequestIdRef.current = null
          toast.success("转单已完成")
          onSaved()
        } catch (cause: unknown) {
          if (preciseHandoff || precisePenalty || preciseTransfer) {
            setPending(pendingTransfer(order.id))
          }
          if (isUnknownNetworkOrServerError(cause)) setUnknown(true)
          throw cause
        }
      }}
    >
      <div className="space-y-4">
        {rows.map((row, index) => (
          <TransferProviderRowCard
            key={row.provider}
            order={order}
            row={row}
            index={index}
            beforeStart={beforeStart}
            segmentCapture={segmentCapture}
            needsOriginalAgreement={needsOriginalAgreement}
            integerPenalty={integerPenalty}
            onChange={change}
          />
        ))}
      </div>
      <div className="space-y-2">
        {needsMinimumReview && (
          <LegacyMinimumReviewSection
            levels={order.prestart_legacy_minimum?.levels || []}
            minimumChoice={minimumChoice}
            minimumLevel={minimumLevel}
            originalRequirement={originalRequirement}
            minimumEvidence={minimumEvidence}
            onChoiceChange={(value) => {
              setMinimumChoice(value)
              setMinimumLevel("")
              setReviewed(false)
            }}
            onLevelChange={(value) => {
              setMinimumLevel(value)
              setReviewed(false)
            }}
            onRequirementChange={(value) => {
              setOriginalRequirement(value)
              setReviewed(false)
            }}
            onEvidenceChange={(value) => {
              setMinimumEvidence(value)
              setReviewed(false)
            }}
          />
        )}
        <Label htmlFor="transfer-reason">转单说明</Label>
        <Textarea
          id="transfer-reason"
          value={reason}
          onChange={(event) => {
            setReason(event.target.value)
            setReviewed(false)
          }}
          maxLength={255}
        />
      </div>
      <label className="flex items-start gap-2 text-sm">
        <input
          className="mt-1 size-4 accent-blue-600"
          type="checkbox"
          checked={reviewed}
          onChange={(event) => setReviewed(event.target.checked)}
        />
        {beforeStart
          ? "已核对原陪玩、接替陪玩和订单安排"
          : segmentCapture
            ? "已核对转出与转入人员、原价份额及处罚金额"
            : "已核对转出与转入人员、原陪玩保留收益及处罚金额"}
      </label>
      {unknown && (
        <Feedback message="转单结果未确认。请关闭并核对订单人员、收益和流水，避免重复转单。" />
      )}
    </MutationDialog>
  )
}
