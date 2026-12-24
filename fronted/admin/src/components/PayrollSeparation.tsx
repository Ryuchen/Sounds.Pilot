import { useCallback, useRef, useState } from "react"
import { toast } from "sonner"
import { getSession, getStoreSlug, useCurrentStore } from "@pilot/shared"
import { errorMessage, request } from "@/api/request"
import { DataTable, Feedback, MutationDialog, useLoad } from "@/components/business"
import {
  PayrollInput,
  PayrollNotice,
  PayrollSelect,
  PendingResult,
} from "@/components/PayrollFields"
import { Status } from "@/components/Status"
import { Button } from "@/components/ui/button"
import { Checkbox } from "@/components/ui/checkbox"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { LoaderCircle, ReceiptText, RefreshCw, X } from "@/components/ui/icons"
import {
  Sheet,
  SheetClose,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Textarea } from "@/components/ui/textarea"
import { Label } from "@pilot/shared/ui"
import { useAdminAuth } from "@/lib/auth"
import { formatDateTime } from "@/lib/format"
import { allPayrollOptions, percentText, rmb } from "@/lib/payroll"
import {
  buildCloseoutPayload,
  buildReemploymentPayload,
  buildReemploymentPlanPayload,
  closeoutMatches,
  findCloseoutSettlement,
  formatFenInput,
  parseCloseoutReceipt,
  parseConfirmedRunSnapshots,
  parsePerformanceWaiverPage,
  parseReemploymentPlanReceipt,
  parseReemploymentReceipt,
  parseReemploymentRefundWaiverPage,
  parseSalaryPlanOptions,
  parseSeparationAmountFen,
  parseSettlementPage,
  parseSettlementReadback,
  separationFailureKind,
  validateNote,
  validateReemploymentReason,
  validateReference,
  type CloseoutPayload,
  type CloseoutReceipt,
  type CursorListPage,
  type PerformanceWaiver,
  type ReemploymentPayload,
  type ReemploymentPlanReceipt,
  type ReemploymentRefundWaiver,
  type SeparationSalaryPlan,
  type SeparationSettlement,
  type SeparationStateFilter,
} from "@/lib/payroll-separation"

const endpoint = "/payroll/separation-settlements/"
const stateOptions: Array<[string, string]> = [
  ["all", "全部"],
  ["pending_reemployment", "待复职"],
  ["reemployed", "已复职"],
]

function currentScopeSignature() {
  const session = getSession("admin")
  return `${getStoreSlug()}:${session.sessionId}:${session.revision}`
}

function assertScope(scope: string) {
  if (currentScopeSignature() !== scope) {
    throw new Error("门店或登录状态已变化，请重新打开当前门店后再操作。")
  }
}

function validationMessage(validate: () => void) {
  try {
    validate()
    return ""
  } catch (cause) {
    return cause instanceof Error ? cause.message : "填写内容待核对。"
  }
}

async function fetchSettlementPage(
  state: SeparationStateFilter,
  afterId: number,
): Promise<CursorListPage<SeparationSettlement>> {
  const { data } = await request<unknown>({
    url: endpoint,
    params: {
      kind: "settlements",
      state,
      ...(afterId > 0 ? { after_id: afterId } : {}),
    },
  })
  return parseSettlementPage(data, afterId)
}

async function fetchSettlementById(id: number): Promise<SeparationSettlement | null> {
  const { data } = await request<unknown>({
    url: endpoint,
    params: { kind: "settlements", settlement_id: id },
  })
  return parseSettlementReadback(data, id)
}

async function fetchPerformanceWaiverPage(
  settlementId: number,
  afterId: number,
): Promise<CursorListPage<PerformanceWaiver>> {
  const { data } = await request<unknown>({
    url: endpoint,
    params: {
      settlement_id: settlementId,
      ...(afterId > 0 ? { after_id: afterId } : {}),
    },
  })
  return parsePerformanceWaiverPage(data, afterId)
}

async function fetchReemploymentRefundWaiverPage(
  settlementId: number,
  afterId: number,
): Promise<CursorListPage<ReemploymentRefundWaiver>> {
  const { data } = await request<unknown>({
    url: endpoint,
    params: {
      kind: "reemployment_refund",
      settlement_id: settlementId,
      ...(afterId > 0 ? { after_id: afterId } : {}),
    },
  })
  return parseReemploymentRefundWaiverPage(data, afterId)
}

async function fetchConfirmedRuns() {
  const { data } = await request<unknown>({ url: "/payroll/runs/" })
  return parseConfirmedRunSnapshots(data)
}

async function fetchActivePlans() {
  const rows = await allPayrollOptions("/salary-plans/", { is_active: true })
  return parseSalaryPlanOptions(rows)
}

async function readCloseoutByPayload(
  scope: string,
  payload: CloseoutPayload,
): Promise<SeparationSettlement | null> {
  let cursor = 0
  for (let page = 0; page < 100; page += 1) {
    const { data } = await request<unknown>({
      url: endpoint,
      params: {
        kind: "settlements",
        state: "all",
        account_id: payload.account_id,
        ...(cursor > 0 ? { after_id: cursor } : {}),
      },
    })
    if (currentScopeSignature() !== scope) {
      throw new Error("门店或登录状态已变化，请重新核对当前门店记录。")
    }
    const parsed = parseSettlementPage(data, cursor)
    const match = findCloseoutSettlement(parsed.list, payload)
    if (match) return match
    if (!parsed.hasMore) return null
    if (parsed.nextAfterId === null) throw new Error("结清列表游标缺失，请刷新后核对。")
    cursor = parsed.nextAfterId
  }
  throw new Error("结清记录较多，请刷新列表后人工核对。")
}

type CursorListState<T extends { id: number }> = {
  key: string
  rows: T[]
  hasMore: boolean
  nextAfterId: number | null
  loading: boolean
  error: string
}

