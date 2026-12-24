import { useRef, useState, type FormEvent } from "react"
import { ArrowLeft } from "lucide-react"
import { Link } from "react-router"
import { Button } from "@pilot/shared/ui/button"
import { Field, LoadState, Notice, Panel, Status, selectClass } from "@/components/provider-ui"
import { anonymous, api, date, message, requestId, useLoad, useViewGuard, type Failure } from "@/lib/provider"

export const recruitmentProgressRoute = "/register?view=reentry"
const endpoint = "/provider-registration/reentry/"

type Position = { code: string; title: string; version: number }
type Result = { passed: boolean; valid_until: string | null } | null
type Application = {
  position_code: string
  position_version: number
  status: "PENDING" | "APPROVED"
  training: Result
  assessment: Result
}

function resultText(result: Result) {
  return result == null ? "待登记" : result.passed ? "已通过" : "未通过"
}

export function RecruitmentReentry({ signedIn }: { signedIn: boolean }) {
  const captureView = useViewGuard()
  const [selectedCode, selectCode] = useState("")
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  const inFlight = useRef(false)
  const attempt = useRef<{ code: string; version: number; id: string } | null>(null)

  const progress = useLoad(async () => {
    if (!signedIn) return { application: null, loginRequired: true }
    try {
      const application = await api<Application | null>(endpoint)
      if (application !== null && application?.status !== "PENDING" && application?.status !== "APPROVED") {
        throw new Error("暂时无法核对本期招聘进度，请刷新重试")
      }
      return { application, loginRequired: false }
    } catch (cause) {
      if ((cause as Failure)?.status === 401) return { application: null, loginRequired: true }
      throw cause
    }
  }, [signedIn])
  const application = progress.data?.application ?? null
  const approved = application?.status === "APPROVED"
  const loginRequired = !signedIn || progress.data?.loginRequired
  const readRules = !loginRequired && progress.data != null && !progress.error && !approved
  const rules = useLoad(async () => {
    if (!readRules) return []
    const data = await anonymous<{ recruitment_positions: Position[] }>("/provider-registration/rules/")
    if (!Array.isArray(data?.recruitment_positions)) throw new Error("暂时无法核对本店开放岗位，请刷新重试")
    return data.recruitment_positions
  }, [readRules])

  const positions = rules.data ?? []
  const position = positions.find(({ code }) => code === (application?.position_code ?? selectedCode))
  const needsRevision = !!application && !!position && position.version > application.position_version
  const assessmentDeadline = Date.parse(application?.assessment?.valid_until ?? "")
  const hasCurrentResults = application?.training?.passed && application.assessment?.passed && assessmentDeadline > Date.now()
  const statusLabel = approved ? "本期已录取" : needsRevision || !hasCurrentResults ? "需复考" : "待门店核对"
  const positionUnavailable = rules.data && (application ? !position : positions.length === 0)
  let nextStep = "请按本店要求完成本期培训和考核。"
  if (approved) nextStep = "正式接单请按工作台提示核对接单资格。"
  else if (needsRevision) nextStep = "岗位规则已更新，请按新版重新提交本期申请。"
  else if (hasCurrentResults) nextStep = "请等待本店核对并确认录取。"

  function refresh() {
    setError("")
    void progress.reload().catch(() => {})
    if (readRules) void rules.reload().catch(() => {})
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!position || inFlight.current || progress.loading || progress.error || rules.loading || rules.error ||
        loginRequired || approved || (application && !needsRevision)) return
    inFlight.current = true
    setBusy(true)
    setError("")
    if (attempt.current?.code !== position.code || attempt.current.version !== position.version) {
      attempt.current = { code: position.code, version: position.version, id: requestId("reentry") }
    }
    const currentView = captureView()
    try {
      await api(endpoint, { method: "POST", data: {
        position_code: position.code,
        expected_position_version: position.version,
        client_request_id: attempt.current.id,
      } })
      if (currentView()) await progress.reload().catch(() => {})
    } catch (cause) {
      if (!currentView()) return
      if ((cause as Failure)?.status === 401) await progress.reload().catch(() => {})
      else setError(message(cause))
    } finally {
      if (currentView()) {
        inFlight.current = false
        setBusy(false)
      }
    }
  }

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <h1 className="text-2xl font-semibold tracking-tight sm:text-3xl">招聘进度</h1>
        {signedIn && !loginRequired && (
          <Button variant="outline" className="h-11 shrink-0 rounded-[8px]" asChild>
            <Link to="/mine"><ArrowLeft className="size-4" aria-hidden="true" />返回我的</Link>
          </Button>
        )}
      </div>
      {loginRequired ? (
        <Panel>
          <p className="text-sm leading-6">请使用本店原陪玩账号登录，完成重新入店后查看本期进度。</p>
          <Button className="h-11 w-full rounded-[8px] sm:w-auto" asChild>
            <Link to={`/login?redirect=${encodeURIComponent(recruitmentProgressRoute)}`}>登录查看本期进度</Link>
          </Button>
        </Panel>
      ) : (
        <LoadState loading={progress.loading} error={progress.error} hasData={progress.data != null && !progress.error} reload={refresh}>
          {progress.data && !progress.error && (
            <Panel>
              <div className="flex flex-wrap items-start justify-between gap-3">
                <h2 className="min-w-0 break-words font-semibold">{application ? position?.title || "本期重入申请" : "本期暂无重入申请"}</h2>
                {application && <Status value={application.status} label={statusLabel} />}
              </div>
              {application && (
                <div className="space-y-3">
                  <dl className="grid grid-cols-2 gap-3 rounded-[8px] bg-muted/50 p-4 text-sm">
                    <div><dt className="text-xs text-muted-foreground">本期培训</dt><dd className="mt-1">{resultText(application.training)}</dd></div>
                    <div><dt className="text-xs text-muted-foreground">本期考核</dt><dd className="mt-1">{resultText(application.assessment)}</dd></div>
                    {application.assessment?.valid_until && (
                      <div className="col-span-2"><dt className="text-xs text-muted-foreground">考核有效至</dt><dd className="mt-1">{date(application.assessment.valid_until)}</dd></div>
                    )}
                  </dl>
                  <p className="text-sm leading-6 text-muted-foreground">{nextStep}</p>
                </div>
              )}
              {!approved && rules.loading && <p role="status" className="text-sm text-muted-foreground">正在读取本店岗位…</p>}
              {!approved && !rules.loading && rules.error && <Notice error>{rules.error}</Notice>}
              {!approved && !rules.loading && !rules.error && positionUnavailable && (
                <Notice tone="warning">本店暂未开放可提交的岗位，请联系本店。</Notice>
              )}
              {!approved && !rules.loading && !rules.error && ((!application && positions.length > 0) || needsRevision) && (
                <form className="space-y-3" onSubmit={submit} aria-busy={busy}>
                  {!application && (
                    <Field label="原录取岗位">
                      <select className={selectClass} value={selectedCode} disabled={busy || progress.loading} required
                        aria-describedby={error ? "reentry-application-error" : undefined}
                        onChange={(event) => { selectCode(event.target.value); setError("") }}>
                        <option value="">请选择原先录取的岗位</option>
                        {positions.map(({ code, title }) => <option key={code} value={code}>{title}</option>)}
                      </select>
                    </Field>
                  )}
                  {error && <div id="reentry-application-error"><Notice error>{error}</Notice></div>}
                  <Button type="submit" className="h-12 w-full rounded-[8px] sm:w-auto" disabled={!position || busy || progress.loading}>
                    {busy ? "正在提交…" : needsRevision ? "按新版重新提交" : "提交本期申请"}
                  </Button>
                </form>
              )}
              <Button variant="outline" className="h-11 w-full rounded-[8px] sm:w-auto" onClick={refresh}
                disabled={busy || progress.loading}>刷新进度</Button>
            </Panel>
          )}
        </LoadState>
      )}
    </div>
  )
}
