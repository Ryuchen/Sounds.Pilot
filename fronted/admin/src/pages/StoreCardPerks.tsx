import { useCallback, useEffect, useRef, useState, type FormEvent } from "react"
import {
  ApiError,
  STORE_CARD_PERK_KINDS,
  STORE_CARD_PERK_KIND_LABELS,
  STORE_CARD_PERK_STATUS_LABELS,
  apiErrorMessage,
  formatDateTime,
  getStoreSlug,
  parseStoreCardPerk,
  parseStoreCardPerkList,
  parseStoreCardTier,
  parseStoreCardTierList,
  requestId,
  storeStorageKey,
  type StoreCardPerk,
  type StoreCardTier,
} from "@pilot/shared"
import { request } from "@/api/request"
import { useAdminAuth } from "@/lib/auth"
import {
  buildPerkExtendPayload,
  buildPerkRedeemPayload,
  canEditStoreCardTiers,
  canFulfillStoreCardPerks,
  canReadStoreCardTiers,
  defaultPerkTemplateFormRow,
  parsePositiveIntegerText,
  parseServiceIdsText,
  validatePerkTemplateFormRows,
} from "@/lib/store-card-perks"
import {
  readPerkRequestIds,
  writePerkRequestIds,
  type PerkRequestIdStorage,
} from "@/lib/store-card-perk-request-ids"
import {
  blankStoreCardTierForm as blankTierForm,
  isStoreCardTierVersionConflict,
  resolveTierVersionRefresh,
  storeCardTierFormFromRow as formFromTier,
  type StoreCardTierFormState,
} from "@/lib/store-card-tier-conflict"
import { Feedback, FormSection, PageHeader, Status } from "@/components/business"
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
import { Label } from "@pilot/shared/ui"

const REVIEW_LABELS: Record<string, string> = {
  PENDING: "待审核",
  APPROVED: "已通过",
  REJECTED: "未通过",
  EXEMPT: "免审",
}

const SELECT_CLASS = "h-10 rounded-md border bg-background px-3 text-sm"

type TierFormState = StoreCardTierFormState

function perkRequestIdStorage(): PerkRequestIdStorage | null {
  return typeof sessionStorage === "undefined" ? null : sessionStorage
}

function extractPerksPayload(data: unknown): StoreCardPerk[] {
  if (data && typeof data === "object" && "perks" in data) {
    return parseStoreCardPerkList((data as { perks: unknown }).perks)
  }
  return parseStoreCardPerkList(data)
}

function statusTone(status: string): "success" | "muted" | "warning" | undefined {
  if (status === "AVAILABLE" || status === "REDEEMED") return "success"
  if (status === "EXPIRED") return "muted"
  if (status === "CLAIMED") return "warning"
  return undefined
}