function useCursorList<T extends { id: number }>({
  scope,
  queryKey,
  enabled,
  load,
}: {
  scope: string
  queryKey: string
  enabled: boolean
  load: (afterId: number) => Promise<CursorListPage<T>>
}) {
  const key = `${scope}|${queryKey}`
  const generation = useRef(0)
  const loadingRef = useRef(false)
  const [more, setMore] = useState<CursorListState<T>>({
    key: "",
    rows: [],
    hasMore: false,
    nextAfterId: null,
    loading: false,
    error: "",
  })
  const first = useLoad(
    async () => (enabled ? load(0) : null),
    [enabled, queryKey],
  )
  const firstData = first.data
  const active = more.key === key ? more : null
  const rows = [...(firstData?.list ?? []), ...(active?.rows ?? [])]
  const hasMore = active ? active.hasMore : firstData?.hasMore ?? false
  const nextAfterId = active ? active.nextAfterId : firstData?.nextAfterId ?? null
  const firstReload = first.reload
  const reload = useCallback(async () => {
    generation.current += 1
    setMore({ key: "", rows: [], hasMore: false, nextAfterId: null, loading: false, error: "" })
    await firstReload()
  }, [firstReload])
  const loadMore = useCallback(async () => {
    if (!enabled || loadingRef.current || !hasMore || nextAfterId === null) return
    const cursor = nextAfterId
    const activeKey = key
    const generationAtStart = generation.current
    loadingRef.current = true
    setMore((old) => ({
      key: activeKey,
      rows: old.key === activeKey ? old.rows : [],
      hasMore: old.key === activeKey ? old.hasMore : true,
      nextAfterId: old.key === activeKey ? old.nextAfterId : cursor,
      loading: true,
      error: "",
    }))
    try {
      const page = await load(cursor)
      if (generation.current !== generationAtStart) return
      setMore((old) => {
        if (old.key !== activeKey) return old
        const seen = new Set<number>([
          ...(firstData?.list ?? []).map((item) => item.id),
          ...old.rows.map((item) => item.id),
        ])
        const added = page.list.filter((item) => !seen.has(item.id))
        return {
          ...old,
          rows: [...old.rows, ...added],
          hasMore: page.hasMore,
          nextAfterId: page.nextAfterId,
          loading: false,
          error: "",
        }
      })
    } catch (cause) {
      if (generation.current !== generationAtStart) return
      const message = errorMessage(cause)
      setMore((old) => old.key === activeKey ? { ...old, loading: false, error: message } : old)
    } finally {
      loadingRef.current = false
    }
  }, [enabled, hasMore, nextAfterId, key, load, firstData])
  return {
    rows,
    hasMore,
    loading: first.loading,
    error: first.error,
    hasSnapshot: !!firstData,
    reload,
    loadMore,
    loadingMore: active?.loading ?? false,
    moreError: active?.error ?? "",
  }
}

export default function PayrollSeparation() {
  const store = useCurrentStore()
  const auth = useAdminAuth()
  const scope = `${store.slug}:${auth.sessionId}:${auth.revision}`
  return (
    <PayrollSeparationSection
      key={scope}
      scope={scope}
      canView={auth.hasPerm("salary:view")}
      canConfirm={auth.hasPerm("salary:confirm")}
    />
  )
}

function PayrollSeparationSection({
  scope,
  canView,
  canConfirm,
}: {
  scope: string
  canView: boolean
  canConfirm: boolean
}) {
  const [opened, setOpened] = useState(false)
  return (
    <details
      onToggle={(event) => {
        if (event.currentTarget.open) setOpened(true)
      }}
    >
      <summary className="flex cursor-pointer items-center rounded-md py-2 text-sm font-semibold outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50">
        离职结清与复职
        <span className="ml-2 text-xs font-normal text-muted-foreground">
          结清记录、免追明细与复职薪资方案
        </span>
      </summary>
      <div className="pt-3">
        {opened ? (
          <PayrollSeparationBody
            scope={scope}
            canView={canView}
            canConfirm={canConfirm}
          />
        ) : null}
      </div>
    </details>
  )
}

type CloseoutDraft = {
  runId: string
  accountId: string
  amountText: string
  reference: string
  note: string
  allWagesSettled: boolean
}

const emptyCloseoutDraft: CloseoutDraft = {
  runId: "",
  accountId: "",
  amountText: "",
  reference: "",
  note: "",
  allWagesSettled: false,
}

function hasCloseoutDraft(draft: CloseoutDraft) {
  return (
    draft.runId !== "" ||
    draft.accountId !== "" ||
    draft.amountText !== "" ||
    draft.reference !== "" ||
    draft.note !== "" ||
    draft.allWagesSettled
  )
}

type CloseoutPending = {
  payload: CloseoutPayload
  settlementId?: number
  message: string
}

type PendingReemployment = {
  payload: ReemploymentPayload
  message: string
}

