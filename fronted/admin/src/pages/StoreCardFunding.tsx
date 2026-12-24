import { useCallback, useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from "react"
import {
  ApiError,
  apiErrorMessage,
  coinUnit,
  formatDateTime,
  getStoreSlug,
  type SessionUser,
} from "@pilot/shared"
import { request, requestId } from "@/api/request"
import { useAdminAuth } from "@/lib/auth"
import {
  STORE_CARD_FUNDING_PATH,
  assertStoreCardScope,
  bankSettlementLabel,
  canRegisterStoreCardBank,
  canUseStoreCardFunding,
  canVerifyStoreCardBank,
  creditedHundredthsFromFen,
  normalizeOrderNo,
  normalizeRecipientRef,
  normalizeTradeNo,
  parsePositiveIdInput,
  parseRmbFenInput,
  parseStoreCardBankEntry,
  parseStoreCardCreditResult,
  parseStoreCardHistory,
  parseStoreCardPurchaseOrder,
  parseStoreCardVerification,
  parseVersionInput,
  settledAtToIso,
  storeCardBankVerifyCheck,
  storeCardCoinText,
  storeCardCreditPostCheck,
  storeCardCreditRequestSignature,
  storeCardFundingScope,
  storeCardHistoryStatusLabel,
  storeCardOrderKindLabel,
  storeCardProofStatusLabel,
  storeCardReversalVerifyCheck,
  storeCardRmbDetail,
  storeCardWriteBlockedReason,
  storeCardWriteUncertain,
  validateProofImage,
  type StoreCardBankEntry,
  type StoreCardBankVerification,
  type StoreCardCreditResult,
  type StoreCardHistoryItem,
  type StoreCardPurchaseOrder,
} from "@/lib/store-card-funding"
import {
  Feedback,
  FormSection,
  MutationDialog,
  PageHeader,
  Status,
} from "@/components/business"
import PrivateImage from "@/components/PrivateImage"
import { PendingResult } from "@/components/PayrollFields"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { Label } from "@pilot/shared/ui"
import "./saas.css"

const FUNDING_PATH = `/${STORE_CARD_FUNDING_PATH}`
const CREDIT_REQUEST_PREFIX = "store-card-credit"

async function loadStoreCardOrder(orderNo: string): Promise<StoreCardPurchaseOrder> {
  const result = await request<unknown>({
    url: `${FUNDING_PATH}/orders/`,
    params: { order_no: orderNo },
  })
  return parseStoreCardPurchaseOrder(result.data)
}

async function prepareStoreCardOrder(data: Record<string, unknown>): Promise<StoreCardPurchaseOrder> {
  const result = await request<unknown>({
    url: `${FUNDING_PATH}/orders/`,
    method: "POST",
    data,
  })
  return parseStoreCardPurchaseOrder(result.data)
}

async function loadStoreCardBankEntry(tradeNo: string): Promise<StoreCardBankEntry> {
  const result = await request<unknown>({
    url: `${FUNDING_PATH}/bank-entries/`,
    params: { trade_no: tradeNo },
  })
  return parseStoreCardBankEntry(result.data)
}

async function registerStoreCardBankEntry(data: FormData): Promise<StoreCardBankEntry> {
  const result = await request<unknown>({
    url: `${FUNDING_PATH}/bank-entries/`,
    method: "POST",
    data,
  })
  return parseStoreCardBankEntry(result.data)
}

async function verifyStoreCardBankEntry(data: Record<string, unknown>): Promise<StoreCardBankVerification> {
  const result = await request<unknown>({
    url: `${FUNDING_PATH}/bank-entries/verify/`,
    method: "POST",
    data,
  })
  return parseStoreCardVerification(result.data)
}

async function verifyStoreCardBankReversal(data: Record<string, unknown>): Promise<StoreCardBankEntry> {
  const result = await request<unknown>({
    url: `${FUNDING_PATH}/bank-entries/verify-reversal/`,
    method: "POST",
    data,
  })
  return parseStoreCardBankEntry(result.data)
}

async function postStoreCardCredit(data: Record<string, unknown>): Promise<StoreCardCreditResult> {
  const result = await request<unknown>({
    url: `${FUNDING_PATH}/post/`,
    method: "POST",
    data,
  })
  return parseStoreCardCreditResult(result.data)
}

async function loadStoreCardHistory(cardId: number): Promise<StoreCardHistoryItem[]> {
  const result = await request<unknown>({
    url: `${FUNDING_PATH}/history/`,
    params: { card_id: cardId },
  })
  return parseStoreCardHistory(result.data)
}

function useAlive() {
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
    }
  }, [])
  return alive
}

function useLatestTask() {
  const sequence = useRef(0)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    return () => {
      alive.current = false
      sequence.current += 1
    }
  }, [])
  const begin = useCallback(() => {
    const id = ++sequence.current
    return () => alive.current && sequence.current === id
  }, [])
  const cancel = useCallback(() => {
    sequence.current += 1
  }, [])
  return { begin, cancel }
}

function DataItem({
  label,
  children,
  className = "",
}: {
  label: string
  children: ReactNode
  className?: string
}) {
  return (
    <div className={`min-w-0 ${className}`}>
      <dt className="text-xs leading-4 text-muted-foreground">{label}</dt>
      <dd className="mt-0.5 text-sm leading-5 whitespace-normal [overflow-wrap:anywhere]">
        {children}
      </dd>
    </div>
  )
}

function BankEntryFacts({ entry }: { entry: StoreCardBankEntry }) {
  const reversalRecorded = entry.recorded_reversal_fen ?? 0
  const reversalChecked = entry.checked_reversal_fen ?? 0
  return (
    <div className="space-y-3">
      <dl className="grid grid-cols-2 gap-x-6 gap-y-3">
        <DataItem label="原银行流水号">
          <span className="font-mono">{entry.trade_no}</span>
        </DataItem>
        <DataItem label="银行流水类型">
          <Status
            value={entry.settlement}
            label={bankSettlementLabel(entry.settlement)}
            tone={entry.settlement === "RECEIVED" ? "success" : "warning"}
          />
        </DataItem>
        <DataItem label="实收人民币（分计）">{storeCardRmbDetail(entry.paid_fen)}</DataItem>
        <DataItem label="收款方标识">
          <span className="font-mono">{entry.recipient_ref}</span>
        </DataItem>
        <DataItem label="银行结算时间">{formatDateTime(entry.settled_at)}</DataItem>
        <DataItem label="币种 / 原流水版本">
          {entry.currency} · 第 {entry.version} 版
        </DataItem>
        <DataItem label="用途单号">
          <span className="font-mono">{entry.purchase_reference || "未登记"}</span>
        </DataItem>
        {entry.reverses_trade_no && (
          <DataItem label="关联原到账流水">
            <span className="font-mono">{entry.reverses_trade_no}</span>
          </DataItem>
        )}
        <DataItem label="凭证摘要" className="col-span-2">
          <span className="font-mono text-xs break-all">{entry.content_sha256}</span>
        </DataItem>
        <DataItem label="登记经办 / 在店周期">
          #{entry.recorded_by_id} · 周期 {entry.recorded_cycle} · {formatDateTime(entry.recorded_at)}
        </DataItem>
        <DataItem label="核对经办 / 在店周期">
          {entry.checked_by_id === null
            ? "尚未核对"
            : `#${entry.checked_by_id} · 周期 ${entry.checked_cycle ?? "—"} · ${entry.checked_at ? formatDateTime(entry.checked_at) : "—"}`}
        </DataItem>
        {entry.settlement === "RECEIVED" && (reversalRecorded > 0 || reversalChecked > 0) && (
          <DataItem label="银行冲正金额">
            已登记 {storeCardRmbDetail(reversalRecorded)} · 已核对{" "}
            {storeCardRmbDetail(reversalChecked)}
          </DataItem>
        )}
      </dl>
      <div className="space-y-2">
        <p className="text-xs text-muted-foreground">银行原凭证（仅通过本店私有媒体通路读取）</p>
        <PrivateImage urls={[entry.proof_image_url]} label="银行原凭证" />
      </div>
    </div>
  )
}

function VerificationFacts({
  verification,
}: {
  verification: StoreCardBankVerification | null | undefined
}) {
  if (verification === undefined) return null
  if (verification === null) {
    return <p className="text-sm text-muted-foreground">尚未完成核证。</p>
  }
  return (
    <dl className="grid grid-cols-2 gap-x-6 gap-y-3">
      <DataItem label="核证状态">
        <Status
          value={verification.status}
          label={storeCardProofStatusLabel(verification.status)}
          tone={
            verification.status === "VERIFIED"
              ? "success"
              : verification.status === "REVERSED"
                ? "warning"
                : "muted"
          }
        />
      </DataItem>
      <DataItem label="实收回执版本 / 发卡许可版本">
        回执第 {verification.receipt_version} 版 · 许可{" "}
        {verification.policy_version === null
          ? "未返回"
          : `第 ${verification.policy_version} 版`}
      </DataItem>
      <DataItem label="核证经办 / 在店周期">
        {verification.verified_by_id === null
          ? "尚未核证"
          : `#${verification.verified_by_id} · 周期 ${verification.verified_cycle ?? "—"} · ${verification.verified_at ? formatDateTime(verification.verified_at) : "—"}`}
      </DataItem>
      <DataItem label="入账凭证 / 冲正时间">
        {verification.credit_id === null
          ? "尚未入卡"
          : `凭证 #${verification.credit_id}`}
        {verification.reversed_at
          ? ` · 冲正 ${formatDateTime(verification.reversed_at)}`
          : ""}
      </DataItem>
    </dl>
  )
}

function OrderFacts({ order }: { order: StoreCardPurchaseOrder }) {
  return (
    <dl className="grid grid-cols-2 gap-x-6 gap-y-3">
      <DataItem label="原开卡或续充单号">
        <span className="font-mono">{order.order_no}</span>
      </DataItem>
      <DataItem label="购卡用途">
        {storeCardOrderKindLabel(order.kind)}（{order.kind}）
      </DataItem>
      <DataItem label="老板编号 / 在店周期">
        #{order.boss_id} · 周期 {order.boss_cycle}
      </DataItem>
      <DataItem label="卡档编号 / 版本">
        #{order.product_id} · 第 {order.product_version} 版
      </DataItem>
      <DataItem label="原卡号">
        {order.card_id === null ? "开卡（无原卡）" : `#${order.card_id}`}
      </DataItem>
      <DataItem label="原单应收人民币（分计）">
        {storeCardRmbDetail(order.expected_fen)}
      </DataItem>
      <DataItem label="创建时间">{formatDateTime(order.created_at)}</DataItem>
      <DataItem label="创建经办 / 在店周期">
        #{order.created_by_id} · 周期 {order.created_cycle}
      </DataItem>
    </dl>
  )
}

