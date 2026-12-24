/**
 * 本店授权状态与激活。调用方只需在 StoreGate 内的本店后台页面挂载，无需按门店是否已开业
 * 或客户端角色判断资格；是否可激活由 GET /api/admin/license/activate 的 can_activate、
 * activation_service_available 与 license_source 裁决。挂载、手动刷新、激活成功或结果未确认
 * 时组件会重新 GET；会话或门店变化后重新挂载以清除明文输入。其他模块若受授权影响，应按各自
 * 服务端裁决重新读取或刷新，不能读取本组件本地状态代替授权判断。
 */
import { useCallback, useEffect, useId, useMemo, useRef, useState, type FormEvent } from "react"
import { getSession, getStoreSlug, useCurrentStore, useSession } from "@pilot/shared"
import { adminClient } from "@/api/request"
import { Status } from "@/components/Status"
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from "@/components/ui/alert-dialog"
import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { formatDateTime } from "@/lib/format"
import {
  LICENSE_ACTIVATE_PATH,
  LICENSE_ACTIVATION_ELIGIBILITY_NOTE,
  LICENSE_STATUS_LABELS,
  LICENSE_TERM_KIND_LABELS,
  LICENSE_TIER_LABELS,
  canShowActivationForm,
  captureLicenseScope,
  licenseEligibilityMessage,
  licenseReadErrorMessage,
  licenseRestrictionLabels,
  licenseScopeActive,
  licenseScopeKey,
  licenseStatusTone,
  parseLicenseActivationResult,
  parseLicenseStatus,
  quotaText,
  reconcileLicenseActivation,
  type LicenseActivationResult,
  type LicenseScope,
  type LicenseStatus,
  type LicenseTerm,
} from "@/lib/store-license-activation"

async function fetchLicenseStatus(): Promise<LicenseStatus> {
  return parseLicenseStatus(await adminClient.get<unknown>(LICENSE_ACTIVATE_PATH))
}

async function submitLicenseActivation(
  licenseCode: string,
  expectedStoreSlug: string,
): Promise<LicenseActivationResult> {
  const result = await adminClient.post<unknown>(LICENSE_ACTIVATE_PATH, {
    license_code: licenseCode,
  })
  return parseLicenseActivationResult(result, expectedStoreSlug)
}

function liveLicenseScope(): LicenseScope {
  return captureLicenseScope(getStoreSlug(), getSession("admin"))
}

function termText(term: LicenseTerm): string {
  return `${LICENSE_TIER_LABELS[term.tier]} · ${LICENSE_TERM_KIND_LABELS[term.kind]} · ${formatDateTime(term.starts_at)} 至 ${formatDateTime(term.ends_at)}`
}