function PayrollSeparationBody({
  scope,
  canView,
  canConfirm,
}: {
  scope: string
  canView: boolean
  canConfirm: boolean
}) {
  const [stateFilter, setStateFilter] = useState<SeparationStateFilter>("all")
  const list = useCursorList({
    scope,
    queryKey: `settlements:${stateFilter}`,
    enabled: canView,
    load: (afterId) => fetchSettlementPage(stateFilter, afterId),
  })
  const [detail, setDetail] = useState<{
    id: number
    initial: SeparationSettlement
    returnFocus: HTMLElement | null
  } | null>(null)
  const [closeoutOpen, setCloseoutOpen] = useState(false)
  const [closeoutReturnFocus, setCloseoutReturnFocus] = useState<HTMLElement | null>(null)
  const [closeoutDraft, setCloseoutDraft] = useState<CloseoutDraft>(emptyCloseoutDraft)
  const [closeoutPending, setCloseoutPending] = useState<CloseoutPending | null>(null)
  const [reemployPending, setReemployPending] = useState<Record<number, PendingReemployment>>({})
  const [planPending, setPlanPending] = useState<Record<number, string>>({})
  if (!canView) {
    return (
      <div
        role="alert"
        className="rounded-lg border border-destructive/30 bg-destructive/5 px-4 py-3 text-sm"
      >
        <p className="font-medium">当前账号没有薪资查看权限</p>
        <p className="mt-1 text-xs leading-5 text-muted-foreground">
          离职结清记录与免追明细需要薪资查看权限；权限恢复后可重新展开读取。
        </p>
      </div>
    )
  }
  return (
    <div className="space-y-4">
      <DataTable
        title="离职结清记录"
        titleIcon={ReceiptText}
        description="按门店查看已登记结清与复职状态，点开记录核对免追明细"
        rows={list.rows}
        rowKey="id"
        loading={list.loading}
        error={list.error}
        retry={list.reload}
        snapshotAvailable={list.hasSnapshot}
        empty={stateFilter === "all" ? "本店暂无离职结清记录" : "当前筛选下没有结清记录"}
        emptyDescription={
          stateFilter === "all"
            ? "办理离职结清后会在此显示，可点开记录查看免追明细。"
            : "可切换结清状态查看其他记录。"
        }
        toolbar={
          <div className="flex flex-wrap items-end justify-between gap-3">
            <div className="w-48">
              <PayrollSelect
                label="结清状态"
                value={stateFilter}
                options={stateOptions}
                onChange={(value) => {
                  if (value === "all" || value === "pending_reemployment" || value === "reemployed") {
                    setStateFilter(value)
                  }
                }}
              />
            </div>
            <div className="flex flex-wrap items-center gap-2 pb-0.5">
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={list.loading}
                onClick={() => void list.reload()}
              >
                <RefreshCw className="size-4" aria-hidden="true" />
                刷新记录
              </Button>
              {canConfirm && (
                <Button
                  type="button"
                  size="sm"
                  onClick={(event) => {
                    setCloseoutReturnFocus(event.currentTarget)
                    setCloseoutOpen(true)
                  }}
                >
                  {closeoutPending ? "继续核对原结清" : "办理离职结清"}
                </Button>
              )}
            </div>
          </div>
        }
        columns={[
          {
            key: "employee",
            label: "员工",
            render: (row) => (
              <>
                <p className="font-medium">{row.accountName || "姓名待核对"}</p>
                <p className="mt-1 text-xs text-muted-foreground">
                  账号 {row.accountNo}
                </p>
              </>
            ),
          },
          {
            key: "month",
            label: "结清快照",
            render: (row) => (
              <>
                <p>{row.month}</p>
                <p className="mt-1 text-xs text-muted-foreground">
                  结清编号 #{row.id}
                </p>
              </>
            ),
          },
          {
            key: "settled_fen",
            label: "结清金额（元）",
            render: (row) => rmb(row.settledFen),
          },
          {
            key: "reference",
            label: "线下凭证",
            className: "max-w-64 whitespace-normal",
            render: (row) => (
              <>
                <p>{row.reference || "—"}</p>
                {row.note && (
                  <p className="mt-1 text-xs whitespace-normal text-muted-foreground">
                    {row.note}
                  </p>
                )}
              </>
            ),
          },
          {
            key: "status",
            label: "状态",
            render: (row) => (
              <Status
                label={row.reemploymentId ? "已复职" : "待复职"}
                tone={row.reemploymentId ? "success" : "warning"}
              />
            ),
          },
          {
            key: "confirmed_at",
            label: "确认时间",
            render: (row) => formatDateTime(row.confirmedAt),
          },
          {
            key: "actions",
            label: "操作",
            render: (row) => {
              const rowId: unknown = row.id
              const settlement = typeof rowId === "number"
                ? list.rows.find((item) => item.id === rowId)
                : undefined
              if (!settlement) return null
              return (
                <Button
                  type="button"
                  actionTone="read"
                  size="sm"
                  variant="outline"
                  onClick={(event) =>
                    setDetail({
                      id: settlement.id,
                      initial: settlement,
                      returnFocus: event.currentTarget,
                    })
                  }
                >
                  查看记录与免追
                </Button>
              )
            },
          },
        ]}
      />
      <CursorFooter
        count={list.rows.length}
        hasMore={list.hasMore}
        loading={list.loadingMore}
        error={list.moreError}
        onLoadMore={() => void list.loadMore()}
      />
      {closeoutOpen && (
        <CloseoutDialog
          scope={scope}
          canConfirm={canConfirm}
          draft={closeoutDraft}
          onDraftChange={setCloseoutDraft}
          pending={closeoutPending}
          onPendingChange={setCloseoutPending}
          onClose={() => {
            setCloseoutOpen(false)
            if (!closeoutPending) setCloseoutDraft(emptyCloseoutDraft)
          }}
          onSaved={(row) => {
            setCloseoutPending(null)
            setCloseoutDraft(emptyCloseoutDraft)
            setCloseoutOpen(false)
            setDetail({ id: row.id, initial: row, returnFocus: closeoutReturnFocus })
            void list.reload()
          }}
        />
      )}
      {detail && (
        <SeparationDetailDrawer
          key={detail.id}
          scope={scope}
          initial={detail.initial}
          returnFocus={detail.returnFocus}
          canConfirm={canConfirm}
          reemployPending={reemployPending[detail.id] ?? null}
          planPending={planPending[detail.id] ?? null}
          onReemployPendingChange={(value) =>
            setReemployPending((old) => {
              const next = { ...old }
              if (value) next[detail.id] = value
              else delete next[detail.id]
              return next
            })
          }
          onPlanPendingChange={(value) =>
            setPlanPending((old) => {
              const next = { ...old }
              if (value) next[detail.id] = value
              else delete next[detail.id]
              return next
            })
          }
          onClose={() => setDetail(null)}
          onChanged={() => void list.reload()}
        />
      )}
    </div>
  )
}

function CursorFooter({
  count,
  hasMore,
  loading,
  error,
  onLoadMore,
}: {
  count: number
  hasMore: boolean
  loading: boolean
  error: string
  onLoadMore: () => void
}) {
  if (!count && !hasMore && !error) return null
  return (
    <div className="space-y-2">
      {error ? <Feedback message={error} retry={onLoadMore} /> : null}
      <div className="flex items-center justify-between gap-3 text-xs text-muted-foreground">
        <span>已加载 {count} 条</span>
        {hasMore && !error ? (
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={loading}
            onClick={onLoadMore}
          >
            {loading && <LoaderCircle className="size-4 animate-spin" aria-hidden="true" />}
            {loading ? "正在加载更多" : "加载更多"}
          </Button>
        ) : null}
      </div>
    </div>
  )
}