function CreditResultFacts({
  result,
  unit,
}: {
  result: StoreCardCreditResult
  unit: string
}) {
  return (
    <div className="space-y-3 rounded-lg border p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold">入卡结果</h3>
        <Status value="SUCCESS" label="已入卡" tone="success" />
      </div>
      <dl className="grid grid-cols-2 gap-x-6 gap-y-3">
        <DataItem label="入账凭证">#{result.id}</DataItem>
        <DataItem label="收款凭证">#{result.receipt_id}</DataItem>
        <DataItem label="店存卡号">#{result.card_id}</DataItem>
        <DataItem label="购卡用途">
          {storeCardOrderKindLabel(result.kind)}（{result.kind}）
        </DataItem>
        <DataItem label="原银行流水号">
          <span className="font-mono">{result.trade_no}</span>
        </DataItem>
        <DataItem label="实收人民币（分计）">
          {storeCardRmbDetail(result.paid_fen)}
        </DataItem>
        <DataItem label="入卡前本金">{storeCardCoinText(result.principal_before, unit)}</DataItem>
        <DataItem label="本次入卡本金">{storeCardCoinText(result.credited, unit)}</DataItem>
        <DataItem label="入卡后本金">{storeCardCoinText(result.principal_after, unit)}</DataItem>
        <DataItem label="实收回执版本 / 经办周期">
          第 {result.receipt_version} 版 · 经办 #{result.operator_id} / 周期{" "}
          {result.operator_cycle}
        </DataItem>
        <DataItem label="入卡请求号" className="col-span-2">
          <span className="font-mono text-xs break-all">{result.client_request_id}</span>
        </DataItem>
      </dl>
    </div>
  )
}