export default function StoreCardPerksPage() {
  const { user } = useAdminAuth()
  const slug = getStoreSlug()
  const canEditTier = canEditStoreCardTiers(user)
  const canReadTier = canReadStoreCardTiers(user)
  const canFulfill = canFulfillStoreCardPerks(user)

  const [tiers, setTiers] = useState<StoreCardTier[]>([])
  const [tierForm, setTierForm] = useState<TierFormState>(blankTierForm)
  const [tierLoading, setTierLoading] = useState(false)
  const [tierError, setTierError] = useState<string | null>(null)
  const [tierNotice, setTierNotice] = useState<string | null>(null)
  const [tierBusy, setTierBusy] = useState(false)

  const [cardInput, setCardInput] = useState("")
  const [queriedCardId, setQueriedCardId] = useState<number | null>(null)
  const [perks, setPerks] = useState<StoreCardPerk[]>([])
  const [perksLoading, setPerksLoading] = useState(false)
  const [perkError, setPerkError] = useState<string | null>(null)
  const [perkNotice, setPerkNotice] = useState<string | null>(null)
  const [selectedPerkId, setSelectedPerkId] = useState<number | null>(null)
  const [redeemQty, setRedeemQty] = useState("1")
  const [redeemNote, setRedeemNote] = useState("")
  const [extendDays, setExtendDays] = useState("30")
  const [extendSource, setExtendSource] = useState<"STORE" | "PLATFORM">("STORE")
  const [extendReason, setExtendReason] = useState("")
  const [perkBusy, setPerkBusy] = useState(false)

  const requestIdsKey = storeStorageKey(
    `pilot:fronted:admin:store-card-perk-request-ids:v1:${user?.id ?? "anonymous"}`,
  )
  const requestIdsRef = useRef<Map<string, string> | null>(null)
  // 刷新页面后同一 (动作, 权益) 的未核对请求仍复用原 client_request_id，后端重放不重复核销。
  const perkRequestIds = () => {
    const current = requestIdsRef.current ?? readPerkRequestIds(perkRequestIdStorage(), requestIdsKey)
    requestIdsRef.current = current
    return current
  }
  useEffect(() => {
    requestIdsRef.current = readPerkRequestIds(perkRequestIdStorage(), requestIdsKey)
  }, [requestIdsKey])

  const loadTiers = useCallback(async (selectFirst: boolean): Promise<StoreCardTier[] | null> => {
    setTierLoading(true)
    try {
      const result = await request<unknown>({ url: "/store-card-funding/tiers/" })
      const rows = parseStoreCardTierList(result.data)
      setTiers(rows)
      setTierError(null)
      if (selectFirst && rows.length > 0) {
        const first = rows.at(0)
        if (first) setTierForm((prev) => (prev.productId === null && prev.name === "" ? formFromTier(first) : prev))
      }
      return rows
    } catch (error) {
      setTierError(apiErrorMessage(error))
      return null
    } finally {
      setTierLoading(false)
    }
  }, [])

  const refreshAfterVersionConflict = useCallback(async () => {
    const rows = await loadTiers(false)
    if (!rows) return
    const resolved = resolveTierVersionRefresh(rows, tierForm)
    setTierForm(resolved.form)
    if (resolved.found) {
      setTierError(null)
      setTierNotice("卡档已被他人更新，已回填服务端最新版本；你未保存的输入已被覆盖，请核对后重新保存。")
    } else {
      setTierNotice(null)
      setTierError("卡档已被他人更新或已删除，请重新选择卡档后再保存。")
    }
  }, [loadTiers, tierForm])

  useEffect(() => {
    if (!canReadTier) return
    let cancelled = false
    const run = async () => {
      await Promise.resolve()
      if (!cancelled) await loadTiers(true)
    }
    void run()
    return () => {
      cancelled = true
    }
  }, [canReadTier, slug, loadTiers])

  const loadPerks = useCallback(async (cardId: number) => {
    setPerksLoading(true)
    try {
      const result = await request<unknown>({ url: "/store-card-funding/perks/", params: { card_id: cardId } })
      const rows = extractPerksPayload(result.data)
      setPerks(rows)
      setPerkError(null)
      setSelectedPerkId((prev) => (prev !== null && rows.some((row) => row.id === prev) ? prev : rows[0]?.id ?? null))
    } catch (error) {
      setPerks([])
      setSelectedPerkId(null)
      setPerkError(apiErrorMessage(error))
    } finally {
      setPerksLoading(false)
    }
  }, [])

  const saveDraft = async (event: FormEvent) => {
    event.preventDefault()
    const opening = parsePositiveIntegerText(tierForm.openingFen, 1, 2_147_483_647, "开卡金额")
    const minimum = parsePositiveIntegerText(tierForm.minimumRenewalFen, 1, 2_147_483_647, "最低续充金额")
    const ceiling = parsePositiveIntegerText(tierForm.principalCeilingFen, 1, 2_147_483_647, "单卡本金上限")
    const rate = parsePositiveIntegerText(tierForm.priceRate, 1, 100, "卡价折扣率")
    const services = parseServiceIdsText(tierForm.serviceIds)
    const perksResult = validatePerkTemplateFormRows(tierForm.rows)
    if (!opening.ok) return setTierError(opening.message)
    if (!minimum.ok) return setTierError(minimum.message)
    if (!ceiling.ok) return setTierError(ceiling.message)
    if (!rate.ok) return setTierError(rate.message)
    if (!services.ok) return setTierError(services.message)
    if (!perksResult.ok) return setTierError(perksResult.message)
    if (!tierForm.name.trim()) return setTierError("请填写卡档名称")

    setTierBusy(true)
    try {
      const result = await request<unknown>({
        url: "/store-card-funding/tiers/",
        method: "POST",
        data: {
          configuration: {
            name: tierForm.name, opening_fen: opening.value, minimum_renewal_fen: minimum.value,
            principal_ceiling_fen: ceiling.value, price_rate: rate.value, eligible_service_ids: services.value,
            promised_perks: perksResult.items,
          },
          product_id: tierForm.productId,
          expected_version: tierForm.expectedVersion,
        },
      })
      const saved = parseStoreCardTier(result.data)
      setTiers((prev) => {
        const exists = prev.some((row) => row.id === saved.id)
        return exists ? prev.map((row) => (row.id === saved.id ? saved : row)) : [saved, ...prev]
      })
      setTierForm(formFromTier(saved))
      setTierError(null)
      setTierNotice(`卡档「${saved.name}」草稿已保存为第 ${saved.version} 版，当前审核状态：${REVIEW_LABELS[saved.review] ?? saved.review}。修改草稿需重新经平台审核后方可启用。`)
    } catch (error) {
      if (isStoreCardTierVersionConflict(error)) {
        await refreshAfterVersionConflict()
      } else {
        setTierError(apiErrorMessage(error))
        if (error instanceof ApiError && error.status === 409) void loadTiers(false)
      }
    } finally {
      setTierBusy(false)
    }
  }

  const toggleTierEnabled = async (enabled: boolean) => {
    if (tierForm.productId === null) return
    setTierBusy(true)
    try {
      const result = await request<unknown>({
        url: `/store-card-funding/tiers/${tierForm.productId}/enable/`,
        method: "POST",
        data: { enabled, expected_version: tierForm.expectedVersion },
      })
      const updated = parseStoreCardTier(result.data)
      setTiers((prev) => prev.map((row) => (row.id === updated.id ? updated : row)))
      setTierForm(formFromTier(updated))
      setTierError(null)
      setTierNotice(`卡档已${updated.enabled ? "启用" : "停用"}。`)
    } catch (error) {
      if (isStoreCardTierVersionConflict(error)) {
        await refreshAfterVersionConflict()
      } else {
        setTierError(apiErrorMessage(error))
      }
    } finally {
      setTierBusy(false)
    }
  }

  const queryPerks = (event?: FormEvent) => {
    event?.preventDefault()
    const parsed = parsePositiveIntegerText(cardInput, 1, Number.MAX_SAFE_INTEGER, "店存卡编号")
    if (!parsed.ok) {
      setPerkError(parsed.message)
      return
    }
    setQueriedCardId(parsed.value)
    void loadPerks(parsed.value)
  }

  const runPerkAction = async (action: "redeem" | "extend") => {
    const selected = perks.find((row) => row.id === selectedPerkId)
    if (!selected) return
    const signatureKey = `${action}:${selected.id}`
    const requestIds = perkRequestIds()
    const clientRequestId = requestIds.get(signatureKey) ?? requestId(`perk-${action}`)
    const built = action === "redeem"
      ? buildPerkRedeemPayload({
        quantityText: redeemQty, pendingQuantity: selected.claimed_quantity - selected.redeemed_quantity,
        expectedVersion: selected.version, clientRequestId, note: redeemNote,
      })
      : buildPerkExtendPayload({
        daysText: extendDays, reasonSource: extendSource, reason: extendReason,
        expectedVersion: selected.version, clientRequestId,
      })
    if (!built.ok) {
      setPerkError(built.message)
      setPerkNotice(null)
      return
    }
    requestIds.set(signatureKey, clientRequestId)
    writePerkRequestIds(perkRequestIdStorage(), requestIdsKey, requestIds)
    setPerkBusy(true)
    try {
      const response = await request<unknown>({
        url: `/store-card-funding/perks/${selected.id}/${action}/`,
        method: "POST",
        data: built.value,
      })
      const updated = parseStoreCardPerk(response.data)
      const replayed = typeof response === "object" && response !== null && "replayed" in response && response.replayed === true
      requestIds.delete(signatureKey)
      writePerkRequestIds(perkRequestIdStorage(), requestIdsKey, requestIds)
      setPerkNotice(replayed ? `已核对原请求，未重复写入（流水 #${updated.event_id ?? updated.id}）。` : (action === "redeem" ? "承诺权益核销已完成。" : "承诺权益申请期限已顺延。"))
      setPerkError(null)
      if (action === "redeem") setRedeemNote("")
      else setExtendReason("")
      if (queriedCardId !== null) await loadPerks(queriedCardId)
    } catch (error) {
      setPerkError(apiErrorMessage(error))
      setPerkNotice(null)
      if (error instanceof ApiError && (error.status === 409 || error.status === 400) && queriedCardId !== null) {
        void loadPerks(queriedCardId)
      }
    } finally {
      setPerkBusy(false)
    }
  }

  const selectedPerk = perks.find((row) => row.id === selectedPerkId) ?? null
  const selectedTier = tiers.find((row) => row.id === tierForm.productId) ?? null

  return (
    <div className="space-y-4">
      <PageHeader title="店存卡承诺权益" />
      <div className="space-y-1 text-xs leading-5 text-muted-foreground">
        <p>卡面承诺的赠礼、预约名额和赠陪按开卡凭证独立生成与核销，不走 OA，不影响卡内本金与店币钱包。</p>
        <p>申请窗口天数、份数、类型和顺延天数均在此配置或按次填写；草稿须由平台审核通过后方可启用，续充不重复发放承诺权益。</p>
      </div>

      {canFulfill && (
        <FormSection title="承诺权益核销与顺延" note="仅显示当前卡已申请的份额可核销；过期后已申请份额仍可核销兑现。">
          <form className="flex flex-wrap items-end gap-3" onSubmit={queryPerks}>
            <div className="space-y-1">
              <Label htmlFor="perk-card-id">店存卡编号</Label>
              <Input id="perk-card-id" value={cardInput} inputMode="numeric" className="w-48"
                onChange={(event) => setCardInput(event.target.value)} placeholder="输入老板店存卡编号" />
            </div>
            <Button type="submit" disabled={perksLoading}>{perksLoading ? "查询中…" : "查询承诺权益"}</Button>
          </form>
          <div className="mt-3">
            <Feedback message={perkError} retry={queriedCardId !== null ? () => void loadPerks(queriedCardId) : undefined} />
            {perkNotice && <p role="status" className="text-sm text-emerald-700">{perkNotice}</p>}
          </div>
          {queriedCardId !== null && !perksLoading && perks.length === 0 && !perkError && (
            <p className="mt-3 text-sm text-muted-foreground">该店存卡暂无卡面承诺权益记录。</p>
          )}
          {perks.length > 0 && (
            <>
              <div className="mt-4 rounded-md border">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>权益名称</TableHead>
                      <TableHead>类型</TableHead>
                      <TableHead>状态</TableHead>
                      <TableHead>份数（总/申请/核销）</TableHead>
                      <TableHead>申请截止时间</TableHead>
                      <TableHead className="text-center" data-table-action>操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {perks.map((perk) => (
                      <TableRow key={perk.id} data-state={selectedPerkId === perk.id ? "selected" : undefined}>
                        <TableCell>{perk.title}<span className="ml-1 text-xs text-muted-foreground">({perk.key})</span></TableCell>
                        <TableCell>{STORE_CARD_PERK_KIND_LABELS[perk.kind]}</TableCell>
                        <TableCell><Status value={perk.status} label={STORE_CARD_PERK_STATUS_LABELS[perk.status] ?? perk.status} tone={statusTone(perk.status)} /></TableCell>
                        <TableCell>{perk.total_quantity} / {perk.claimed_quantity} / {perk.redeemed_quantity}</TableCell>
                        <TableCell>{formatDateTime(perk.expires_at)}</TableCell>
                        <TableCell className="text-center" data-table-action>
                          <Button type="button" variant={selectedPerkId === perk.id ? "secondary" : "outline"}
                            aria-pressed={selectedPerkId === perk.id} onClick={() => setSelectedPerkId(perk.id)}>
                            {selectedPerkId === perk.id ? "处理中" : "选择"}
                          </Button>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
              {selectedPerk && (
                <div className="mt-4 grid grid-cols-2 gap-4">
                  <form className="space-y-3 rounded-md border p-4" onSubmit={(event) => { event.preventDefault(); void runPerkAction("redeem") }}>
                    <h3 className="text-sm font-semibold">核销：{selectedPerk.title}</h3>
                    <p className="text-xs text-muted-foreground">已申请未核销份额 {selectedPerk.claimed_quantity - selectedPerk.redeemed_quantity} 份，当前版本 v{selectedPerk.version}。</p>
                    <div className="space-y-1">
                      <Label htmlFor="redeem-qty">核销份数</Label>
                      <Input id="redeem-qty" value={redeemQty} inputMode="numeric" onChange={(event) => setRedeemQty(event.target.value)} />
                    </div>
                    <div className="space-y-1">
                      <Label htmlFor="redeem-note">核销凭证说明（必填）</Label>
                      <Input id="redeem-note" value={redeemNote} maxLength={200} placeholder="记录购卡凭证核对与交付情况" onChange={(event) => setRedeemNote(event.target.value)} />
                    </div>
                    <Button type="submit" disabled={perkBusy || selectedPerk.claimed_quantity - selectedPerk.redeemed_quantity <= 0}>
                      {perkBusy ? "处理中…" : "确认核销"}
                    </Button>
                  </form>
                  <form className="space-y-3 rounded-md border p-4" onSubmit={(event) => { event.preventDefault(); void runPerkAction("extend") }}>
                    <h3 className="text-sm font-semibold">期限顺延：{selectedPerk.title}</h3>
                    <p className="text-xs text-muted-foreground">未过期在原截止日顺延；已过期自处理时点起恢复对应天数。</p>
                    <div className="grid grid-cols-2 gap-3">
                      <div className="space-y-1">
                        <Label htmlFor="extend-days">顺延天数</Label>
                        <Input id="extend-days" value={extendDays} inputMode="numeric" onChange={(event) => setExtendDays(event.target.value)} />
                      </div>
                      <div className="space-y-1">
                        <Label htmlFor="extend-source">顺延原因归属</Label>
                        <select id="extend-source" className={SELECT_CLASS} value={extendSource} onChange={(event) => setExtendSource(event.target.value === "PLATFORM" ? "PLATFORM" : "STORE")}>
                          <option value="STORE">门店原因</option>
                          <option value="PLATFORM">平台原因</option>
                        </select>
                      </div>
                    </div>
                    <div className="space-y-1">
                      <Label htmlFor="extend-reason">顺延原因（必填）</Label>
                      <Input id="extend-reason" value={extendReason} maxLength={200} placeholder="填写具体顺延依据" onChange={(event) => setExtendReason(event.target.value)} />
                    </div>
                    <Button type="submit" variant="outline" disabled={perkBusy || selectedPerk.status === "REDEEMED"}>
                      {perkBusy ? "处理中…" : "确认顺延"}
                    </Button>
                  </form>
                </div>
              )}
            </>
          )}
        </FormSection>
      )}

      {canReadTier && (
        <FormSection title="卡档承诺权益配置表单" note="保存为版本化草稿，权益配置会写入审核快照；已有卡仅保留开卡时的权益快照，修改卡档只影响之后新开卡。">
          <div className="mb-4 flex flex-wrap items-end gap-3">
            <div className="space-y-1">
              <Label htmlFor="tier-select">选择已有卡档</Label>
              <select id="tier-select" className={`${SELECT_CLASS} w-72`} value={tierForm.productId ?? ""}
                onChange={(event) => {
                  const id = Number(event.target.value)
                  const found = tiers.find((row) => row.id === id)
                  if (found) setTierForm(formFromTier(found))
                }}>
                <option value="">新建卡档草稿（未选已有档）</option>
                {tiers.map((tier) => (
                  <option key={tier.id} value={tier.id}>#{tier.id} {tier.name}（第 {tier.version} 版 · {REVIEW_LABELS[tier.review] ?? tier.review} · {tier.enabled ? "已启用" : "未启用"}）</option>
                ))}
              </select>
            </div>
            <Button type="button" variant="outline" onClick={() => setTierForm(blankTierForm())}>新建空白卡档</Button>
            <Button type="button" variant="outline" disabled={tierLoading} onClick={() => void loadTiers(false)}>刷新列表</Button>
          </div>
          {selectedTier && (
            <p className="mb-3 text-xs text-muted-foreground">
              当前载入：#{selectedTier.id}，第 {selectedTier.version} 版，审核状态 {REVIEW_LABELS[selectedTier.review] ?? selectedTier.review}，{selectedTier.enabled ? "已启用" : "未启用"}。
            </p>
          )}
          <Feedback message={tierError} retry={canReadTier ? () => void loadTiers(false) : undefined} />
          {tierNotice && <p role="status" className="mb-3 text-sm text-emerald-700">{tierNotice}</p>}
          <form className="space-y-4" onSubmit={saveDraft}>
            <div className="grid grid-cols-3 gap-4">
              <div className="space-y-1">
                <Label htmlFor="tier-name">卡档名称</Label>
                <Input id="tier-name" value={tierForm.name} maxLength={80} disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, name: event.target.value }))} />
              </div>
              <div className="space-y-1">
                <Label htmlFor="tier-rate">卡价折扣率（整数百分比）</Label>
                <Input id="tier-rate" value={tierForm.priceRate} inputMode="numeric" disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, priceRate: event.target.value }))} />
              </div>
              <div className="space-y-1">
                <Label htmlFor="tier-services">适用服务编号（逗号分隔）</Label>
                <Input id="tier-services" value={tierForm.serviceIds} disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, serviceIds: event.target.value }))} />
              </div>
              <div className="space-y-1">
                <Label htmlFor="tier-open">开卡金额（人民币分）</Label>
                <Input id="tier-open" value={tierForm.openingFen} inputMode="numeric" disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, openingFen: event.target.value }))} />
              </div>
              <div className="space-y-1">
                <Label htmlFor="tier-min">单次最低续充（人民币分）</Label>
                <Input id="tier-min" value={tierForm.minimumRenewalFen} inputMode="numeric" disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, minimumRenewalFen: event.target.value }))} />
              </div>
              <div className="space-y-1">
                <Label htmlFor="tier-ceiling">单卡本金上限（人民币分）</Label>
                <Input id="tier-ceiling" value={tierForm.principalCeilingFen} inputMode="numeric" disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, principalCeilingFen: event.target.value }))} />
              </div>
            </div>

            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <h3 className="text-sm font-semibold">卡面承诺权益项（{tierForm.rows.length} 项）</h3>
                {canEditTier && tierForm.rows.length < 20 && (
                  <Button type="button" size="sm" variant="outline" onClick={() => setTierForm((prev) => ({
                    ...prev,
                    rows: [...prev.rows, { ...defaultPerkTemplateFormRow(), key: `perk-${prev.rows.length + 1}` }],
                  }))}>添加权益项</Button>
                )}
              </div>
              {tierForm.rows.length === 0 && <p className="text-xs text-muted-foreground">未配置卡面承诺权益，开卡后不会生成权益记录。</p>}
              {tierForm.rows.map((row, index) => (
                <div key={index} className="grid grid-cols-6 items-end gap-3 rounded-md border p-3">
                  <div className="space-y-1">
                    <Label htmlFor={`perk-key-${index}`}>权益编码</Label>
                    <Input id={`perk-key-${index}`} value={row.key} disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, rows: prev.rows.map((item, i) => (i === index ? { ...item, key: event.target.value } : item)) }))} />
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor={`perk-kind-${index}`}>类型</Label>
                    <select id={`perk-kind-${index}`} className={SELECT_CLASS} value={row.kind} disabled={!canEditTier}
                      onChange={(event) => setTierForm((prev) => ({ ...prev, rows: prev.rows.map((item, i) => (i === index ? { ...item, kind: event.target.value } : item)) }))}>
                      {STORE_CARD_PERK_KINDS.map((kind) => <option key={kind} value={kind}>{STORE_CARD_PERK_KIND_LABELS[kind]}</option>)}
                    </select>
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor={`perk-title-${index}`}>权益名称</Label>
                    <Input id={`perk-title-${index}`} value={row.title} maxLength={80} disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, rows: prev.rows.map((item, i) => (i === index ? { ...item, title: event.target.value } : item)) }))} />
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor={`perk-qty-${index}`}>份数</Label>
                    <Input id={`perk-qty-${index}`} value={row.quantity} inputMode="numeric" disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, rows: prev.rows.map((item, i) => (i === index ? { ...item, quantity: event.target.value } : item)) }))} />
                  </div>
                  <div className="space-y-1">
                    <Label htmlFor={`perk-days-${index}`}>申请窗口天数（默认 180）</Label>
                    <Input id={`perk-days-${index}`} value={row.claim_window_days} inputMode="numeric" disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, rows: prev.rows.map((item, i) => (i === index ? { ...item, claim_window_days: event.target.value } : item)) }))} />
                  </div>
                  <div className="flex items-end gap-2">
                    <div className="flex-1 space-y-1">
                      <Label htmlFor={`perk-service-${index}`}>服务 ID（可空）</Label>
                      <Input id={`perk-service-${index}`} value={row.service_id} inputMode="numeric" disabled={!canEditTier} onChange={(event) => setTierForm((prev) => ({ ...prev, rows: prev.rows.map((item, i) => (i === index ? { ...item, service_id: event.target.value } : item)) }))} />
                    </div>
                    {canEditTier && (
                      <Button type="button" size="xs" variant="ghost" onClick={() => setTierForm((prev) => ({ ...prev, rows: prev.rows.filter((_, i) => i !== index) }))}>移除</Button>
                    )}
                  </div>
                </div>
              ))}
            </div>
            {canEditTier && (
              <div className="flex flex-wrap gap-3">
                <Button type="submit" disabled={tierBusy}>{tierBusy ? "保存中…" : "保存卡档草稿"}</Button>
                {tierForm.productId !== null && selectedTier && (
                  <Button type="button" variant="outline" disabled={tierBusy} onClick={() => void toggleTierEnabled(!selectedTier.enabled)}>
                    {selectedTier.enabled ? "停用此卡档" : "启用此卡档（须已通过审核）"}
                  </Button>
                )}
              </div>
            )}
            {!canEditTier && <p className="text-xs text-muted-foreground">当前账号无 dictionary:edit 权限，仅可查看卡档与承诺权益配置。</p>}
          </form>
        </FormSection>
      )}
    </div>
  )
}