function CloseoutDialog({
  scope,
  canConfirm,
  draft,
  onDraftChange,
  pending,
  onPendingChange,
  onClose,
  onSaved,
}: {
  scope: string
  canConfirm: boolean
  draft: CloseoutDraft
  onDraftChange: (value: CloseoutDraft) => void
  pending: CloseoutPending | null
  onPendingChange: (value: CloseoutPending | null) => void
  onClose: () => void
  onSaved: (row: SeparationSettlement) => void
}) {
  const runs = useLoad(() => fetchConfirmedRuns(), [])
  const lock = useRef(false)
  const [checking, setChecking] = useState(false)
  const [checkError, setCheckError] = useState("")
  const [notFound, setNotFound] = useState(false)
  const [permissionLost, setPermissionLost] = useState(false)
  const snapshots = runs.data ?? []
  const recoverable = !!pending || hasCloseoutDraft(draft)
  const selectedRun = snapshots.find((run) => String(run.runId) === draft.runId) ?? null
  const selectedEmployee =
    selectedRun?.lines.find((line) => String(line.accountId) === draft.accountId) ?? null
  const amountError = selectedEmployee && draft.amountText.trim()
    ? validationMessage(() => {
        parseSeparationAmountFen(draft.amountText, selectedEmployee.totalFen)
      })
    : ""
  const referenceError = draft.reference.trim()
    ? validationMessage(() => {
        validateReference(draft.reference)
      })
    : ""
  const noteError = validationMessage(() => {
    validateNote(draft.note)
  })
  const locked = !!pending || !canConfirm || permissionLost
  const ready =
    !runs.loading &&
    !runs.error &&
    !!selectedEmployee &&
    !!draft.amountText.trim() &&
    !amountError &&
    !!draft.reference.trim() &&
    !referenceError &&
    !noteError &&
    draft.allWagesSettled &&
    canConfirm &&
    !permissionLost &&
    !pending
  if (!recoverable && !snapshots.length) {
    return (
      <Dialog
        open
        onOpenChange={(open) => {
          if (!open) onClose()
        }}
      >
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>办理离职结清</DialogTitle>
            <DialogDescription>
              仅对已确认工资快照登记线下结清；员工须已离职停用且无后续薪资安排，服务端会再次核验。
            </DialogDescription>
          </DialogHeader>
          {runs.error ? (
            <Feedback message={runs.error} retry={runs.reload} />
          ) : runs.loading ? (
            <p role="status" className="text-sm text-muted-foreground">
              正在读取已确认工资快照…
            </p>
          ) : (
            <PayrollNotice>
              本店暂无可办理结清的已确认工资快照。请先在“月度薪资核算”确认对应月份工资，再重新读取。
            </PayrollNotice>
          )}
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              关闭
            </Button>
            {!runs.error ? (
              <Button
                type="button"
                disabled={runs.loading}
                onClick={() => void runs.reload()}
              >
                {runs.loading && (
                  <LoaderCircle className="size-4 animate-spin" aria-hidden="true" />
                )}
                {runs.loading ? "正在读取" : "重新读取"}
              </Button>
            ) : null}
          </DialogFooter>
        </DialogContent>
      </Dialog>
    )
  }
  function update(patch: Partial<CloseoutDraft>) {
    onDraftChange({ ...draft, ...patch })
  }
  async function checkOriginal() {
    if (!pending || checking || lock.current) return
    if (currentScopeSignature() !== scope) return
    lock.current = true
    const currentPending = pending
    setChecking(true)
    setCheckError("")
    setNotFound(false)
    try {
      const row = currentPending.settlementId
        ? await fetchSettlementById(currentPending.settlementId)
        : await readCloseoutByPayload(scope, currentPending.payload)
      if (currentScopeSignature() !== scope) return
      if (!row) {
        setNotFound(true)
        onPendingChange({
          ...currentPending,
          message: "未找到对应的结清记录。请刷新列表核对，不要重复提交。",
        })
        return
      }
      if (
        !closeoutMatches(row, currentPending.payload) ||
        (currentPending.settlementId && row.id !== currentPending.settlementId)
      ) {
        setNotFound(true)
        onPendingChange({
          ...currentPending,
          message: "原结清记录与提交内容不一致，请刷新列表核对，不要重复提交。",
        })
        return
      }
      toast.success("原结清记录已核对")
      onSaved(row)
    } catch (cause) {
      if (currentScopeSignature() === scope) setCheckError(errorMessage(cause))
    } finally {
      setChecking(false)
      lock.current = false
    }
  }
  return (
    <MutationDialog
      title="办理离职结清"
      description="仅对已确认工资快照登记线下结清；员工须已离职停用且无后续薪资安排，服务端会再次核验。"
      onClose={onClose}
      submitText="确认线下已结"
      confirmDiscard
      disabled={!ready}
      onSubmit={async () => {
        if (lock.current) throw new Error("结清登记正在处理中，请勿重复提交。")
        lock.current = true
        try {
          assertScope(scope)
          if (!selectedEmployee) throw new Error("请先从已确认快照选择员工。")
          const payload = buildCloseoutPayload({
            employee: selectedEmployee,
            amountText: draft.amountText,
            reference: draft.reference,
            note: draft.note,
            allWagesSettled: draft.allWagesSettled,
          })
          let response: unknown = null
          try {
            response = (
              await request<unknown>({
                url: endpoint,
                method: "POST",
                data: payload,
              })
            ).data
          } catch (cause) {
            const kind = separationFailureKind(cause)
            if (kind === "denied") {
              setPermissionLost(true)
              throw new Error("当前账号没有薪资结清操作权限，已保留原填写内容。", { cause })
            }
            if (kind === "unknown") {
              const message = "结清登记结果待核对。请先核对原结清记录，不要重复提交；原填写内容已保留。"
              onPendingChange({ payload, message })
              throw new Error(message, { cause })
            }
            throw cause
          }
          if (currentScopeSignature() !== scope) {
            throw new Error("门店或登录状态已变化，请重新读取当前门店记录。")
          }
          let receipt: CloseoutReceipt | undefined
          try {
            receipt = parseCloseoutReceipt(response, payload)
            const row = await fetchSettlementById(receipt.id)
            if (
              !row ||
              row.id !== receipt.id ||
              !closeoutMatches(row, payload)
            ) {
              throw new Error("结清回执与原记录不一致。")
            }
            toast.success(`离职结清已登记，结算编号 #${receipt.id}`)
            onSaved(row)
          } catch (cause) {
            if (currentScopeSignature() !== scope) throw cause
            const message = "结清已提交，但原结清记录回读待核对；请先核对原结清记录，不要重复提交。"
            if (receipt) onPendingChange({ payload, settlementId: receipt.id, message })
            else onPendingChange({ payload, message })
            throw new Error(message, { cause })
          }
        } finally {
          lock.current = false
        }
      }}
    >
      <Feedback message={runs.error} retry={runs.reload} />
      {!canConfirm || permissionLost ? (
        <p role="alert" className="text-sm text-destructive">
          当前账号没有薪资结清操作权限，已保留原填写内容；权限恢复后再提交。
        </p>
      ) : null}
      {runs.data && !snapshots.length && !runs.loading ? (
        <PayrollNotice>
          暂无可办理结清的已确认工资快照，请先在“月度薪资核算”确认对应月份工资。
        </PayrollNotice>
      ) : null}
      <PayrollSelect
        label="已确认工资快照"
        required
        value={draft.runId}
        disabled={locked || runs.loading || !!runs.error}
        options={snapshots.map((run): [string, string] => [
          String(run.runId),
          `${run.month} · ${run.confirmedAt ? formatDateTime(run.confirmedAt) : "确认时间待核对"}`,
        ])}
        onChange={(value) => update({ runId: value, accountId: "", amountText: "" })}
      />
      <PayrollSelect
        label="员工（来自快照）"
        required
        value={draft.accountId}
        disabled={!selectedRun || locked || runs.loading || !!runs.error}
        options={(selectedRun?.lines ?? []).map((line): [string, string] => [
          String(line.accountId),
          `${line.accountName} · ${line.planName || "方案待核对"}${line.positionName ? ` / ${line.positionName}` : ""} · ${rmb(line.totalFen)}`,
        ])}
        onChange={(value) => {
          const line = selectedRun?.lines.find((item) => String(item.accountId) === value)
          update({
            accountId: value,
            amountText: line ? formatFenInput(line.totalFen) : "",
          })
        }}
      />
      {selectedEmployee ? (
        <dl className="grid grid-cols-2 gap-x-6 gap-y-2 rounded-md border p-3 text-sm">
          <div>
            <dt className="text-xs text-muted-foreground">结清月份</dt>
            <dd className="mt-1">{selectedEmployee.month}</dd>
          </div>
          <div>
            <dt className="text-xs text-muted-foreground">员工与方案</dt>
            <dd className="mt-1">
              {selectedEmployee.accountName} · {selectedEmployee.planName || "方案待核对"}
              {selectedEmployee.positionName ? ` / ${selectedEmployee.positionName}` : ""}
            </dd>
          </div>
          <div>
            <dt className="text-xs text-muted-foreground">已确认快照合计</dt>
            <dd className="mt-1 tabular-nums">{rmb(selectedEmployee.totalFen)}</dd>
          </div>
          <div>
            <dt className="text-xs text-muted-foreground">快照编号</dt>
            <dd className="mt-1 tabular-nums">#{selectedEmployee.runId}</dd>
          </div>
        </dl>
      ) : null}
      <div className="space-y-1">
        <PayrollInput
          label="线下实际结清金额（人民币元）"
          money
          required
          value={draft.amountText}
          disabled={locked || !selectedEmployee}
          hint={
            selectedEmployee
              ? `须与已确认快照合计 ¥${formatFenInput(selectedEmployee.totalFen)} 一致；只登记线下已结清，不由页面打款。`
              : "请先选择已确认快照与员工。"
          }
          onChange={(value) => update({ amountText: value })}
        />
        {amountError ? (
          <p role="alert" className="text-xs text-destructive">
            {amountError}
          </p>
        ) : null}
      </div>
      <div className="space-y-1">
        <PayrollInput
          label="线下结清凭证编号或说明"
          required
          value={draft.reference}
          disabled={locked || !selectedEmployee}
          hint="填写线下打款或签收凭证编号、简要说明，最多 200 字。"
          onChange={(value) => update({ reference: value })}
        />
        {referenceError ? (
          <p role="alert" className="text-xs text-destructive">
            {referenceError}
          </p>
        ) : null}
      </div>
      <div className="space-y-2">
        <Label htmlFor="payroll-separation-note">结清核对说明</Label>
        <Textarea
          id="payroll-separation-note"
          rows={3}
          maxLength={500}
          value={draft.note}
          disabled={locked || !selectedEmployee}
          onChange={(event) => update({ note: event.target.value })}
        />
        {noteError ? (
          <p role="alert" className="text-xs text-destructive">
            {noteError}
          </p>
        ) : null}
      </div>
      <label className="flex items-start gap-3 text-sm leading-6">
        <Checkbox
          name="payroll_separation_all_wages_settled"
          className="mt-1 shrink-0"
          checked={draft.allWagesSettled}
          disabled={locked || !selectedEmployee}
          onCheckedChange={(checked) =>
            update({ allWagesSettled: checked === true })
          }
        />
        <span>
          我已核对此前全部工资并在线下结清；本次仅登记结清事实，不由系统打款。
        </span>
      </label>
      {pending ? (
        <div className="space-y-2">
          <PendingResult>{pending.message}</PendingResult>
          {checkError ? <Feedback message={checkError} retry={() => void checkOriginal()} /> : null}
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={checking}
              onClick={() => void checkOriginal()}
            >
              {checking && <LoaderCircle className="size-4 animate-spin" aria-hidden="true" />}
              {checking ? "正在核对原记录" : "核对原结清记录"}
            </Button>
            {notFound ? (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={checking}
                onClick={() => {
                  onPendingChange(null)
                  onDraftChange(emptyCloseoutDraft)
                  onClose()
                }}
              >
                已核对无匹配记录，关闭并重置
              </Button>
            ) : null}
          </div>
        </div>
      ) : null}
    </MutationDialog>
  )
}