function StoreLicenseActivationPanel({
  storeSlug,
  sessionRevision,
  userId,
  sessionId,
  storeName,
}: LicenseScope & { storeName: string }) {
  const scope = useMemo<LicenseScope>(
    () => ({ storeSlug, sessionRevision, userId, sessionId }),
    [storeSlug, sessionRevision, userId, sessionId],
  )
  const codeInputId = useId()
  const [status, setStatus] = useState<LicenseStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [statusError, setStatusError] = useState("")
  const [code, setCode] = useState("")
  const [confirmOpen, setConfirmOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState("")
  const [notice, setNotice] = useState("")
  const [success, setSuccess] = useState("")
  const mounted = useRef(true)
  const readSequence = useRef(0)
  const operationInFlight = useRef(false)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
      readSequence.current += 1
      operationInFlight.current = false
    }
  }, [])

  const applyStatus = useCallback((next: LicenseStatus) => {
    setStatus(next)
    if (!canShowActivationForm(next)) {
      setConfirmOpen(false)
      setCode("")
    }
  }, [])

  useEffect(() => {
    let cancelled = false
    const sequence = ++readSequence.current
    const live = () =>
      !cancelled &&
      mounted.current &&
      sequence === readSequence.current &&
      licenseScopeActive(scope, liveLicenseScope())
    const run = async () => {
      try {
        const next = await fetchLicenseStatus()
        if (!live()) return
        applyStatus(next)
      } catch (cause) {
        if (!live()) return
        setStatusError(licenseReadErrorMessage(cause))
      } finally {
        if (live()) setLoading(false)
      }
    }
    void run()
    return () => {
      cancelled = true
    }
  }, [scope, applyStatus])

  async function reloadStatus() {
    const sequence = ++readSequence.current
    const live = () =>
      mounted.current &&
      sequence === readSequence.current &&
      licenseScopeActive(scope, liveLicenseScope())
    setLoading(true)
    setStatusError("")
    try {
      const next = await fetchLicenseStatus()
      if (!live()) return
      applyStatus(next)
    } catch (cause) {
      if (!live()) return
      setStatusError(licenseReadErrorMessage(cause))
    } finally {
      if (live()) setLoading(false)
    }
  }

  function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (
      busy ||
      operationInFlight.current ||
      loading ||
      !!statusError ||
      !status ||
      !canShowActivationForm(status) ||
      code.trim() === ""
    ) {
      return
    }
    setConfirmOpen(true)
  }

  async function confirmActivation() {
    if (busy || operationInFlight.current || loading || !!statusError) return
    const value = code.trim()
    if (!value || !status || !canShowActivationForm(status)) {
      setConfirmOpen(false)
      return
    }
    const expected = scope
    if (!licenseScopeActive(expected, liveLicenseScope())) {
      setConfirmOpen(false)
      setCode("")
      return
    }
    operationInFlight.current = true
    setBusy(true)
    setActionError("")
    setNotice("")
    setSuccess("")
    try {
      const outcome = await reconcileLicenseActivation({
        code: value,
        scope: expected,
        currentScope: liveLicenseScope,
        submit: (licenseCode, target) =>
          submitLicenseActivation(licenseCode, target.storeSlug),
        readStatus: fetchLicenseStatus,
      })
      if (!mounted.current) return
      if (
        outcome.kind === "scope_changed" ||
        !licenseScopeActive(expected, liveLicenseScope())
      ) {
        setCode("")
        setConfirmOpen(false)
        return
      }
      if (outcome.kind === "activated") {
        setConfirmOpen(false)
        setCode("")
        setSuccess(outcome.message)
        if (outcome.status) applyStatus(outcome.status)
        setStatusError(
          outcome.statusError
            ? `授权已激活，但刷新授权状态失败：${outcome.statusError}`
            : "",
        )
        return
      }
      if (outcome.kind === "rejected") {
        setConfirmOpen(false)
        setActionError(outcome.failure.message)
        if (outcome.failure.status === 403) void reloadStatus()
        return
      }
      setConfirmOpen(false)
      setNotice(outcome.message)
      if (outcome.status) applyStatus(outcome.status)
      setStatusError(outcome.statusError)
      setLoading(false)
    } finally {
      operationInFlight.current = false
      if (mounted.current) setBusy(false)
    }
  }

  const eligible = !!status && canShowActivationForm(status)
  const activationBlocked = busy || loading || !!statusError
  const restrictions = status ? licenseRestrictionLabels(status) : []

  return (
    <section aria-label="门店授权" className="max-w-3xl space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-center gap-2">
          <h2 className="text-sm font-semibold">门店授权</h2>
          {status ? (
            <Status
              value={status.status}
              label={LICENSE_STATUS_LABELS[status.status]}
              tone={licenseStatusTone(status.status)}
            />
          ) : (
            <Status
              readState={loading ? "loading" : statusError ? "error" : "unread"}
            />
          )}
          {status && loading && (
            <span className="text-xs text-muted-foreground" role="status">
              正在刷新…
            </span>
          )}
        </div>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={loading || busy}
          onClick={() => void reloadStatus()}
        >
          {loading && !status ? "正在读取…" : "刷新状态"}
        </Button>
      </div>

      {statusError && (
        <div
          role="alert"
          className="flex flex-wrap items-center gap-2 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm"
        >
          <span className="min-w-0 flex-1 [overflow-wrap:anywhere]">
            {statusError}
          </span>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={loading || busy}
            onClick={() => void reloadStatus()}
          >
            重试读取
          </Button>
        </div>
      )}

      {status && (
        <>
          <dl
            aria-label="授权信息"
            className="grid grid-cols-2 gap-x-6 gap-y-2 rounded-lg border p-3 text-sm"
          >
            <div className="min-w-0">
              <dt className="text-xs text-muted-foreground">套餐</dt>
              <dd className="mt-0.5 [overflow-wrap:anywhere]">
                {status.tier ? LICENSE_TIER_LABELS[status.tier] : "—"}
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs text-muted-foreground">当前期限</dt>
              <dd className="mt-0.5 [overflow-wrap:anywhere]">
                {status.current
                  ? termText(status.current)
                  : "暂无生效授权"}
              </dd>
            </div>
            <div className="min-w-0">
              <dt className="text-xs text-muted-foreground">待生效安排</dt>
              <dd className="mt-0.5 [overflow-wrap:anywhere]">
                {status.scheduled ? termText(status.scheduled) : "无"}
              </dd>
            </div>
            {status.status === "GRACE" && status.grace_ends_at && (
              <div className="min-w-0">
                <dt className="text-xs text-muted-foreground">宽限期至</dt>
                <dd className="mt-0.5 [overflow-wrap:anywhere]">
                  {formatDateTime(status.grace_ends_at)}
                </dd>
              </div>
            )}
            <div className="col-span-2 min-w-0">
              <dt className="text-xs text-muted-foreground">数据来源</dt>
              <dd className="mt-0.5 [overflow-wrap:anywhere]">
                {status.license_source === "ONLINE"
                  ? "在线核对"
                  : `离线快照（上次核对 ${formatDateTime(status.snapshot_checked_at)}）`}
                {" · "}宽限期 {status.grace_days} 天
              </dd>
            </div>
          </dl>

          {status.account_quota && (
            <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
              账号额度：老板 {quotaText(status.account_quota.BOSS)}；陪玩{" "}
              {quotaText(status.account_quota.PROVIDER)}
            </p>
          )}

          {restrictions.length > 0 && (
            <p className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
              当前限制：{restrictions.join("、")}。
            </p>
          )}

          {success && (
            <p
              role="status"
              className="rounded-md border border-success/30 bg-success/5 px-3 py-2 text-sm"
            >
              {success}
            </p>
          )}
          {notice && (
            <p
              role="alert"
              className="rounded-md border border-warning/40 bg-warning/5 px-3 py-2 text-sm"
            >
              {notice}
            </p>
          )}
          {actionError && (
            <p
              role="alert"
              className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm"
            >
              {actionError}
            </p>
          )}

          {eligible ? (
            <form onSubmit={handleSubmit} className="space-y-3">
              <div className="space-y-1.5">
                <label htmlFor={codeInputId} className="text-sm font-medium">
                  授权码
                </label>
                <Input
                  id={codeInputId}
                  name="license_code"
                  type="password"
                  autoComplete="off"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                  maxLength={100}
                  value={code}
                  disabled={busy}
                  aria-describedby={`${codeInputId}-hint`}
                  onChange={(event) => {
                    setCode(event.target.value)
                    if (actionError) setActionError("")
                  }}
                />
                <p
                  id={`${codeInputId}-hint`}
                  className="text-xs leading-5 text-muted-foreground"
                >
                  {LICENSE_ACTIVATION_ELIGIBILITY_NOTE}
                </p>
              </div>
              <Button
                type="submit"
                disabled={activationBlocked || code.trim() === ""}
              >
                {busy ? "正在激活…" : "激活授权"}
              </Button>
            </form>
          ) : (
            <p className="text-sm text-muted-foreground">
              {licenseEligibilityMessage(status)}
            </p>
          )}
        </>
      )}

      {!status && !loading && !statusError && (
        <p role="status" className="text-sm text-muted-foreground">
          暂无可显示的授权状态。
        </p>
      )}

      <AlertDialog
        open={confirmOpen}
        onOpenChange={(open) => {
          if (!open && !busy) setConfirmOpen(false)
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>确认激活本店授权？</AlertDialogTitle>
            <AlertDialogDescription>
              将使用已输入的授权码激活「{storeName}」的授权。授权码仅限本店使用，不会保存到浏览器或网址；同店重复提交由服务端返回原结果。
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy}>返回修改</AlertDialogCancel>
            <AlertDialogAction
              disabled={busy || activationBlocked}
              onClick={(event) => {
                event.preventDefault()
                void confirmActivation()
              }}
            >
              {busy ? "正在激活…" : "确认激活"}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  )
}

export function StoreLicenseActivation() {
  const store = useCurrentStore()
  const session = useSession("admin")
  const scope = captureLicenseScope(store.slug, session)
  return (
    <StoreLicenseActivationPanel
      key={licenseScopeKey(scope)}
      {...scope}
      storeName={store.name}
    />
  )
}