function BankEntryDialog({
  scopeKey,
  locked,
  onBlocked,
  onSaved,
  onClose,
}: {
  scopeKey: string
  locked: boolean
  onBlocked: (cause: unknown) => void
  onSaved: (entry: StoreCardBankEntry) => void
  onClose: () => void
}) {
  const alive = useAlive()
  const idPrefix = useId()
  const [settlement, setSettlement] = useState<"RECEIVED" | "REVERSED">("RECEIVED")
  const [tradeNoInput, setTradeNoInput] = useState("")
  const [recipientInput, setRecipientInput] = useState("")
  const [amountInput, setAmountInput] = useState("")
  const [settledAtInput, setSettledAtInput] = useState("")
  const [purchaseReferenceInput, setPurchaseReferenceInput] = useState("")
  const [reversesInput, setReversesInput] = useState("")
  const [file, setFile] = useState<File | null>(null)
  const [confirmed, setConfirmed] = useState(false)
  const [unknown, setUnknown] = useState(false)

  const tradeNo = normalizeTradeNo(tradeNoInput)
  const recipientRef = normalizeRecipientRef(recipientInput)
  const paidFen = parseRmbFenInput(amountInput)
  const settledAt = settledAtToIso(settledAtInput)
  const purchaseReference =
    purchaseReferenceInput.trim() === ""
      ? ""
      : normalizeOrderNo(purchaseReferenceInput)
  const reversesTradeNo =
    settlement === "REVERSED" ? normalizeTradeNo(reversesInput) : null
  const purchaseReferenceInvalid =
    settlement === "RECEIVED" &&
    purchaseReferenceInput.trim() !== "" &&
    purchaseReference === null
  const proofError = validateProofImage(file)
  const valid =
    tradeNo !== null &&
    recipientRef !== null &&
    paidFen !== null &&
    settledAt !== null &&
    !purchaseReferenceInvalid &&
    (settlement === "RECEIVED" || reversesTradeNo !== null)
  const confirmId = `${idPrefix}-confirm`
  const title = settlement === "REVERSED" ? "登记银行冲正原流水" : "登记银行到账原流水"

  async function submit() {
    assertStoreCardScope(scopeKey)
    if (!tradeNo || !recipientRef || paidFen === null || !settledAt) {
      throw new Error("请核对银行原流水号、收款方、实收人民币与结算时间。")
    }
    if (settlement === "REVERSED" && !reversesTradeNo) {
      throw new Error("请填写已登记的本店原到账流水号。")
    }
    if (purchaseReferenceInvalid) {
      throw new Error("用途单号须为1至64位字符，或留空。")
    }
    if (proofError) throw new Error(proofError)
    if (!file) throw new Error("请选择银行原凭证图片。")
    const data = new FormData()
    data.append("trade_no", tradeNo)
    data.append("recipient_ref", recipientRef)
    data.append("paid_fen", String(paidFen))
    data.append("settled_at", settledAt)
    data.append("currency", "CNY")
    if (settlement === "REVERSED") {
      data.append("reverses_trade_no", reversesTradeNo ?? "")
    } else if (purchaseReference) {
      data.append("purchase_reference", purchaseReference)
    }
    data.append("proof_image", file)
    let sent = false
    try {
      sent = true
      const entry = await registerStoreCardBankEntry(data)
      if (!alive.current) return
      onSaved(entry)
    } catch (cause) {
      if (alive.current) {
        onBlocked(cause)
        const uncertain =
          storeCardWriteBlockedReason(cause) === null &&
          storeCardWriteUncertain(cause, sent)
        if (uncertain) setUnknown(true)
        const message = apiErrorMessage(cause)
        throw new Error(
          uncertain
            ? `${message}。登记结果待核对，请关闭后按原流水号查回，勿换号重写。`
            : message,
          { cause },
        )
      }
      throw cause
    }
  }

  return (
    <MutationDialog
      title={title}
      description="按本店银行原凭证登记原流水或冲正；登记后不可修改或删除，核证须由另一名经办办理。"
      onClose={onClose}
      onSubmit={submit}
      submitText="确认登记原流水"
      confirmDiscard
      readOnly={locked || unknown}
      disabled={locked || unknown || !confirmed || !valid}
    >
      <div className="grid grid-cols-2 gap-4">
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-settlement`}>银行流水类型</Label>
          <select
            id={`${idPrefix}-settlement`}
            className="saas-select w-full"
            value={settlement}
            onChange={(event) => {
              setSettlement(event.target.value === "REVERSED" ? "REVERSED" : "RECEIVED")
              setConfirmed(false)
            }}
          >
            <option value="RECEIVED">银行到账（收到款项）</option>
            <option value="REVERSED">银行冲正（退回原到账）</option>
          </select>
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-trade-no`}>原银行流水号</Label>
          <Input
            id={`${idPrefix}-trade-no`}
            value={tradeNoInput}
            maxLength={64}
            autoComplete="off"
            spellCheck={false}
            placeholder="银行原凭证上的交易流水号"
            aria-invalid={tradeNoInput !== "" && tradeNo === null ? true : undefined}
            onChange={(event) => {
              setTradeNoInput(event.target.value)
              setConfirmed(false)
            }}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-recipient`}>收款方标识</Label>
          <Input
            id={`${idPrefix}-recipient`}
            value={recipientInput}
            maxLength={128}
            autoComplete="off"
            spellCheck={false}
            placeholder="银行原凭证上的收款方标识"
            aria-invalid={recipientInput !== "" && recipientRef === null ? true : undefined}
            onChange={(event) => {
              setRecipientInput(event.target.value)
              setConfirmed(false)
            }}
          />
          <p className="text-xs text-muted-foreground">
            仅字母、数字及 _ . : -，最多 128 位。
          </p>
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-amount`}>实收人民币（元）</Label>
          <Input
            id={`${idPrefix}-amount`}
            inputMode="decimal"
            value={amountInput}
            autoComplete="off"
            placeholder="例如 3500.00"
            aria-invalid={amountInput !== "" && paidFen === null ? true : undefined}
            onChange={(event) => {
              setAmountInput(event.target.value)
              setConfirmed(false)
            }}
          />
          <p className="text-xs text-muted-foreground">
            最多两位小数，按原单位精确换算为分
            {paidFen !== null ? `（${paidFen} 分）` : ""}。
          </p>
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-settled-at`}>银行实际结算时间</Label>
          <Input
            id={`${idPrefix}-settled-at`}
            type="datetime-local"
            value={settledAtInput}
            autoComplete="off"
            aria-invalid={settledAtInput !== "" && settledAt === null ? true : undefined}
            onChange={(event) => {
              setSettledAtInput(event.target.value)
              setConfirmed(false)
            }}
          />
          <p className="text-xs text-muted-foreground">按本机时区换算为带时区时间提交。</p>
        </div>
        {settlement === "RECEIVED" ? (
          <div className="space-y-2">
            <Label htmlFor={`${idPrefix}-purchase-ref`}>用途单号（选填）</Label>
            <Input
              id={`${idPrefix}-purchase-ref`}
              value={purchaseReferenceInput}
              maxLength={64}
              autoComplete="off"
              spellCheck={false}
              placeholder="原开卡或续充单号"
              aria-invalid={purchaseReferenceInvalid ? true : undefined}
              onChange={(event) => {
                setPurchaseReferenceInput(event.target.value)
                setConfirmed(false)
              }}
            />
            <p className="text-xs text-muted-foreground">
              核证时须与本店购卡原单及银行原凭证用途一致；未登记时核证员不能入卡。
            </p>
          </div>
        ) : (
          <div className="space-y-2">
            <Label htmlFor={`${idPrefix}-reverses`}>原到账流水号</Label>
            <Input
              id={`${idPrefix}-reverses`}
              value={reversesInput}
              maxLength={64}
              autoComplete="off"
              spellCheck={false}
              placeholder="本店已登记的原到账流水号"
              aria-invalid={reversesInput !== "" && reversesTradeNo === null ? true : undefined}
              onChange={(event) => {
                setReversesInput(event.target.value)
                setConfirmed(false)
              }}
            />
            <p className="text-xs text-muted-foreground">
              冲正金额累计不得超过原实际到账金额。
            </p>
          </div>
        )}
        <div className="col-span-2 space-y-2">
          <Label htmlFor={`${idPrefix}-proof`}>银行原凭证图片</Label>
          <Input
            id={`${idPrefix}-proof`}
            type="file"
            accept="image/jpeg,image/png,image/webp"
            onChange={(event) => {
              setFile(event.target.files?.[0] ?? null)
              setConfirmed(false)
            }}
          />
          <p className="text-xs text-muted-foreground">
            JPG、PNG 或 WebP，最大 5MB；凭证仅上传至本店私有媒体通路，不在本页本地存储。
          </p>
          {file && proofError && (
            <p role="alert" className="text-xs text-destructive">
              {proofError}
            </p>
          )}
        </div>
      </div>
      <label htmlFor={confirmId} className="flex items-start gap-2 text-sm">
        <Checkbox
          id={confirmId}
          className="mt-1 shrink-0"
          checked={confirmed}
          onCheckedChange={(checked) => setConfirmed(checked === true)}
        />
        <span>
          已核对银行原凭证、收款方、人民币金额、结算时间与流水类型；登记后原流水与凭证不可修改或删除。
        </span>
      </label>
      {unknown && (
        <PendingResult>
          登记结果待核对，请关闭后按原流水号查回，勿换号重写。
        </PendingResult>
      )}
    </MutationDialog>
  )
}

function PrepareOrderDialog({
  scopeKey,
  locked,
  onBlocked,
  onSaved,
  onClose,
}: {
  scopeKey: string
  locked: boolean
  onBlocked: (cause: unknown) => void
  onSaved: (order: StoreCardPurchaseOrder) => void
  onClose: () => void
}) {
  const alive = useAlive()
  const idPrefix = useId()
  const [orderNoInput, setOrderNoInput] = useState("")
  const [bossIdInput, setBossIdInput] = useState("")
  const [bossCycleInput, setBossCycleInput] = useState("")
  const [productIdInput, setProductIdInput] = useState("")
  const [productVersionInput, setProductVersionInput] = useState("")
  const [expectedFenInput, setExpectedFenInput] = useState("")
  const [cardIdInput, setCardIdInput] = useState("")
  const [confirmed, setConfirmed] = useState(false)
  const [unknown, setUnknown] = useState(false)

  const orderNo = normalizeOrderNo(orderNoInput)
  const bossId = parsePositiveIdInput(bossIdInput)
  const bossCycle = parseVersionInput(bossCycleInput)
  const productId = parsePositiveIdInput(productIdInput)
  const productVersion = parseVersionInput(productVersionInput)
  const expectedFen = parseRmbFenInput(expectedFenInput)
  const cardIdText = cardIdInput.trim()
  const cardId = cardIdText === "" ? null : parsePositiveIdInput(cardIdText)
  const cardIdInvalid = cardIdText !== "" && cardId === null
  const valid =
    orderNo !== null &&
    bossId !== null &&
    bossCycle !== null &&
    productId !== null &&
    productVersion !== null &&
    expectedFen !== null &&
    !cardIdInvalid
  const confirmId = `${idPrefix}-confirm`

  async function submit() {
    assertStoreCardScope(scopeKey)
    if (
      !orderNo ||
      bossId === null ||
      bossCycle === null ||
      productId === null ||
      productVersion === null ||
      expectedFen === null ||
      cardIdInvalid
    ) {
      throw new Error("请核对原单号、老板与卡档编号、版本及应收人民币金额。")
    }
    let sent = false
    try {
      sent = true
      const order = await prepareStoreCardOrder({
        order_no: orderNo,
        boss_id: bossId,
        boss_cycle: bossCycle,
        product_id: productId,
        product_version: productVersion,
        expected_fen: expectedFen,
        card_id: cardId,
      })
      if (
        order.order_no !== orderNo ||
        order.boss_id !== bossId ||
        order.boss_cycle !== bossCycle ||
        order.product_id !== productId ||
        order.product_version !== productVersion ||
        order.expected_fen !== expectedFen ||
        order.card_id !== cardId
      ) {
        throw new Error("原单返回内容与提交内容不一致，请按原单号重新读取核对。")
      }
      if (!alive.current) return
      onSaved(order)
    } catch (cause) {
      if (alive.current) {
        onBlocked(cause)
        const uncertain =
          storeCardWriteBlockedReason(cause) === null &&
          storeCardWriteUncertain(cause, sent)
        if (uncertain) setUnknown(true)
        const message = apiErrorMessage(cause)
        throw new Error(
          uncertain
            ? `${message}。原单结果待核对，请关闭后按原单号读取核对，勿换号重写。`
            : message,
          { cause },
        )
      }
      throw cause
    }
  }

  return (
    <MutationDialog
      title="准备本店购卡原单"
      description="服务端仅接受编号，不提供老板或卡档查选；请按已核对的本店真实老板、卡档版本、原卡和应收人民币填写。原单提交后不可修改或删除。"
      onClose={onClose}
      onSubmit={submit}
      submitText="确认准备原单"
      confirmDiscard
      readOnly={locked || unknown}
      disabled={locked || unknown || !confirmed || !valid}
    >
      <div className="grid grid-cols-2 gap-4">
        <div className="col-span-2 space-y-2">
          <Label htmlFor={`${idPrefix}-order-no`}>原开卡或续充单号</Label>
          <Input
            id={`${idPrefix}-order-no`}
            value={orderNoInput}
            maxLength={64}
            autoComplete="off"
            spellCheck={false}
            placeholder="输入本店真实购卡单号"
            aria-invalid={orderNoInput !== "" && orderNo === null ? true : undefined}
            onChange={(event) => {
              setOrderNoInput(event.target.value)
              setConfirmed(false)
            }}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-boss-id`}>老板账号编号</Label>
          <Input
            id={`${idPrefix}-boss-id`}
            inputMode="numeric"
            value={bossIdInput}
            autoComplete="off"
            placeholder="本店老板编号"
            aria-invalid={bossIdInput !== "" && bossId === null ? true : undefined}
            onChange={(event) => {
              setBossIdInput(event.target.value)
              setConfirmed(false)
            }}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-boss-cycle`}>老板在店周期</Label>
          <Input
            id={`${idPrefix}-boss-cycle`}
            inputMode="numeric"
            value={bossCycleInput}
            autoComplete="off"
            placeholder="须与当前老板在店周期一致"
            aria-invalid={bossCycleInput !== "" && bossCycle === null ? true : undefined}
            onChange={(event) => {
              setBossCycleInput(event.target.value)
              setConfirmed(false)
            }}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-product-id`}>卡档编号</Label>
          <Input
            id={`${idPrefix}-product-id`}
            inputMode="numeric"
            value={productIdInput}
            autoComplete="off"
            placeholder="本店卡档编号"
            aria-invalid={productIdInput !== "" && productId === null ? true : undefined}
            onChange={(event) => {
              setProductIdInput(event.target.value)
              setConfirmed(false)
            }}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-product-version`}>卡档版本</Label>
          <Input
            id={`${idPrefix}-product-version`}
            inputMode="numeric"
            value={productVersionInput}
            autoComplete="off"
            placeholder="已审核启用的卡档版本"
            aria-invalid={productVersionInput !== "" && productVersion === null ? true : undefined}
            onChange={(event) => {
              setProductVersionInput(event.target.value)
              setConfirmed(false)
            }}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-expected-fen`}>原单应收人民币（元）</Label>
          <Input
            id={`${idPrefix}-expected-fen`}
            inputMode="decimal"
            value={expectedFenInput}
            autoComplete="off"
            placeholder="例如 3500.00"
            aria-invalid={expectedFenInput !== "" && expectedFen === null ? true : undefined}
            onChange={(event) => {
              setExpectedFenInput(event.target.value)
              setConfirmed(false)
            }}
          />
          <p className="text-xs text-muted-foreground">
            最多两位小数，按分提交
            {expectedFen !== null ? `（${expectedFen} 分）` : ""}；开卡金额须与卡档一致，续充金额须与银行实收一致。
          </p>
        </div>
        <div className="space-y-2">
          <Label htmlFor={`${idPrefix}-card-id`}>原卡号（续充填写，开卡留空）</Label>
          <Input
            id={`${idPrefix}-card-id`}
            inputMode="numeric"
            value={cardIdInput}
            autoComplete="off"
            placeholder="留空表示开卡"
            aria-invalid={cardIdInvalid ? true : undefined}
            onChange={(event) => {
              setCardIdInput(event.target.value)
              setConfirmed(false)
            }}
          />
          <p className="text-xs text-muted-foreground">
            留空按开卡办理；填写时须为本店同一老板、同一卡档的正常原卡。
          </p>
        </div>
      </div>
      <label htmlFor={confirmId} className="flex items-start gap-2 text-sm">
        <Checkbox
          id={confirmId}
          className="mt-1 shrink-0"
          checked={confirmed}
          onCheckedChange={(checked) => setConfirmed(checked === true)}
        />
        <span>
          已核对本店真实购卡原单、老板编号与在店周期、卡档与版本、原卡和应收人民币金额；原单提交后不可修改或删除。
        </span>
      </label>
      {unknown && (
        <PendingResult>
          原单结果待核对，请关闭后按原单号读取核对，勿换号重写。
        </PendingResult>
      )}
    </MutationDialog>
  )
}