function SeparationDetailDrawer({
  scope,
  initial,
  returnFocus,
  canConfirm,
  reemployPending,
  planPending,
  onReemployPendingChange,
  onPlanPendingChange,
  onClose,
  onChanged,
}: {
  scope: string
  initial: SeparationSettlement
  returnFocus: HTMLElement | null
  canConfirm: boolean
  reemployPending: PendingReemployment | null
  planPending: string | null
  onReemployPendingChange: (value: PendingReemployment | null) => void
  onPlanPendingChange: (value: string | null) => void
  onClose: () => void
  onChanged: () => void
}) {
  const read = useLoad(async () => {
    const row = await fetchSettlementById(initial.id)
    if (!row) throw new Error("未找到该离职结清记录，请刷新列表核对。")
    return row
  }, [initial.id])
  const performance = useCursorList({
    scope,
    queryKey: `performance:${initial.id}`,
    enabled: true,
    load: (afterId) => fetchPerformanceWaiverPage(initial.id, afterId),
  })
  const reemploymentRefunds = useCursorList({
    scope,
    queryKey: `reemployment-refund:${initial.id}`,
    enabled: true,
    load: (afterId) => fetchReemploymentRefundWaiverPage(initial.id, afterId),
  })
  const [reemployOpen, setReemployOpen] = useState(false)
  const [planOpen, setPlanOpen] = useState(false)
  const [reemployReason, setReemployReason] = useState(reemployPending?.payload.reason ?? "")
  const [planId, setPlanId] = useState("")
  const [lastPlanReceipt, setLastPlanReceipt] = useState<{
    reemploymentId: number
    receipt: ReemploymentPlanReceipt
  } | null>(null)
  const row = read.data
  function closeReemploy() {
    setReemployOpen(false)
    if (!reemployPending) setReemployReason("")
    void read.reload()
    onChanged()
  }
  return (
    <Sheet
      open
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <SheetContent
        side="right"
        showCloseButton={false}
        className="w-full max-w-[calc(100vw-1rem)] sm:max-w-2xl"
        onCloseAutoFocus={(event) => {
          if (returnFocus?.isConnected) {
            event.preventDefault()
            returnFocus.focus()
          }
        }}
      >
        <SheetClose asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="absolute top-4 right-4 z-10"
            aria-label="关闭离职结清记录"
          >
            <X className="size-4" aria-hidden="true" />
          </Button>
        </SheetClose>
        <SheetHeader className="pr-14">
          <SheetTitle>离职结清记录 #{initial.id}</SheetTitle>
          <SheetDescription>
            按结算编号回读原记录，核对员工、结清金额、线下凭证与免追明细。
          </SheetDescription>
        </SheetHeader>
        <div className="min-h-0 flex-1 space-y-6 overflow-y-auto p-6">
          {read.error ? <Feedback message={read.error} retry={read.reload} /> : null}
          {row ? (
            <SettlementRecordFields row={row} />
          ) : !read.error ? (
            <p role="status" className="text-sm text-muted-foreground">
              正在读取结清原记录…
            </p>
          ) : null}
          {read.loading && row ? (
            <p role="status" className="text-xs text-muted-foreground">
              正在重新读取原记录…
            </p>
          ) : null}
          {row ? (
            <div className="flex flex-wrap items-center gap-2">
              {row.reemploymentId === null && canConfirm ? (
                <Button
                  type="button"
                  size="sm"
                  onClick={() => setReemployOpen(true)}
                >
                  {reemployPending ? "核对复职记录" : "登记复职"}
                </Button>
              ) : null}
              {row.reemploymentId !== null && canConfirm ? (
                <Button
                  type="button"
                  size="sm"
                  onClick={() => setPlanOpen(true)}
                >
                  {planPending ? "核对复职薪资方案" : "设置复职薪资方案"}
                </Button>
              ) : null}
            </div>
          ) : null}
          {row && !canConfirm ? (
            <p className="text-xs leading-5 text-muted-foreground">
              当前账号仅可查看；登记复职与设置复职薪资方案需要薪资确认权限。
            </p>
          ) : null}
          {row?.reemploymentId === null && reemployPending && !reemployOpen ? (
            <PayrollNotice>
              复职登记结果待核对；请先核对原结清记录，不要重复提交。
            </PayrollNotice>
          ) : null}
          {row && row.reemploymentId !== null && planPending && !planOpen ? (
            <div className="space-y-2">
              <PayrollNotice>{planPending}</PayrollNotice>
              {canConfirm ? (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => {
                    onPlanPendingChange(null)
                    setPlanId("")
                  }}
                >
                  已核对后续薪资预览，清除待核对状态
                </Button>
              ) : null}
            </div>
          ) : null}
          {lastPlanReceipt && row?.reemploymentId === lastPlanReceipt.reemploymentId ? (
            <PayrollNotice>
              本次已设置复职薪资方案：{lastPlanReceipt.receipt.planName} · 第{" "}
              {lastPlanReceipt.receipt.planRevision} 版（生效时间{" "}
              {formatDateTime(lastPlanReceipt.receipt.effectiveAt)}）。服务端暂未提供已设置复职方案的查询回执。
            </PayrollNotice>
          ) : null}
          <section className="space-y-3">
            <DataTable
              title="离职绩效免追"
              titleIcon={ReceiptText}
              description="结清后旧退款绩效不再追扣"
              rows={performance.rows}
              loading={performance.loading}
              error={performance.error}
              retry={performance.reload}
              snapshotAvailable={performance.hasSnapshot}
              empty="暂无离职绩效免追记录"
              emptyDescription="该结清记录暂无离职后的旧退款绩效免追。"
              columns={[
                {
                  key: "original_run_id",
                  label: "原工资与退款",
                  render: (item) => (
                    <>
                      <p>原工资快照 #{item.originalRunId}</p>
                      <p className="mt-1 text-xs text-muted-foreground">
                        {item.refundId
                          ? `退款 #${item.refundId}`
                          : item.addonRefundId
                            ? `附加退款 #${item.addonRefundId}`
                            : "退款来源待核对"}
                      </p>
                    </>
                  ),
                },
                {
                  key: "amount_fen",
                  label: "免追金额",
                  align: "right",
                  className: "tabular-nums",
                  render: (item) => rmb(item.amountFen),
                },
                {
                  key: "reason",
                  label: "原因与记录时间",
                  className: "max-w-56 whitespace-normal",
                  render: (item) => (
                    <>
                      <p>{item.reason}</p>
                      <p className="mt-1 text-xs text-muted-foreground">
                        {formatDateTime(item.createdAt)}
                      </p>
                    </>
                  ),
                },
              ]}
            />
            <CursorFooter
              count={performance.rows.length}
              hasMore={performance.hasMore}
              loading={performance.loadingMore}
              error={performance.moreError}
              onLoadMore={() => void performance.loadMore()}
            />
          </section>
          <section className="space-y-3">
            <DataTable
              title="复职退款免追"
              titleIcon={ReceiptText}
              description="复职后按原周期来源登记的真实退款免追"
              rows={reemploymentRefunds.rows}
              loading={reemploymentRefunds.loading}
              error={reemploymentRefunds.error}
              retry={reemploymentRefunds.reload}
              snapshotAvailable={reemploymentRefunds.hasSnapshot}
              empty="暂无复职退款免追记录"
              emptyDescription="该结清记录暂无复职后的原周期退款免追。"
              columns={[
                {
                  key: "plan_id",
                  label: "复职方案与退款来源",
                  render: (item) => (
                    <>
                      <p>
                        复职方案 #{item.planId} · 原周期快照 #{item.sourceRunId}
                      </p>
                      <p className="mt-1 text-xs text-muted-foreground">
                        {item.refundId
                          ? `退款 #${item.refundId}`
                          : item.addonRefundId
                            ? `附加退款 #${item.addonRefundId}`
                            : "退款来源待核对"}{" "}
                        · 支付 #{item.sourcePaymentId}
                      </p>
                    </>
                  ),
                },
                {
                  key: "waived_performance",
                  label: "免追绩效",
                  align: "right",
                  className: "tabular-nums",
                  render: (item) =>
                    item.waivedPerformanceFen === null
                      ? "—"
                      : rmb(item.waivedPerformanceFen),
                },
                {
                  key: "reason",
                  label: "原因与记录时间",
                  className: "max-w-56 whitespace-normal",
                  render: (item) => (
                    <>
                      <p>{item.reason}</p>
                      <p className="mt-1 text-xs text-muted-foreground">
                        {formatDateTime(item.createdAt)}
                      </p>
                    </>
                  ),
                },
              ]}
            />
            <p className="text-xs leading-5 text-muted-foreground">
              服务端当前未返回复职退款免追的绩效金额时保留为「—」，不据此推算。
            </p>
            <CursorFooter
              count={reemploymentRefunds.rows.length}
              hasMore={reemploymentRefunds.hasMore}
              loading={reemploymentRefunds.loadingMore}
              error={reemploymentRefunds.moreError}
              onLoadMore={() => void reemploymentRefunds.loadMore()}
            />
          </section>
        </div>
        {row && reemployOpen && (
          <ReemployDialog
            scope={scope}
            settlement={row}
            reason={reemployReason}
            onReasonChange={setReemployReason}
            canConfirm={canConfirm}
            pending={reemployPending}
            onPendingChange={onReemployPendingChange}
            onClose={closeReemploy}
          />
        )}
        {row && planOpen && (
          <ReemploymentPlanDialog
            scope={scope}
            settlement={row}
            planId={planId}
            onPlanIdChange={setPlanId}
            canConfirm={canConfirm}
            pending={planPending}
            onPendingChange={onPlanPendingChange}
            onSaved={(receipt) => {
              if (row.reemploymentId !== null) {
                setLastPlanReceipt({ reemploymentId: row.reemploymentId, receipt })
              }
            }}
            onClose={() => {
              setPlanOpen(false)
              if (!planPending) setPlanId("")
            }}
          />
        )}
      </SheetContent>
    </Sheet>
  )
}

