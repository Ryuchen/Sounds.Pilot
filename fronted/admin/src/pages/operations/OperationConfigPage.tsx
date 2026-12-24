import { useEffect, useState } from "react"
import { coinText } from "@pilot/shared"
import { toast } from "sonner"
import { errorMessage, request } from "@/api/request"
import {
  DataPageState,
  Feedback,
  ReadOnlyNotice,
  RefreshButton,
  useLoad,
  type Row,
} from "@/components/business"
import OperationConfigFields from "@/components/OperationConfigFields"
import { DataValue } from "@/components/page-data-state"
import PointsRedemptionConfig from "@/components/PointsRedemptionConfig"
import PointsUsageConfig from "@/components/PointsUsageConfig"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Crown, Settings2, Sparkles } from "@/components/ui/icons"
import { useAdminAuth } from "@/lib/auth"
import { amountToCoinNumber, formatDateTime } from "@/lib/format"
import { SourcePageHeader } from "@/pages/Catalog"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@pilot/shared/ui"
import { MutationInline } from "./MutationInline"

export function PointsRedemptionConfigIfPermitted() {
  const auth = useAdminAuth()
  return auth.hasPerm("dictionary:view") || auth.hasPerm("dictionary:edit") ? (
    <>
      <PointsRedemptionConfig />
      <PointsUsageConfig />
    </>
  ) : null
}