function VerifyBankDialog({
  scopeKey,
  userId,
  entry,
  order,
  locked,
  onBlocked,
  onSaved,
  onClose,
}: {
  scopeKey: string
  userId: string | number
  entry: StoreCardBankEntry
  order: StoreCardPurchaseOrder
  locked: boolean
  onBlocked: (cause: unknown) => void
  onSaved: (entry: StoreCardBankEntry) => void
  onClose: () => void
}) {
  const alive = useAlive()
  const idPrefix = useId()
  const [confirmed, setConfirmed] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const confirmId = `${idPrefix}-confirm`

  async function submit() {
    assertStoreCardScope(scopeKey)
    let sent = false
    try {
      const current = await loadStoreCardBankEntry(entry.trade_no)
      const currentOrder = await loadStoreCardOrder(order.order_no)
      const check = storeCardBankVerifyCheck(current, currentOrder, userId)
      if (!check.ok) throw new Error(check.reason)
      if (
        current.id !== entry.id ||
        current.content_sha256 !== entry.content_sha256 ||
        current.paid_fen !== entry.paid_fen ||
        current.recipient_ref !== entry.recipient_ref ||
        current.settled_at !== entry.settled_at ||
        current.version !== entry.version ||
        current.purchase_reference !== entry.purchase_reference ||
        currentOrder.id !== order.id ||
        currentOrder.order_no !== order.order_no ||
        currentOrder.expected_fen !== order.expected_fen ||
        currentOrder.card_id !== order.card_id
      ) {
        throw new Error("原银行流水或购卡原单已变化，请关闭后重新读取核对。")
      }
      assertStoreCardScope(scopeKey)
      sent = true
      const proof = await verifyStoreCardBankEntry({
        trade_no: current.trade_no,
        recipient_ref: current.recipient_ref,
        paid_fen: current.paid_fen,
        settled_at: current.settled_at,
        expected_version: current.version,
        content_sha256: current.content_sha256,
        order_no: currentOrder.order_no,
      })
      if (
        proof.status !== "VERIFIED" ||
        proof.trade_no !== current.trade_no ||
        proof.bank_entry_id !== current.id ||
        proof.purchase_order_id !== currentOrder.id
      ) {
        throw new Error("核证结果与原流水不一致，请按原流水号核对。")
      }
      let refreshed: StoreCardBankEntry | null = null
      try {
        refreshed = await loadStoreCardBankEntry(current.trade_no)
      } catch {
        refreshed = null
      }
      if (!alive.current) return
      onSaved(refreshed ?? { ...current, verification: proof })
    } catch (cause) {
      if (alive.current) {
        onBlocked(cause)
        const uncertain =
          storeCardWriteBlockedReason(cause) === null &&
          storeCardWriteUncertain(cause, sent)
        if (uncertain) setUnknown(true)
        const message = apiErrorMessage(cause)
        throw new Error(
          uncertain
            ? `${message}。核证结果待核对，请关闭后按原流水号重新读取核对，勿重复提交。`
            : message,
          { cause },
        )
      }
      throw cause
    }
  }

  return (
    <MutationDialog
      title="核对并关联本店购卡原单"
      description="核证只把同一笔银行到账原流水与本店购卡原单关联，不改金额或原单；核证人须为另一名专属经办，入卡还需另行确认。"
      onClose={onClose}
      onSubmit={submit}
      submitText="确认核证关联原单"
      confirmDiscard
      readOnly={locked || unknown}
      disabled={locked || unknown || !confirmed}
    >
      <section className="space-y-2" aria-label="待核证银行流水">
        <h3 className="text-sm font-semibold">银行到账原流水</h3>
        <BankEntryFacts entry={entry} />
      </section>
      <section className="space-y-2" aria-label="待关联购卡原单">
        <h3 className="text-sm font-semibold">本店购卡原单</h3>
        <OrderFacts order={order} />
      </section>
      <label htmlFor={confirmId} className="flex items-start gap-2 text-sm">
        <Checkbox
          id={confirmId}
          className="mt-1 shrink-0"
          checked={confirmed}
          onCheckedChange={(checked) => setConfirmed(checked === true)}
        />
        <span>
          已独立核对银行到账原流水、凭证摘要与购卡原单用途；确认由当前账号核证，登记与核证为两名不同经办，核证后不可修改。
        </span>
      </label>
      {unknown && (
        <PendingResult>
          核证结果待核对，请关闭后按原流水号重新读取核对，勿重复提交。
        </PendingResult>
      )}
    </MutationDialog>
  )
}