function SettlementRecordFields({ row }: { row: SeparationSettlement }) {
  return (
    <dl className="grid grid-cols-2 gap-x-6 gap-y-3 rounded-lg border p-4 text-sm">
      <div>
        <dt className="text-xs text-muted-foreground">员工</dt>
        <dd className="mt-1">
          {row.accountName || "姓名待核对"}
          <span className="mt-1 block text-xs text-muted-foreground">
            账号 {row.accountNo}
          </span>
        </dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">结清快照与状态</dt>
        <dd className="mt-1">
          {row.month} ·{" "}
          <Status
            label={row.reemploymentId ? "已复职" : "待复职"}
            tone={row.reemploymentId ? "success" : "warning"}
          />
          <span className="mt-1 block text-xs text-muted-foreground">
            快照 #{row.finalRunId}
          </span>
        </dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">结清金额</dt>
        <dd className="mt-1 tabular-nums">{rmb(row.settledFen)}</dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">确认时间</dt>
        <dd className="mt-1">{formatDateTime(row.confirmedAt)}</dd>
      </div>
      <div className="col-span-2">
        <dt className="text-xs text-muted-foreground">线下结清凭证</dt>
        <dd className="mt-1 whitespace-pre-wrap">{row.reference || "—"}</dd>
      </div>
      <div className="col-span-2">
        <dt className="text-xs text-muted-foreground">结清核对说明</dt>
        <dd className="mt-1 whitespace-pre-wrap">{row.note || "—"}</dd>
      </div>
      {row.reemploymentId !== null && (
        <div className="col-span-2">
          <dt className="text-xs text-muted-foreground">复职登记</dt>
          <dd className="mt-1">
            复职记录 #{row.reemploymentId}
            {row.reemployedAt ? ` · ${formatDateTime(row.reemployedAt)}` : ""}
          </dd>
        </div>
      )}
    </dl>
  )
}