export function OperationConfigPage() {
  const auth = useAdminAuth()
  const result = useLoad(
    async () => (await request<Row>({ url: "/club-config/" })).data
  )
  const snapshot = result.data
  // 草稿与待核对拦截状态均绑定当前成功读取的快照标识；重新读取成功后自动切换为新快照
  const [edited, setEdited] = useState<{ source: Row; form: Row } | null>(null)
  const [blockedSource, setBlockedSource] = useState<Row | null>(null)
  const loadedForm = snapshot && {
    ...snapshot,
    vip_min_single_recharge: amountToCoinNumber(
      snapshot.vip_min_single_recharge
    ),
  }
  const saveBlocked = !!snapshot && blockedSource === snapshot
  const draft =
    edited && snapshot && edited.source === snapshot ? edited.form : null
  const form: Row = draft ?? loadedForm ?? {}
  const setForm = (update: Row | ((draft: Row) => Row)) => {
    if (!snapshot || !loadedForm) return
    setEdited((old) => {
      const current = old && old.source === snapshot ? old.form : loadedForm
      return {
        source: snapshot,
        form: typeof update === "function" ? update(current) : update,
      }
    })
  }
  const resuming =
    result.data?.vip_enabled === false &&
    form.vip_enabled === true &&
    result.data?.vip_threshold_recalculation_enabled === true
  // 重新启用核对结果按"发起核对时的条件"打标，条件变回无需核对时自动回到未核对状态
  const resumeScope = JSON.stringify([resuming])
  const [resumePreview, setResumePreview] = useState<{
    scope: string
    data: Row | null
    error: string
  } | null>(null)
  const resumeChecking = resuming && resumePreview?.scope !== resumeScope
  const resume =
    resumePreview?.scope === resumeScope ? resumePreview.data : null
  const resumeError =
    resumePreview?.scope === resumeScope ? resumePreview.error : ""
  useEffect(() => {
    let current = true
    if (!resuming) return
    request<Row>({ url: "/club-config/vip-resume-preview/" })
      .then((response) => {
        if (current)
          setResumePreview({
            scope: resumeScope,
            data: response.data,
            error: "",
          })
      })
      .catch((error) => {
        if (current)
          setResumePreview({
            scope: resumeScope,
            data: null,
            error: errorMessage(error),
          })
      })
    return () => {
      current = false
    }
  }, [resuming, resumeScope])

  const dirty =
    !!result.data &&
    [
      "points_enabled",
      "vip_enabled",
      "birthday_multiplier",
      "base_points_rate",
      "season_code",
      "season_ends_at",
    ].some(
      (key) => String(form[key] ?? "") !== String(result.data?.[key] ?? "")
    )
  const validate = () => {
    if (
      !Number.isInteger(Number(form.birthday_multiplier)) ||
      Number(form.birthday_multiplier) < 1 ||
      Number(form.birthday_multiplier) > 10
    )
      return "生日消费倍率须为 1–10 的整数。"
    if (
      typeof result.data?.base_points_rate === "number" &&
      (!Number.isInteger(Number(form.base_points_rate)) ||
        Number(form.base_points_rate) < 0 ||
        Number(form.base_points_rate) > 1000)
    )
      return "普通会员积分倍率须为 0–1000 的整数百分比。"
    if (String(form.season_code || "").trim().length > 40)
      return "赛季编号最多 40 个字符。"
    if (String(form.season_code || "").trim() && !form.season_ends_at)
      return "填写赛季编号时，请同时设置截止时间。"
    return ""
  }
  const changedFields = [
    ["points_enabled", "消费积分"],
    ["birthday_multiplier", "生日消费倍率"],
    ...(typeof result.data?.base_points_rate === "number"
      ? [["base_points_rate", "普通会员积分倍率（%）"]]
      : []),
    ["vip_enabled", "VIP 自动升级"],
    ["season_code", "当前赛季编号"],
    ["season_ends_at", "赛季截止时间"],
  ].filter(
    ([key]) =>
      key != null &&
      String(form[key] ?? "") !== String(result.data?.[key] ?? "")
  )
  const displayChange = (key: string, value: unknown) =>
    key === "season_ends_at"
      ? formatDateTime(value as string | null | undefined)
      : key.endsWith("enabled")
        ? value
          ? "开启"
          : "关闭"
        : key === "birthday_multiplier"
          ? `${String(value || "—")} 倍`
          : String(value || "未设置")

  return (
    <DataPageState
      loading={result.loading}
      hasSnapshot={!!result.data}
      error={result.error}
      retry={result.reload}
      skeleton="operation-config"
    >
      <div className="space-y-4">
        <SourcePageHeader tag="会员与积分" title="会员与积分设置">
          <RefreshButton loading={result.loading} reload={result.reload} />
        </SourcePageHeader>
        <Feedback message={result.error} retry={result.reload} />
        <ReadOnlyNotice
          canEdit={auth.hasPerm("engagement:edit")}
          subject="运营设置"
        />
        {saveBlocked && (
          <Feedback
            message="保存结果待核对，请重新读取当前配置后再操作。"
            retry={result.reload}
          />
        )}
        {resuming && (
          <p className="rounded border p-3 text-sm" role="status">
            {resumeError ||
              (resume
                ? `启用后重算 ${resume.affected_count} 位老板；${resume.baseline_known ? `新达等级权益 ${resume.candidate_upgrade_rewards} 项将按规则发放${resume.manual_review_count ? `，另有 ${resume.manual_review_count} 项待核对` : ""}` : `${resume.manual_review_count} 项历史权益需要人工核对，不会自动补发`}。`
                : "正在核对 VIP 重新启用的影响…")}
          </p>
        )}
        <MutationInline
          unframed
          reviewPrefix="/admin/club-config/"
          validate={validate}
          confirmation={
            <div className="overflow-hidden rounded-lg border">
              {result.data?.vip_enabled &&
                !form.vip_enabled &&
                result.data?.vip_coupon_protection_enabled && (
                  <p className="border-b p-3 text-xs">
                    停用时固化本店未用券的当前适用条款；已发且未过期的券继续有效。
                  </p>
                )}
              {resuming && resume && (
                <p className="border-b p-3 text-xs">
                  {resume.baseline_known
                    ? `将重算 ${resume.affected_count} 位老板并按新达等级发放权益。`
                    : `将重算 ${resume.affected_count} 位老板，${resume.manual_review_count} 项历史权益列入人工核对。`}
                </p>
              )}
              {changedFields.map(([key = "", label = ""], index) => (
                <div
                  key={key}
                  className={`grid grid-cols-[112px_minmax(0,1fr)] gap-x-4 gap-y-1 p-3 text-xs ${index ? "border-t" : ""}`}
                >
                  <span className="row-span-2 font-medium">{label}</span>
                  <span className="text-muted-foreground line-through decoration-muted-foreground/40">
                    {displayChange(key, result.data?.[key])}
                  </span>
                  <span className="font-medium text-foreground">
                    {displayChange(key, form[key])}
                  </span>
                </div>
              ))}
            </div>
          }
          submitDisabled={
            !dirty || (resuming && resumeChecking) || (resuming && !resume?.token)
          }
          renderFields={(locked) => (
            <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,1fr)_360px]">
              <OperationConfigFields
                form={form}
                known={!!result.data}
                disabled={locked}
                onChange={setForm}
              />
              <aside className="flex min-w-0 flex-col gap-4">
                <Card className="overflow-hidden">
                  <div className="bg-[#10285b] p-5 text-white">
                    <div className="flex items-center justify-between gap-3">
                      <span className="text-xs text-blue-100/75">
                        新订单积分试算
                      </span>
                      <Badge className="border-white/20 bg-white/10 text-white">
                        待开放
                      </Badge>
                    </div>
                    <div className="mt-5 flex items-end gap-2">
                      <strong className="text-4xl font-semibold tracking-[-0.04em]">
                        —
                      </strong>
                      <span className="pb-1 text-sm text-blue-100/75">积分</span>
                    </div>
                  </div>
                  <CardContent>
                    <Button variant="outline" disabled className="w-full">
                      积分试算 · 待开放
                    </Button>
                  </CardContent>
                </Card>
                <Card>
                  <CardHeader>
                    <CardTitle className="flex items-center gap-2 text-base">
                      <Settings2 className="size-4 text-primary" />
                      保存前核对
                    </CardTitle>
                    <CardDescription>当前配置对老板端的业务含义</CardDescription>
                  </CardHeader>
                  <CardContent className="space-y-4 pt-0 text-xs leading-5">
                    <div className="flex gap-3">
                      <Sparkles className="mt-1 size-4 shrink-0 text-primary" />
                      <p>
                        消费积分
                        <DataValue>
                          {form.points_enabled ? "开启" : "关闭"}
                        </DataValue>
                        ，生日消费倍率{" "}
                        <DataValue>{form.birthday_multiplier || "—"}</DataValue>{" "}
                        倍。
                      </p>
                    </div>
                    <div className="flex gap-3">
                      <Crown className="mt-1 size-4 shrink-0 text-primary" />
                      <p>
                        VIP 自动升级
                        <DataValue>
                          {form.vip_enabled
                            ? "开启，达到启用等级门槛时执行"
                            : "关闭，不自动升级或发放周期权益"}
                        </DataValue>
                        。
                      </p>
                    </div>
                    <div className="flex gap-3">
                      <Settings2 className="mt-1 size-4 shrink-0 text-primary" />
                      <p>
                        <DataValue>
                          {form.season_code
                            ? `当前赛季 ${form.season_code}，截止 ${form.season_ends_at ? formatDateTime(form.season_ends_at) : "未设置"}。`
                            : "未设置当前赛季编号。"}
                        </DataValue>
                      </p>
                    </div>
                  </CardContent>
                </Card>
              </aside>
            </div>
          )}
          onReset={() => setEdited(null)}
          sections={[
            {
              title: "积分与会员",
              keys: [
                "points_enabled",
                "vip_enabled",
                "birthday_multiplier",
                ...(typeof result.data?.base_points_rate === "number"
                  ? ["base_points_rate"]
                  : []),
                "vip_min_single_recharge",
                "coupon_stacking",
              ],
            },
            {
              title: "当前赛季",
              keys: ["season_code", "season_ends_at"],
            },
          ]}
          title="保存运营设置"
          fields={[
            { key: "points_enabled", label: "启用积分", type: "boolean" },
            { key: "vip_enabled", label: "启用 VIP", type: "boolean" },
            {
              key: "birthday_multiplier",
              label: "生日积分倍率",
              type: "number",
              min: 1,
              max: 10,
            },
            ...(typeof result.data?.base_points_rate === "number"
              ? [
                  {
                    key: "base_points_rate",
                    label: "普通会员积分倍率（%，100 表示 1 倍）",
                    type: "number" as const,
                    min: 0,
                    max: 1000,
                  },
                ]
              : []),
            {
              key: "vip_min_single_recharge",
              label: coinText("VIP 单次充值门槛（浪花，按既定规则）"),
              type: "number",
              min: 0,
              disabled: true,
            },
            {
              key: "coupon_stacking",
              label: "优惠券叠加（按既定规则）",
              type: "boolean",
              disabled: true,
            },
            { key: "season_code", label: "赛季标识" },
            {
              key: "season_ends_at",
              label: "赛季结束时间",
              type: "datetime-local",
            },
          ]}
          form={form}
          onChange={setForm}
          disabled={
            !auth.hasPerm("engagement:edit") ||
            !result.data ||
            result.loading ||
            !!result.error ||
            saveBlocked
          }
          onSubmit={async () => {
            const {
              updated_at,
              vip_coupon_protection_enabled,
              vip_threshold_recalculation_enabled,
              vip_coupon_terms_config_enabled,
              vip_deferred,
              ...data
            } = form
            void updated_at
            void vip_coupon_protection_enabled
            void vip_threshold_recalculation_enabled
            void vip_coupon_terms_config_enabled
            void vip_deferred
            if (
              !Number.isInteger(Number(data.birthday_multiplier)) ||
              Number(data.birthday_multiplier) < 1 ||
              Number(data.birthday_multiplier) > 10
            )
              throw new Error("生日消费倍率须为 1–10 的整数。")
            if (String(data.season_code || "").trim() && !data.season_ends_at)
              throw new Error("填写赛季编号时，请同时设置截止时间。")
            let pendingReviews: number
            try {
              const saved = await request<Row>({
                url: "/club-config/",
                method: "PUT",
                data: {
                  ...data,
                  ...(resuming ? { vip_resume_token: resume?.token } : {}),
                  vip_min_single_recharge: Math.round(
                    data.vip_min_single_recharge * 10
                  ),
                  season_ends_at: data.season_ends_at || null,
                },
              })
              pendingReviews = Number(
                saved.data?.vip_resume?.manual_review_count || 0
              )
            } catch (cause: unknown) {
              const status =
                typeof cause === "object" && cause !== null && "status" in cause
                  ? Number((cause as { status?: unknown }).status)
                  : undefined
              if (!status || status >= 500 || [408, 409, 429].includes(status))
                setBlockedSource(snapshot)
              throw cause
            }
            toast.success(
              pendingReviews
                ? `运营设置已保存，${pendingReviews} 项权益请在 VIP 等级页面核对`
                : "运营设置已保存"
            )
            void result.reload()
          }}
        />
      </div>
    </DataPageState>
  )
}