function VerifyReversalDialog({
  scopeKey,
  userId,
  entry,
  original,
  locked,
  onBlocked,
  onSaved,
  onClose,
}: {
  scopeKey: string
  userId: string | number
  entry: StoreCardBankEntry
  original: StoreCardBankEntry | null
  locked: boolean
  onBlocked: (cause: unknown) => void
  onSaved: (entry: StoreCardBankEntry) => void
  onClose: () => void
}) {
  const alive = useAlive()
  const idPrefix = useId()
  const [confirmed, setConfirmed] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const confirmId = `${idPrefix}-confirm`

  async function submit() {
    assertStoreCardScope(scopeKey)
    let sent = false
    try {
      const current = await loadStoreCardBankEntry(entry.trade_no)
      const check = storeCardReversalVerifyCheck(current, userId)
      if (!check.ok) throw new Error(check.reason)
      if (
        current.id !== entry.id ||
        current.content_sha256 !== entry.content_sha256 ||
        current.paid_fen !== entry.paid_fen ||
        current.recipient_ref !== entry.recipient_ref ||
        current.settled_at !== entry.settled_at ||
        current.version !== entry.version ||
        current.reverses_trade_no !== entry.reverses_trade_no
      ) {
        throw new Error("原银行冲正流水已变化，请关闭后重新读取核对。")
      }
      assertStoreCardScope(scopeKey)
      sent = true
      const updated = await verifyStoreCardBankReversal({
        trade_no: current.trade_no,
        recipient_ref: current.recipient_ref,
        paid_fen: current.paid_fen,
        settled_at: current.settled_at,
        expected_version: current.version,
        content_sha256: current.content_sha256,
      })
      if (
        updated.id !== current.id ||
        updated.settlement !== "REVERSED" ||
        updated.version !== 2 ||
        updated.checked_by_id === null ||
        String(updated.checked_by_id) !== String(userId)
      ) {
        throw new Error("冲正核对结果与原流水不一致，请按原流水号核对。")
      }
      if (!alive.current) return
      onSaved(updated)
    } catch (cause) {
      if (alive.current) {
        onBlocked(cause)
        const uncertain =
          storeCardWriteBlockedReason(cause) === null &&
          storeCardWriteUncertain(cause, sent)
        if (uncertain) setUnknown(true)
        const message = apiErrorMessage(cause)
        throw new Error(
          uncertain
            ? `${message}。冲正核对结果待核对，请关闭后按原流水号重新读取核对，勿重复提交。`
            : message,
          { cause },
        )
      }
      throw cause
    }
  }

  return (
    <MutationDialog
      title="核对银行冲正原流水"
      description="核对银行冲正原流水及关联的原到账流水；登记与核证须由两名不同经办办理，核对后不可重复提交。"
      onClose={onClose}
      onSubmit={submit}
      submitText="确认核对银行冲正"
      confirmDiscard
      readOnly={locked || unknown}
      disabled={locked || unknown || !confirmed}
    >
      <section className="space-y-2" aria-label="待核对的银行冲正流水">
        <h3 className="text-sm font-semibold">银行冲正原流水</h3>
        <BankEntryFacts entry={entry} />
      </section>
      {original && (
        <section className="space-y-2" aria-label="关联的原到账流水">
          <h3 className="text-sm font-semibold">关联原到账流水</h3>
          <dl className="grid grid-cols-2 gap-x-6 gap-y-3">
            <DataItem label="原到账流水号">
              <span className="font-mono">{original.trade_no}</span>
            </DataItem>
            <DataItem label="原实收人民币（分计）">
              {storeCardRmbDetail(original.paid_fen)}
            </DataItem>
            <DataItem label="已登记冲正">
              {storeCardRmbDetail(original.recorded_reversal_fen ?? 0)}
            </DataItem>
            <DataItem label="已核对冲正">
              {storeCardRmbDetail(original.checked_reversal_fen ?? 0)}
            </DataItem>
            <DataItem label="核证与入卡状态">
              {original.verification === undefined
                ? "未读取"
                : original.verification === null
                  ? "尚未核证"
                  : `${storeCardProofStatusLabel(original.verification.status)} · ${
                      original.verification.credit_id === null
                        ? "尚未入卡"
                        : `入账凭证 #${original.verification.credit_id}`
                    }`}
            </DataItem>
            <DataItem label="原凭证摘要" className="col-span-2">
              <span className="font-mono text-xs break-all">
                {original.content_sha256}
              </span>
            </DataItem>
            <DataItem label="原登记经办 / 在店周期">
              #{original.recorded_by_id} · 周期 {original.recorded_cycle}
            </DataItem>
          </dl>
        </section>
      )}
      <label htmlFor={confirmId} className="flex items-start gap-2 text-sm">
        <Checkbox
          id={confirmId}
          className="mt-1 shrink-0"
          checked={confirmed}
          onCheckedChange={(checked) => setConfirmed(checked === true)}
        />
        <span>
          已核对银行冲正原流水、原到账流水、金额、结算时间与凭证摘要；确认由当前账号核证，登记与核证为两名不同经办。
        </span>
      </label>
      {unknown && (
        <PendingResult>
          冲正核对结果待核对，请关闭后按原流水号重新读取核对，勿重复提交。
        </PendingResult>
      )}
    </MutationDialog>
  )
}

function PostCreditDialog({
  scopeKey,
  userId,
  entry,
  order,
  verification,
  requestId: creditRequestId,
  locked,
  onBlocked,
  onUncertain,
  onAlreadyPosted,
  onSaved,
  onClose,
}: {
  scopeKey: string
  userId: string | number
  entry: StoreCardBankEntry
  order: StoreCardPurchaseOrder
  verification: StoreCardBankVerification
  requestId: string
  locked: boolean
  onBlocked: (cause: unknown) => void
  onUncertain: () => void
  onAlreadyPosted: (entry: StoreCardBankEntry) => void
  onSaved: (
    result: StoreCardCreditResult,
    refreshed: StoreCardBankEntry | null,
  ) => void
  onClose: () => void
}) {
  const alive = useAlive()
  const idPrefix = useId()
  const unit = coinUnit()
  const [confirmed, setConfirmed] = useState(false)
  const [unknown, setUnknown] = useState(false)
  const confirmId = `${idPrefix}-confirm`
  const creditedHundredths = creditedHundredthsFromFen(entry.paid_fen)

  async function submit() {
    assertStoreCardScope(scopeKey)
    const signature = storeCardCreditRequestSignature(entry)
    if (!signature) throw new Error("原流水实收核证待核对，不能入卡。")
    let sent = false
    try {
      const currentEntry = await loadStoreCardBankEntry(entry.trade_no)
      const currentOrder = await loadStoreCardOrder(order.order_no)
      const existingCredit = currentEntry.verification?.credit_id ?? null
      if (existingCredit !== null) {
        if (!alive.current) return
        onAlreadyPosted(currentEntry)
        return
      }
      const check = storeCardCreditPostCheck(currentEntry, currentOrder, userId)
      if (!check.ok) throw new Error(check.reason)
      if (
        storeCardCreditRequestSignature(currentEntry) !== signature ||
        currentEntry.content_sha256 !== entry.content_sha256 ||
        currentEntry.paid_fen !== entry.paid_fen ||
        currentEntry.purchase_reference !== entry.purchase_reference ||
        currentOrder.id !== order.id ||
        currentOrder.order_no !== order.order_no ||
        currentOrder.expected_fen !== order.expected_fen ||
        currentOrder.card_id !== order.card_id
      ) {
        throw new Error("原流水或购卡原单已变化，请关闭后重新读取核对。")
      }
      const currentVerification = currentEntry.verification
      if (!currentVerification || currentVerification.policy_version === null) {
        throw new Error("发卡许可版本未返回，不能入卡。")
      }
      assertStoreCardScope(scopeKey)
      sent = true
      const result = await postStoreCardCredit({
        trade_no: currentEntry.trade_no,
        receipt_version: currentVerification.receipt_version,
        policy_version: currentVerification.policy_version,
        client_request_id: creditRequestId,
      })
      if (
        result.trade_no !== currentEntry.trade_no ||
        result.receipt_version !== currentVerification.receipt_version ||
        result.paid_fen !== currentEntry.paid_fen ||
        result.purchase_order_id !== currentVerification.purchase_order_id ||
        result.client_request_id !== creditRequestId ||
        String(result.operator_id) !== String(userId)
      ) {
        throw new Error("入账回执与原流水、版本或请求号不一致，请按原流水号查回核对。")
      }
      let refreshed: StoreCardBankEntry | null = null
      try {
        refreshed = await loadStoreCardBankEntry(currentEntry.trade_no)
      } catch {
        refreshed = null
      }
      if (!alive.current) return
      onSaved(result, refreshed)
    } catch (cause) {
      if (alive.current) onBlocked(cause)
      const uncertain =
        storeCardWriteBlockedReason(cause) === null &&
        (storeCardWriteUncertain(cause, sent) ||
          (sent && cause instanceof ApiError && cause.status === 409))
      const message = apiErrorMessage(cause)
      if (alive.current && uncertain) {
        setUnknown(true)
        onUncertain()
      }
      throw new Error(
        uncertain
          ? `${message}。入账结果待核对，请关闭后按原流水号查回；请勿换号重复入卡。`
          : message,
        { cause },
      )
    }
  }

  return (
    <MutationDialog
      title="确认店存卡本金入卡"
      description="入卡会为老板生成或增加店存卡本金与收款记录。提交前已按原流水号重新读取服务端对象；同一请求号重复提交只返回原回执，不会重复入卡。"
      onClose={onClose}
      onSubmit={submit}
      submitText="确认入卡"
      confirmDiscard
      readOnly={locked || unknown}
      disabled={locked || unknown || !confirmed}
    >
      <dl className="grid grid-cols-2 gap-x-6 gap-y-3">
        <DataItem label="原银行流水号">
          <span className="font-mono">{entry.trade_no}</span>
        </DataItem>
        <DataItem label="实收人民币（分计）">
          {storeCardRmbDetail(entry.paid_fen)}
        </DataItem>
        <DataItem label="收款方 / 结算时间">
          <span className="font-mono">{entry.recipient_ref}</span>
          <span className="block">{formatDateTime(entry.settled_at)}</span>
        </DataItem>
        <DataItem label="凭证摘要">
          <span className="font-mono text-xs break-all">{entry.content_sha256}</span>
        </DataItem>
        <DataItem label="购卡原单号">
          <span className="font-mono">{order.order_no}</span>
        </DataItem>
        <DataItem label="购卡用途 / 卡号">
          {storeCardOrderKindLabel(order.kind)}（{order.kind}）·{" "}
          {order.card_id === null ? "开卡新卡" : `原卡 #${order.card_id}`}
        </DataItem>
        <DataItem label="老板编号 / 在店周期">
          #{order.boss_id} · 周期 {order.boss_cycle}
        </DataItem>
        <DataItem label="卡档编号 / 版本">
          #{order.product_id} · 第 {order.product_version} 版
        </DataItem>
        <DataItem label="原单应收">
          {storeCardRmbDetail(order.expected_fen)}
        </DataItem>
        <DataItem label="实收回执版本 / 发卡许可版本">
          回执第 {verification.receipt_version} 版 · 许可第{" "}
          {verification.policy_version ?? "—"} 版
        </DataItem>
        <DataItem label={`预计入卡本金（${unit}）`}>
          {creditedHundredths === null
            ? "—"
            : storeCardCoinText(creditedHundredths, unit)}
        </DataItem>
        <DataItem label="本次入卡请求号">
          <span className="font-mono text-xs break-all">{creditRequestId}</span>
        </DataItem>
        <DataItem label="核证经办 / 在店周期" className="col-span-2">
          #{verification.verified_by_id ?? "—"} · 周期{" "}
          {verification.verified_cycle ?? "—"} · 登记经办 #
          {entry.recorded_by_id} / 周期 {entry.recorded_cycle}
        </DataItem>
      </dl>
      <p className="text-xs text-muted-foreground">
        入账单位：店存卡本金按{unit}百分位记录（每 1 元人民币 = 10 {unit}，100 分人民币 = 10{" "}
        {unit}）。本次实收 {storeCardRmbDetail(entry.paid_fen)} 折合入卡{" "}
        {creditedHundredths === null
          ? "—"
          : storeCardCoinText(creditedHundredths, unit)}。
      </p>
      <label htmlFor={confirmId} className="flex items-start gap-2 text-sm">
        <Checkbox
          id={confirmId}
          className="mt-1 shrink-0"
          checked={confirmed}
          onCheckedChange={(checked) => setConfirmed(checked === true)}
        />
        <span>
          已核对入卡对象、原流水、购卡原单、人民币分与{unit}单位；使用原请求号{" "}
          {creditRequestId} 提交，若结果未知先按原流水号查回，不换号重复入卡。
        </span>
      </label>
      {unknown && (
        <PendingResult>
          入账结果待核对，请关闭后按原流水号查回；请勿换号重复入卡。
        </PendingResult>
      )}
    </MutationDialog>
  )
}

function StoreCardFundingWork({
  scopeKey,
  user,
  canRegister,
  canVerify,
}: {
  scopeKey: string
  user: SessionUser
  canRegister: boolean
  canVerify: boolean
}) {
  const unit = coinUnit()
  const userId = user.id
  const [serverLocked, setServerLocked] = useState("")
  const locked = serverLocked !== ""
  function noteUnavailable(cause: unknown) {
    const reason = storeCardWriteBlockedReason(cause)
    if (reason) setServerLocked((old) => old || reason)
  }

  const registrarRead = useLatestTask()
  const orderRead = useLatestTask()
  const bankRead = useLatestTask()
  const bankOrderRead = useLatestTask()
  const reversalRead = useLatestTask()
  const reversalOriginalRead = useLatestTask()
  const historyRead = useLatestTask()

  const [registrarTradeNo, setRegistrarTradeNo] = useState("")
  const [registrarQuery, setRegistrarQuery] = useState("")
  const [registrarEntry, setRegistrarEntry] = useState<StoreCardBankEntry | null>(null)
  const [registrarLoading, setRegistrarLoading] = useState(false)
  const [registrarError, setRegistrarError] = useState("")
  const [registrarNotice, setRegistrarNotice] = useState("")
  const [registerOpen, setRegisterOpen] = useState(false)

  async function readRegistrarBank(raw: string) {
    const tradeNo = normalizeTradeNo(raw)
    if (!tradeNo) {
      setRegistrarError("请输入1至64位原银行流水号。")
      return
    }
    setRegistrarQuery(tradeNo)
    const active = registrarRead.begin()
    setRegistrarLoading(true)
    setRegistrarError("")
    setRegistrarNotice("")
    setRegistrarEntry(null)
    try {
      assertStoreCardScope(scopeKey)
      const entry = await loadStoreCardBankEntry(tradeNo)
      if (!active()) return
      setRegistrarEntry(entry)
      setRegistrarTradeNo(entry.trade_no)
    } catch (cause) {
      if (!active()) return
      noteUnavailable(cause)
      setRegistrarError(apiErrorMessage(cause))
    } finally {
      if (active()) setRegistrarLoading(false)
    }
  }

  const [orderInput, setOrderInput] = useState("")
  const [orderQuery, setOrderQuery] = useState("")
  const [orderData, setOrderData] = useState<StoreCardPurchaseOrder | null>(null)
  const [orderLoading, setOrderLoading] = useState(false)
  const [orderError, setOrderError] = useState("")
  const [orderNotice, setOrderNotice] = useState("")
  const [prepareOpen, setPrepareOpen] = useState(false)

  async function readOrder(raw: string) {
    const orderNo = normalizeOrderNo(raw)
    if (!orderNo) {
      setOrderError("请输入1至64位原开卡或续充单号。")
      return
    }
    setOrderQuery(orderNo)
    const active = orderRead.begin()
    setOrderLoading(true)
    setOrderError("")
    setOrderNotice("")
    setOrderData(null)
    try {
      assertStoreCardScope(scopeKey)
      const order = await loadStoreCardOrder(orderNo)
      if (!active()) return
      setOrderData(order)
      setOrderInput(order.order_no)
    } catch (cause) {
      if (!active()) return
      noteUnavailable(cause)
      setOrderError(apiErrorMessage(cause))
    } finally {
      if (active()) setOrderLoading(false)
    }
  }

  const [bankInput, setBankInput] = useState("")
  const [bankQuery, setBankQuery] = useState("")
  const [bankEntry, setBankEntry] = useState<StoreCardBankEntry | null>(null)
  const [bankOrder, setBankOrder] = useState<StoreCardPurchaseOrder | null>(null)
  const [bankOrderLoading, setBankOrderLoading] = useState(false)
  const [bankOrderError, setBankOrderError] = useState("")
  const [bankLoading, setBankLoading] = useState(false)
  const [bankError, setBankError] = useState("")
  const [bankNotice, setBankNotice] = useState("")
  const [verifyOpen, setVerifyOpen] = useState(false)
  const [postOpen, setPostOpen] = useState(false)
  const [creditAttempts, setCreditAttempts] = useState<
    Record<string, { requestId: string; unknown: boolean }>
  >({})
  const [creditResult, setCreditResult] = useState<StoreCardCreditResult | null>(null)

  async function loadBankOrder(orderNo: string) {
    const active = bankOrderRead.begin()
    setBankOrderLoading(true)
    setBankOrderError("")
    setBankOrder(null)
    try {
      assertStoreCardScope(scopeKey)
      const order = await loadStoreCardOrder(orderNo)
      if (!active()) return
      setBankOrder(order)
    } catch (cause) {
      if (!active()) return
      noteUnavailable(cause)
      setBankOrderError(apiErrorMessage(cause))
    } finally {
      if (active()) setBankOrderLoading(false)
    }
  }

  async function readVerifierBank(raw: string) {
    const tradeNo = normalizeTradeNo(raw)
    if (!tradeNo) {
      setBankError("请输入1至64位原银行流水号。")
      return
    }
    setBankQuery(tradeNo)
    bankOrderRead.cancel()
    setBankOrder(null)
    setBankOrderLoading(false)
    setBankOrderError("")
    const active = bankRead.begin()
    setBankLoading(true)
    setBankError("")
    setBankNotice("")
    setCreditResult(null)
    setBankEntry(null)
    try {
      assertStoreCardScope(scopeKey)
      const entry = await loadStoreCardBankEntry(tradeNo)
      if (!active()) return
      setBankEntry(entry)
      setBankInput(entry.trade_no)
      const signature = storeCardCreditRequestSignature(entry)
      const priorUnknown =
        signature !== null && creditAttempts[signature]?.unknown === true
      setCreditAttempts((old) => {
        if (!signature || !old[signature]) return old
        if (entry.verification?.credit_id != null) {
          const next = { ...old }
          delete next[signature]
          return next
        }
        if (!old[signature].unknown) return old
        return { ...old, [signature]: { ...old[signature], unknown: false } }
      })
      if (entry.verification?.credit_id != null) {
        setBankNotice(
          `该流水已入卡，入账凭证 #${entry.verification.credit_id}；未重复入卡。`,
        )
      } else if (entry.verification?.status === "REVERSED") {
        setBankNotice("该笔到账已冲正，不能入卡。")
      } else if (priorUnknown) {
        setBankNotice("已按原流水查回：尚未入卡，可使用原请求号重试。")
      }
      if (entry.purchase_reference) void loadBankOrder(entry.purchase_reference)
    } catch (cause) {
      if (!active()) return
      noteUnavailable(cause)
      setBankError(apiErrorMessage(cause))
    } finally {
      if (active()) setBankLoading(false)
    }
  }

  const bankCreditSignature = bankEntry
    ? storeCardCreditRequestSignature(bankEntry)
    : null
  const bankAttempt = bankCreditSignature
    ? (creditAttempts[bankCreditSignature] ?? null)
    : null
  const bankVerifyCheck =
    bankEntry && bankEntry.settlement === "RECEIVED"
      ? storeCardBankVerifyCheck(bankEntry, bankOrder, userId)
      : null
  const bankPostCheck = bankEntry
    ? storeCardCreditPostCheck(bankEntry, bankOrder, userId)
    : null

  function openPostConfirm() {
    if (!bankEntry || !bankCreditSignature || locked) return
    if (!bankAttempt) {
      setCreditAttempts((old) => ({
        ...old,
        [bankCreditSignature]: {
          requestId: requestId(CREDIT_REQUEST_PREFIX),
          unknown: false,
        },
      }))
    }
    setPostOpen(true)
  }

  function handleVerifySaved(entry: StoreCardBankEntry) {
    setBankEntry(entry)
    setBankNotice(
      `已关联本店购卡原单并完成核证：实收回执第 ${
        entry.verification?.receipt_version ?? "—"
      } 版，发卡许可第 ${entry.verification?.policy_version ?? "—"} 版。`,
    )
    if (entry.purchase_reference) void loadBankOrder(entry.purchase_reference)
  }

  function handleCreditSaved(
    result: StoreCardCreditResult,
    refreshed: StoreCardBankEntry | null,
  ) {
    setCreditResult(result)
    setBankNotice(
      `已完成入卡：入账凭证 #${result.id}，卡号 #${result.card_id}，本次入卡 ${storeCardCoinText(
        result.credited,
        unit,
      )}。`,
    )
    setCreditAttempts((old) => {
      if (!bankCreditSignature) return old
      const next = { ...old }
      delete next[bankCreditSignature]
      return next
    })
    if (refreshed) {
      setBankEntry(refreshed)
    } else {
      setBankEntry((old) =>
        old?.verification
          ? {
              ...old,
              verification: { ...old.verification, credit_id: result.id },
            }
          : old,
      )
    }
  }

  function handleAlreadyPosted(entry: StoreCardBankEntry) {
    setBankEntry(entry)
    setCreditResult(null)
    setBankNotice(
      `已按原流水查回入账凭证 #${entry.verification?.credit_id ?? "—"}，未重复入卡。`,
    )
    setCreditAttempts((old) => {
      if (!bankCreditSignature) return old
      const next = { ...old }
      delete next[bankCreditSignature]
      return next
    })
  }

  function markCreditUncertain() {
    setCreditAttempts((old) => {
      if (!bankCreditSignature || !old[bankCreditSignature]) return old
      return {
        ...old,
        [bankCreditSignature]: { ...old[bankCreditSignature], unknown: true },
      }
    })
  }

  const [reversalInput, setReversalInput] = useState("")
  const [reversalQuery, setReversalQuery] = useState("")
  const [reversalEntry, setReversalEntry] = useState<StoreCardBankEntry | null>(null)
  const [reversalOriginal, setReversalOriginal] = useState<StoreCardBankEntry | null>(null)
  const [reversalOriginalLoading, setReversalOriginalLoading] = useState(false)
  const [reversalOriginalError, setReversalOriginalError] = useState("")
  const [reversalLoading, setReversalLoading] = useState(false)
  const [reversalError, setReversalError] = useState("")
  const [reversalNotice, setReversalNotice] = useState("")
  const [reversalOpen, setReversalOpen] = useState(false)

  async function loadReversalOriginal(tradeNo: string) {
    const active = reversalOriginalRead.begin()
    setReversalOriginalLoading(true)
    setReversalOriginalError("")
    setReversalOriginal(null)
    try {
      assertStoreCardScope(scopeKey)
      const original = await loadStoreCardBankEntry(tradeNo)
      if (!active()) return
      setReversalOriginal(original)
    } catch (cause) {
      if (!active()) return
      noteUnavailable(cause)
      setReversalOriginalError(apiErrorMessage(cause))
    } finally {
      if (active()) setReversalOriginalLoading(false)
    }
  }

  async function readReversalBank(raw: string) {
    const tradeNo = normalizeTradeNo(raw)
    if (!tradeNo) {
      setReversalError("请输入1至64位银行冲正流水号。")
      return
    }
    setReversalQuery(tradeNo)
    reversalOriginalRead.cancel()
    setReversalOriginal(null)
    setReversalOriginalLoading(false)
    setReversalOriginalError("")
    const active = reversalRead.begin()
    setReversalLoading(true)
    setReversalError("")
    setReversalNotice("")
    setReversalEntry(null)
    try {
      assertStoreCardScope(scopeKey)
      const entry = await loadStoreCardBankEntry(tradeNo)
      if (!active()) return
      setReversalEntry(entry)
      setReversalInput(entry.trade_no)
      if (entry.version >= 2) {
        setReversalNotice("该银行冲正已有核对记录，请核对原流水状态。")
      }
      if (entry.reverses_trade_no) {
        void loadReversalOriginal(entry.reverses_trade_no)
      }
    } catch (cause) {
      if (!active()) return
      noteUnavailable(cause)
      setReversalError(apiErrorMessage(cause))
    } finally {
      if (active()) setReversalLoading(false)
    }
  }

  const reversalCheck = reversalEntry
    ? storeCardReversalVerifyCheck(reversalEntry, userId)
    : null

  function handleReversalSaved(updated: StoreCardBankEntry) {
    setReversalEntry(updated)
    setReversalNotice(
      `已完成银行冲正核对：原流水 ${updated.trade_no} 核对人 #${updated.checked_by_id ?? "—"}，周期 ${updated.checked_cycle ?? "—"}。`,
    )
    if (updated.reverses_trade_no) {
      void loadReversalOriginal(updated.reverses_trade_no)
    }
  }

  const [historyInput, setHistoryInput] = useState("")
  const [historyQuery, setHistoryQuery] = useState("")
  const [historyCardId, setHistoryCardId] = useState<number | null>(null)
  const [historyRows, setHistoryRows] = useState<StoreCardHistoryItem[] | null>(null)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyError, setHistoryError] = useState("")

  async function readHistory(raw: string) {
    const cardId = parsePositiveIdInput(raw)
    if (cardId === null) {
      setHistoryError("请输入正整数卡号。")
      return
    }
    setHistoryQuery(raw.trim())
    const active = historyRead.begin()
    setHistoryLoading(true)
    setHistoryError("")
    setHistoryRows(null)
    setHistoryCardId(cardId)
    try {
      assertStoreCardScope(scopeKey)
      const rows = await loadStoreCardHistory(cardId)
      if (!active()) return
      setHistoryInput(String(cardId))
      setHistoryRows(rows)
    } catch (cause) {
      if (!active()) return
      noteUnavailable(cause)
      setHistoryError(apiErrorMessage(cause))
    } finally {
      if (active()) setHistoryLoading(false)
    }
  }

  function submitLookup(
    event: FormEvent<HTMLFormElement>,
    action: () => void,
  ) {
    event.preventDefault()
    action()
  }

  return (
    <div className="fin-page space-y-4">
      <PageHeader title="店存卡收款" />
      <div className="space-y-1 text-xs leading-5 text-muted-foreground">
        <p>
          当前账号 #{userId}：店存卡银行登记{canRegister ? "可用" : "未授权"}；店存卡实收核证
          {canVerify ? "可用" : "未授权"}。银行登记与核证须由两名不同经办办理，通用超级管理员权限不能替代专属角色。
        </p>
        <p>
          金额单位：银行原流水按人民币元录入并精确换算为分；店存卡本金按{unit}百分位记录，1
          元 = 10 {unit}。
        </p>
        <p>服务端开关或角色授权不可用时会拒绝操作，页面将停止写入并显示原因。</p>
      </div>
      {serverLocked && <Feedback message={serverLocked} />}

      {canRegister && (
        <FormSection
          title="银行原流水登记（登记员）"
          note="专属登记角色可登记本店银行到账或冲正原流水。登记后原流水与凭证不可修改或删除；核证由另一名经办办理。后端仅提供流水号入口，请按银行原凭证完整填写。"
        >
          <form
            className="flex flex-wrap items-end gap-3"
            onSubmit={(event) =>
              submitLookup(event, () => void readRegistrarBank(registrarTradeNo))
            }
          >
            <div className="min-w-72 space-y-2">
              <Label htmlFor="store-card-register-trade-no">原银行流水号</Label>
              <Input
                id="store-card-register-trade-no"
                value={registrarTradeNo}
                maxLength={64}
                autoComplete="off"
                spellCheck={false}
                placeholder="输入本店已登记的原银行流水号"
                disabled={registrarLoading}
                onChange={(event) => setRegistrarTradeNo(event.target.value)}
              />
            </div>
            <Button
              type="submit"
              variant="outline"
              disabled={registrarLoading || normalizeTradeNo(registrarTradeNo) === null}
            >
              查回原流水
            </Button>
            <Button
              type="button"
              disabled={locked || registrarLoading}
              onClick={() => setRegisterOpen(true)}
            >
              登记银行原流水
            </Button>
          </form>
          {registrarError && (
            <div className="mt-3">
              <Feedback
                message={registrarError}
                retry={
                  registrarQuery
                    ? () => void readRegistrarBank(registrarQuery)
                    : undefined
                }
              />
            </div>
          )}
          {registrarLoading && (
            <p role="status" className="mt-3 text-sm text-muted-foreground">
              正在读取本店银行原流水…
            </p>
          )}
          {registrarNotice && (
            <p role="status" className="mt-3 text-sm">
              {registrarNotice}
            </p>
          )}
          {registrarEntry && (
            <div className="mt-4 space-y-4">
              <BankEntryFacts entry={registrarEntry} />
              {canVerify && registrarEntry.verification !== undefined && (
                <section className="space-y-2" aria-label="核证状态">
                  <h3 className="text-sm font-semibold">核证与入卡</h3>
                  <VerificationFacts verification={registrarEntry.verification} />
                </section>
              )}
            </div>
          )}
        </FormSection>
      )}

      {canVerify && (
        <FormSection
          title="购卡原单（核证员）"
          note="专属核证角色可读取或准备本店真实购卡原单。后端只有编号入口，不提供老板、卡档或原卡查选，请按已核对的本店资料填写或按单号读取。"
        >
          <form
            className="flex flex-wrap items-end gap-3"
            onSubmit={(event) =>
              submitLookup(event, () => void readOrder(orderInput))
            }
          >
            <div className="min-w-72 space-y-2">
              <Label htmlFor="store-card-order-no">原开卡或续充单号</Label>
              <Input
                id="store-card-order-no"
                value={orderInput}
                maxLength={64}
                autoComplete="off"
                spellCheck={false}
                placeholder="输入本店真实购卡单号"
                disabled={orderLoading}
                onChange={(event) => setOrderInput(event.target.value)}
              />
            </div>
            <Button
              type="submit"
              variant="outline"
              disabled={orderLoading || normalizeOrderNo(orderInput) === null}
            >
              读取原单
            </Button>
            <Button
              type="button"
              disabled={locked || orderLoading}
              onClick={() => setPrepareOpen(true)}
            >
              准备购卡原单
            </Button>
          </form>
          {orderError && (
            <div className="mt-3">
              <Feedback
                message={orderError}
                retry={
                  orderQuery
                    ? () => void readOrder(orderQuery)
                    : undefined
                }
              />
            </div>
          )}
          {orderLoading && (
            <p role="status" className="mt-3 text-sm text-muted-foreground">
              正在读取本店购卡原单…
            </p>
          )}
          {orderNotice && (
            <p role="status" className="mt-3 text-sm">
              {orderNotice}
            </p>
          )}
          {orderData && (
            <div className="mt-4">
              <OrderFacts order={orderData} />
            </div>
          )}
        </FormSection>
      )}

      {canVerify && (
        <FormSection
          title="银行到账核对与入卡（核证员）"
          note="按本店银行到账原流水关联真实购卡原单并核证；入卡前会按原流水号重新核对对象、金额、版本与凭证摘要，并使用原请求号防止重复入卡。"
        >
          <form
            className="flex flex-wrap items-end gap-3"
            onSubmit={(event) =>
              submitLookup(event, () => void readVerifierBank(bankInput))
            }
          >
            <div className="min-w-72 space-y-2">
              <Label htmlFor="store-card-bank-trade-no">原银行到账流水号</Label>
              <Input
                id="store-card-bank-trade-no"
                value={bankInput}
                maxLength={64}
                autoComplete="off"
                spellCheck={false}
                placeholder="输入本店银行到账原流水号"
                disabled={bankLoading}
                onChange={(event) => setBankInput(event.target.value)}
              />
            </div>
            <Button
              type="submit"
              variant="outline"
              disabled={bankLoading || normalizeTradeNo(bankInput) === null}
            >
              读取银行流水
            </Button>
          </form>
          {bankError && (
            <div className="mt-3">
              <Feedback
                message={bankError}
                retry={
                  bankQuery ? () => void readVerifierBank(bankQuery) : undefined
                }
              />
            </div>
          )}
          {bankLoading && (
            <p role="status" className="mt-3 text-sm text-muted-foreground">
              正在读取本店银行到账原流水…
            </p>
          )}
          {bankNotice && (
            <p role="status" className="mt-3 text-sm">
              {bankNotice}
            </p>
          )}
          {bankEntry && (
            <div className="mt-4 space-y-4">
              <BankEntryFacts entry={bankEntry} />
              {bankEntry.settlement === "RECEIVED" ? (
                <>
                  <section className="space-y-2" aria-label="银行流水用途原单">
                    <h3 className="text-sm font-semibold">用途原单</h3>
                    {bankEntry.purchase_reference.trim() === "" ? (
                      <p className="text-sm text-muted-foreground">
                        银行原流水未登记用途单号，不能关联购卡原单；需登记员按原流水核对处理。
                      </p>
                    ) : bankOrderLoading ? (
                      <p role="status" className="text-sm text-muted-foreground">
                        正在读取用途原单…
                      </p>
                    ) : bankOrderError ? (
                      <Feedback
                        message={bankOrderError}
                        retry={() =>
                          void loadBankOrder(bankEntry.purchase_reference)
                        }
                      />
                    ) : bankOrder ? (
                      <OrderFacts order={bankOrder} />
                    ) : (
                      <p className="text-sm text-muted-foreground">
                        尚未读取用途原单。
                      </p>
                    )}
                  </section>
                  <section className="space-y-2" aria-label="核证与入卡状态">
                    <h3 className="text-sm font-semibold">核证与入卡</h3>
                    <VerificationFacts verification={bankEntry.verification} />
                    {bankEntry.verification === undefined && (
                      <p role="status" className="text-sm text-muted-foreground">
                        当前响应未返回核证信息，请重新读取银行流水。
                      </p>
                    )}
                    {bankEntry.verification?.status === "PENDING" && (
                      <p role="status" className="text-sm text-muted-foreground">
                        实收回执尚待核对，不能继续入卡。
                      </p>
                    )}
                    {bankEntry.verification === null && bankVerifyCheck && (
                      <div className="flex flex-wrap items-center gap-2">
                        <Button
                          type="button"
                          onClick={() => setVerifyOpen(true)}
                          disabled={!bankVerifyCheck.ok || locked || bankLoading}
                        >
                          核对并关联原单
                        </Button>
                        {!bankVerifyCheck.ok && (
                          <p role="status" className="text-sm text-muted-foreground">
                            {bankVerifyCheck.reason}
                          </p>
                        )}
                      </div>
                    )}
                    {bankEntry.verification?.status === "VERIFIED" &&
                      bankEntry.verification.credit_id === null && (
                        <div className="space-y-2">
                          {bankAttempt?.unknown ? (
                            <PendingResult>
                              上次入账结果待核对（原请求号{" "}
                              <span className="font-mono">
                                {bankAttempt.requestId}
                              </span>
                              ）。请先按原流水号查回，确认未入卡后再用原请求号重试，禁止换号重复入卡。
                            </PendingResult>
                          ) : null}
                          <div className="flex flex-wrap items-center gap-2">
                            <Button
                              type="button"
                              onClick={openPostConfirm}
                              disabled={
                                !bankPostCheck?.ok ||
                                locked ||
                                bankLoading ||
                                bankAttempt?.unknown === true
                              }
                            >
                              {bankAttempt ? "按原请求号确认入卡" : "确认入卡"}
                            </Button>
                            {bankAttempt?.unknown && (
                              <Button
                                type="button"
                                variant="outline"
                                disabled={bankLoading}
                                onClick={() =>
                                  void readVerifierBank(bankEntry.trade_no)
                                }
                              >
                                查回原流水
                              </Button>
                            )}
                          </div>
                          {bankPostCheck && !bankPostCheck.ok && (
                            <p role="status" className="text-sm text-muted-foreground">
                              {bankPostCheck.reason}
                            </p>
                          )}
                        </div>
                      )}
                  </section>
                  {creditResult && (
                    <CreditResultFacts result={creditResult} unit={unit} />
                  )}
                </>
              ) : (
                <p className="text-sm text-muted-foreground">
                  这是银行冲正流水，请在“银行冲正核对”中办理。
                </p>
              )}
            </div>
          )}
        </FormSection>
      )}

      {canVerify && (
        <FormSection
          title="银行冲正核对（核证员）"
          note="核对银行冲正原流水及关联原到账流水；银行登记与核证须由两名不同经办办理。后端仅提供冲正流水号入口。"
        >
          <form
            className="flex flex-wrap items-end gap-3"
            onSubmit={(event) =>
              submitLookup(event, () => void readReversalBank(reversalInput))
            }
          >
            <div className="min-w-72 space-y-2">
              <Label htmlFor="store-card-reversal-trade-no">银行冲正流水号</Label>
              <Input
                id="store-card-reversal-trade-no"
                value={reversalInput}
                maxLength={64}
                autoComplete="off"
                spellCheck={false}
                placeholder="输入本店银行冲正原流水号"
                disabled={reversalLoading}
                onChange={(event) => setReversalInput(event.target.value)}
              />
            </div>
            <Button
              type="submit"
              variant="outline"
              disabled={
                reversalLoading || normalizeTradeNo(reversalInput) === null
              }
            >
              读取冲正流水
            </Button>
          </form>
          {reversalError && (
            <div className="mt-3">
              <Feedback
                message={reversalError}
                retry={
                  reversalQuery
                    ? () => void readReversalBank(reversalQuery)
                    : undefined
                }
              />
            </div>
          )}
          {reversalLoading && (
            <p role="status" className="mt-3 text-sm text-muted-foreground">
              正在读取银行冲正原流水…
            </p>
          )}
          {reversalNotice && (
            <p role="status" className="mt-3 text-sm">
              {reversalNotice}
            </p>
          )}
          {reversalEntry && (
            <div className="mt-4 space-y-4">
              <BankEntryFacts entry={reversalEntry} />
              <section className="space-y-2" aria-label="关联原到账流水">
                <h3 className="text-sm font-semibold">关联原到账流水</h3>
                {reversalOriginalLoading ? (
                  <p role="status" className="text-sm text-muted-foreground">
                    正在读取原到账流水…
                  </p>
                ) : reversalOriginalError ? (
                  <Feedback
                    message={reversalOriginalError}
                    retry={
                      reversalEntry.reverses_trade_no
                        ? () =>
                            void loadReversalOriginal(
                              reversalEntry.reverses_trade_no ?? "",
                            )
                        : undefined
                    }
                  />
                ) : reversalOriginal ? (
                  <dl className="grid grid-cols-2 gap-x-6 gap-y-3">
                    <DataItem label="原到账流水号">
                      <span className="font-mono">{reversalOriginal.trade_no}</span>
                    </DataItem>
                    <DataItem label="原实收人民币（分计）">
                      {storeCardRmbDetail(reversalOriginal.paid_fen)}
                    </DataItem>
                    <DataItem label="已登记冲正">
                      {storeCardRmbDetail(
                        reversalOriginal.recorded_reversal_fen ?? 0,
                      )}
                    </DataItem>
                    <DataItem label="已核对冲正">
                      {storeCardRmbDetail(
                        reversalOriginal.checked_reversal_fen ?? 0,
                      )}
                    </DataItem>
                    <DataItem label="原登记经办 / 在店周期">
                      #{reversalOriginal.recorded_by_id} · 周期{" "}
                      {reversalOriginal.recorded_cycle}
                    </DataItem>
                  </dl>
                ) : (
                  <p className="text-sm text-muted-foreground">
                    尚未读取关联原到账流水。
                  </p>
                )}
              </section>
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  disabled={!reversalCheck?.ok || locked || reversalLoading}
                  onClick={() => setReversalOpen(true)}
                >
                  核对银行冲正
                </Button>
                {reversalCheck && !reversalCheck.ok && (
                  <p role="status" className="text-sm text-muted-foreground">
                    {reversalCheck.reason}
                  </p>
                )}
              </div>
            </div>
          )}
        </FormSection>
      )}

      {canVerify && (
        <FormSection
          title="卡收款历史（核证员）"
          note="按本店卡号读取卡收款历史，核对入账凭证、用途、经办时间与状态；金额为店存卡本金（店币百分位）。后端仅提供卡号入口。"
        >
          <form
            className="flex flex-wrap items-end gap-3"
            onSubmit={(event) =>
              submitLookup(event, () => void readHistory(historyInput))
            }
          >
            <div className="min-w-72 space-y-2">
              <Label htmlFor="store-card-history-card-id">店存卡号</Label>
              <Input
                id="store-card-history-card-id"
                inputMode="numeric"
                value={historyInput}
                autoComplete="off"
                placeholder="输入本店卡号"
                disabled={historyLoading}
                onChange={(event) => setHistoryInput(event.target.value)}
              />
            </div>
            <Button
              type="submit"
              variant="outline"
              disabled={
                historyLoading || parsePositiveIdInput(historyInput) === null
              }
            >
              读取卡历史
            </Button>
          </form>
          {historyError && (
            <div className="mt-3">
              <Feedback
                message={historyError}
                retry={
                  historyQuery
                    ? () => void readHistory(historyQuery)
                    : undefined
                }
              />
            </div>
          )}
          {historyLoading && (
            <p role="status" className="mt-3 text-sm text-muted-foreground">
              正在读取卡收款历史…
            </p>
          )}
          {historyRows !== null && (
            <div className="mt-4 space-y-2">
              <p className="text-sm">
                卡号 #{historyCardId ?? "—"} · 共 {historyRows.length} 条收款记录
              </p>
              {historyRows.length === 0 ? (
                <p role="status" className="text-sm text-muted-foreground">
                  本店该卡暂无店存卡收款记录。
                </p>
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead scope="col">入账凭证</TableHead>
                      <TableHead scope="col">收款类型</TableHead>
                      <TableHead scope="col">记录时间</TableHead>
                      <TableHead scope="col">核对状态</TableHead>
                      <TableHead scope="col" className="text-right">
                        入卡本金（{unit}）
                      </TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {historyRows.map((item, index) => (
                      <TableRow key={`${item.credit_id ?? "pending"}-${index}`}>
                        <TableCell className="font-mono">
                          {item.credit_id === null ? "—" : `#${item.credit_id}`}
                        </TableCell>
                        <TableCell>
                          {storeCardOrderKindLabel(item.kind)}（{item.kind}）
                        </TableCell>
                        <TableCell>{formatDateTime(item.recorded_at)}</TableCell>
                        <TableCell>
                          <Status
                            value={item.status}
                            label={storeCardHistoryStatusLabel(item.status)}
                            tone={item.status === "VERIFIED" ? "success" : "warning"}
                          />
                        </TableCell>
                        <TableCell className="text-right tabular-nums">
                          {item.credited_hundredths === null
                            ? "待核对"
                            : storeCardCoinText(item.credited_hundredths, unit)}
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              )}
            </div>
          )}
        </FormSection>
      )}

      {registerOpen && (
        <BankEntryDialog
          scopeKey={scopeKey}
          locked={locked}
          onBlocked={noteUnavailable}
          onClose={() => setRegisterOpen(false)}
          onSaved={(entry) => {
            setRegistrarEntry(entry)
            setRegistrarTradeNo(entry.trade_no)
            setRegistrarNotice(
              `已登记银行原流水 #${entry.id}（${bankSettlementLabel(entry.settlement)}）。`,
            )
          }}
        />
      )}
      {prepareOpen && (
        <PrepareOrderDialog
          scopeKey={scopeKey}
          locked={locked}
          onBlocked={noteUnavailable}
          onClose={() => setPrepareOpen(false)}
          onSaved={(order) => {
            setOrderData(order)
            setOrderInput(order.order_no)
            setOrderNotice(`已读取本店购卡原单 #${order.id}（${order.order_no}）。`)
          }}
        />
      )}
      {verifyOpen && bankEntry && bankOrder && bankEntry.settlement === "RECEIVED" && (
        <VerifyBankDialog
          scopeKey={scopeKey}
          userId={userId}
          entry={bankEntry}
          order={bankOrder}
          locked={locked}
          onBlocked={noteUnavailable}
          onClose={() => setVerifyOpen(false)}
          onSaved={handleVerifySaved}
        />
      )}
      {postOpen &&
        bankEntry &&
        bankOrder &&
        bankEntry.verification &&
        bankAttempt && (
          <PostCreditDialog
            scopeKey={scopeKey}
            userId={userId}
            entry={bankEntry}
            order={bankOrder}
            verification={bankEntry.verification}
            requestId={bankAttempt.requestId}
            locked={locked}
            onBlocked={noteUnavailable}
            onClose={() => setPostOpen(false)}
            onUncertain={markCreditUncertain}
            onAlreadyPosted={handleAlreadyPosted}
            onSaved={handleCreditSaved}
          />
        )}
      {reversalOpen &&
        reversalEntry &&
        reversalEntry.settlement === "REVERSED" && (
          <VerifyReversalDialog
            scopeKey={scopeKey}
            userId={userId}
            entry={reversalEntry}
            original={reversalOriginal}
            locked={locked}
            onBlocked={noteUnavailable}
            onClose={() => setReversalOpen(false)}
            onSaved={handleReversalSaved}
          />
        )}
    </div>
  )
}

export default function StoreCardFundingPage() {
  const auth = useAdminAuth()
  const user = auth.user
  if (!user || !canUseStoreCardFunding(user)) {
    return (
      <div className="fin-page space-y-4">
        <PageHeader title="店存卡收款" />
        <section className="saas-section">
          <h2>暂无访问权限</h2>
          <p className="saas-note">
            仅本店专属店存卡银行登记角色（store_card_bank_registrar 与
            store_card_cash:register）或核证角色（store_card_cash_verifier 与
            store_card_cash:verify）可进入；通用超级管理员权限不能替代这两个专属角色。
          </p>
        </section>
      </div>
    )
  }
  const scopeKey = storeCardFundingScope(
    user,
    auth.sessionId,
    auth.revision,
    getStoreSlug(),
  )
  return (
    <StoreCardFundingWork
      key={scopeKey}
      scopeKey={scopeKey}
      user={user}
      canRegister={canRegisterStoreCardBank(user)}
      canVerify={canVerifyStoreCardBank(user)}
    />
  )
}