function ReemployDialog({
  scope,
  settlement,
  reason,
  onReasonChange,
  canConfirm,
  pending,
  onPendingChange,
  onClose,
}: {
  scope: string
  settlement: SeparationSettlement
  reason: string
  onReasonChange: (value: string) => void
  canConfirm: boolean
  pending: PendingReemployment | null
  onPendingChange: (value: PendingReemployment | null) => void
  onClose: () => void
}) {
  const lock = useRef(false)
  const [checking, setChecking] = useState(false)
  const [checkError, setCheckError] = useState("")
  const [notFound, setNotFound] = useState(false)
  const [permissionLost, setPermissionLost] = useState(false)
  const reasonError = reason.trim()
    ? validationMessage(() => {
        validateReemploymentReason(reason)
      })
    : ""
  const locked = !!pending || !canConfirm || permissionLost
  async function checkOriginal() {
    if (!pending || checking || lock.current) return
    if (currentScopeSignature() !== scope) return
    lock.current = true
    setChecking(true)
    setCheckError("")
    setNotFound(false)
    try {
      const row = await fetchSettlementById(settlement.id)
      if (currentScopeSignature() !== scope) return
      if (!row) {
        setNotFound(true)
        onPendingChange({
          ...pending,
          message: "未找到原结清记录，请刷新列表核对，不要重复提交。",
        })
        return
      }
      if (row.reemploymentId !== null) {
        if (row.accountId !== settlement.accountId) {
          setNotFound(true)
          onPendingChange({
            ...pending,
            message: "原结清记录员工与本次复职不一致，请刷新列表核对，不要重复提交。",
          })
          return
        }
        onPendingChange(null)
        toast.success("原复职登记已核对")
        onClose()
        return
      }
      setNotFound(true)
      onPendingChange({
        ...pending,
        message: "未找到复职登记记录，请刷新列表核对，不要重复提交。",
      })
    } catch (cause) {
      if (currentScopeSignature() === scope) setCheckError(errorMessage(cause))
    } finally {
      setChecking(false)
      lock.current = false
    }
  }
  return (
    <MutationDialog
      title="登记员工复职"
      description={`为「${settlement.accountName || `账号 ${settlement.accountNo}`}」登记复职。请先在员工管理中重新启用该员工后台账号；服务端会核对最近一次离职结清。`}
      onClose={onClose}
      submitText="登记复职"
      confirmDiscard
      disabled={!canConfirm || !!pending || permissionLost || !reason.trim() || !!reasonError}
      onSubmit={async () => {
        if (lock.current) throw new Error("复职登记正在处理中，请勿重复提交。")
        lock.current = true
        try {
          assertScope(scope)
          const payload = buildReemploymentPayload(settlement, reason)
          let response: unknown = null
          try {
            response = (
              await request<unknown>({
                url: endpoint,
                method: "POST",
                data: payload,
              })
            ).data
          } catch (cause) {
            const kind = separationFailureKind(cause)
            if (kind === "denied") {
              setPermissionLost(true)
              throw new Error("当前账号没有薪资操作权限，已保留原填写内容。", { cause })
            }
            if (kind === "unknown") {
              const message = "复职登记结果待核对。请先核对原结清记录，不要重复提交；原填写内容已保留。"
              onPendingChange({ payload, message })
              throw new Error(message, { cause })
            }
            throw cause
          }
          if (currentScopeSignature() !== scope) {
            throw new Error("门店或登录状态已变化，请重新读取当前门店记录。")
          }
          try {
            const receipt = parseReemploymentReceipt(response, settlement, payload.reason)
            const row = await fetchSettlementById(settlement.id)
            if (
              !row ||
              row.reemploymentId !== receipt.id ||
              row.accountId !== settlement.accountId
            ) {
              throw new Error("复职回执与原结清记录不一致。")
            }
            toast.success(`员工复职已登记，复职记录 #${receipt.id}`)
          } catch (cause) {
            if (currentScopeSignature() !== scope) throw cause
            const message = "复职已提交，但原结清记录回读待核对；请先核对原结清记录，不要重复提交。"
            onPendingChange({ payload, message })
            throw new Error(message, { cause })
          }
        } finally {
          lock.current = false
        }
      }}
    >
      {!canConfirm || permissionLost ? (
        <p role="alert" className="text-sm text-destructive">
          当前账号没有薪资操作权限，已保留原填写内容；权限恢复后再提交。
        </p>
      ) : null}
      <PayrollNotice>
        复职仅登记重新入职事实，不改权限或工资方案；复职后的薪资按后续选择的启用方案及版本生效。
      </PayrollNotice>
      <div className="space-y-1">
        <Label htmlFor="payroll-reemploy-reason">复职原因</Label>
        <Textarea
          id="payroll-reemploy-reason"
          rows={3}
          maxLength={500}
          value={reason}
          disabled={locked}
          onChange={(event) => onReasonChange(event.target.value)}
        />
        {reasonError ? (
          <p role="alert" className="text-xs text-destructive">
            {reasonError}
          </p>
        ) : null}
      </div>
      {pending ? (
        <div className="space-y-2">
          <PendingResult>{pending.message}</PendingResult>
          {checkError ? <Feedback message={checkError} retry={() => void checkOriginal()} /> : null}
          <div className="flex flex-wrap gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={checking}
              onClick={() => void checkOriginal()}
            >
              {checking && <LoaderCircle className="size-4 animate-spin" aria-hidden="true" />}
              {checking ? "正在核对原记录" : "核对复职记录"}
            </Button>
            {notFound ? (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={checking}
                onClick={() => {
                  onPendingChange(null)
                  onReasonChange("")
                  onClose()
                }}
              >
                已核对无复职记录，关闭并重置
              </Button>
            ) : null}
          </div>
        </div>
      ) : null}
    </MutationDialog>
  )
}

function ReemploymentPlanDialog({
  scope,
  settlement,
  planId,
  onPlanIdChange,
  canConfirm,
  pending,
  onPendingChange,
  onSaved,
  onClose,
}: {
  scope: string
  settlement: SeparationSettlement
  planId: string
  onPlanIdChange: (value: string) => void
  canConfirm: boolean
  pending: string | null
  onPendingChange: (value: string | null) => void
  onSaved: (receipt: ReemploymentPlanReceipt) => void
  onClose: () => void
}) {
  const plans = useLoad(() => fetchActivePlans(), [])
  const lock = useRef(false)
  const [permissionLost, setPermissionLost] = useState(false)
  const planList = plans.data ?? []
  const selectedPlan =
    planList.find((plan) => String(plan.id) === planId) ?? null
  const locked = !!pending || !canConfirm || permissionLost
  return (
    <MutationDialog
      title="设置复职薪资方案"
      description={`为复职记录 #${settlement.reemploymentId ?? "—"} 选择启用中的真实薪资方案；保存内容绑定所选方案当前修订号。`}
      onClose={onClose}
      submitText="保存复职薪资方案"
      confirmDiscard
      disabled={!canConfirm || !!pending || permissionLost || !selectedPlan || !!plans.error}
      readOnly={!!pending || !canConfirm || permissionLost}
      onSubmit={async () => {
        if (lock.current) throw new Error("复职薪资方案保存中，请勿重复提交。")
        lock.current = true
        try {
          assertScope(scope)
          if (!selectedPlan) throw new Error("请选择启用中的真实薪资方案。")
          const payload = buildReemploymentPlanPayload(settlement, selectedPlan)
          let response: unknown = null
          try {
            response = (
              await request<unknown>({
                url: endpoint,
                method: "POST",
                data: payload,
              })
            ).data
          } catch (cause) {
            const kind = separationFailureKind(cause)
            if (kind === "denied") {
              setPermissionLost(true)
              throw new Error("当前账号没有薪资操作权限，已保留原方案选择。", { cause })
            }
            if (kind === "unknown") {
              const message =
                "复职薪资方案保存结果待核对。服务端暂未提供复职方案记录回读，请先核对员工后续薪资预览，不要重复提交；原方案选择已保留。"
              onPendingChange(message)
              throw new Error(message, { cause })
            }
            if (kind === "conflict" || kind === "invalid") void plans.reload()
            throw cause
          }
          if (currentScopeSignature() !== scope) {
            throw new Error("门店或登录状态已变化，请重新读取当前门店记录。")
          }
          try {
            const receipt = parseReemploymentPlanReceipt(response, payload, selectedPlan)
            toast.success(`复职薪资方案已设置：${receipt.planName} · 第 ${receipt.planRevision} 版`)
            onSaved(receipt)
          } catch (cause) {
            if (currentScopeSignature() !== scope) throw cause
            const message =
              "复职薪资方案已提交，但回执待核对。服务端暂未提供复职方案记录回读，请先核对员工后续薪资预览，不要重复提交。"
            onPendingChange(message)
            throw new Error(message, { cause })
          }
        } finally {
          lock.current = false
        }
      }}
    >
      <Feedback message={plans.error} retry={plans.reload} />
      {!canConfirm || permissionLost ? (
        <p role="alert" className="text-sm text-destructive">
          当前账号没有薪资操作权限，已保留原方案选择；权限恢复后再提交。
        </p>
      ) : null}
      {plans.data && !planList.length && !plans.loading ? (
        <PayrollNotice>
          本店暂无启用中的薪资方案，请先在“岗位薪资方案”中配置并启用方案。
        </PayrollNotice>
      ) : null}
      <PayrollSelect
        label="复职后薪资方案"
        required
        value={planId}
        disabled={locked || plans.loading || !!plans.error}
        options={planList.map((plan): [string, string] => [
          String(plan.id),
          `${plan.name} · ${plan.positionName} · 第 ${plan.revision} 版`,
        ])}
        onChange={onPlanIdChange}
      />
      {selectedPlan ? (
        <SalaryPlanSummary plan={selectedPlan} />
      ) : null}
      <PayrollNotice>
        保存按所选方案当前修订号记录；服务端暂未提供复职薪资方案记录的查询回执，保存结果未知时请先核对后续薪资预览，不要重复提交。
      </PayrollNotice>
      {pending ? <PendingResult>{pending}</PendingResult> : null}
    </MutationDialog>
  )
}

function SalaryPlanSummary({ plan }: { plan: SeparationSalaryPlan }) {
  return (
    <dl className="grid grid-cols-2 gap-x-6 gap-y-2 rounded-md border p-3 text-sm">
      <div className="col-span-2">
        <dt className="text-xs text-muted-foreground">方案与修订号</dt>
        <dd className="mt-1">
          {plan.name} · {plan.positionName} · 第 {plan.revision} 版
        </dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">人均月度底薪</dt>
        <dd className="mt-1 tabular-nums">{rmb(plan.baseFen)}</dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">绩效上限 / 目标</dt>
        <dd className="mt-1 tabular-nums">
          {rmb(plan.performanceFen)} / {rmb(plan.targetFen)} ·{" "}
          {plan.targetScope === "STORE" ? "门店" : "个人"}
        </dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">派单日班 / 夜班提成</dt>
        <dd className="mt-1 tabular-nums">
          {percentText(plan.dispatchDayBps)} / {percentText(plan.dispatchNightBps)}
        </dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">预存充值提成</dt>
        <dd className="mt-1 tabular-nums">{percentText(plan.rechargeBps)}</dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">售后单次提成</dt>
        <dd className="mt-1 tabular-nums">{rmb(plan.aftersaleFeeFen)}</dd>
      </div>
      <div>
        <dt className="text-xs text-muted-foreground">考试单次抽前 / 平台扣率</dt>
        <dd className="mt-1 tabular-nums">
          {rmb(plan.examFeeFen)} / {percentText(plan.examCommissionBps)}
        </dd>
      </div>
    </dl>
  )
}
