import { useState } from "react"
import { Link } from "react-router"
import { toast } from "sonner"
import { Button } from "@pilot/shared/ui/button"
import {
  api,
  BackLink,
  date,
  Field,
  Info,
  label,
  Panel,
  State,
  Title,
  useAction,
  useConfirm,
  useExpiryReload,
  useLoad,
  useQuery,
  type Row,
} from "../ui"
import { balanceAwardText } from "./community-shared"

const claimLabels: Row = {
  recipient: "收件人",
  phone: "联系电话",
  address: "完整收货地址",
  game_uid: "游戏 UID",
  tag: "希望展示的 TAG",
  provider_name: "希望冠名的陪玩",
  note: "补充说明",
}

const stableDetails = (value: Row) =>
  JSON.stringify(
    Object.keys(value || {})
      .sort()
      .map((key) => [key, value[key]])
  )

export function ClaimPage() {
  const query = useQuery(),
    id = query.get("id"),
    load = useLoad(() => {
      if (!id) throw new Error("权益编号无效，请从权益记录重新进入")
      return api.get<any>(`/club/claims/${id}/`)
    }, [id]),
    // 只存用户改过的草稿；未改时直接读服务端最新资料，冲突在渲染期比对，不再用 effect 回写。
    [draft, setDraft] = useState<{ details: Row; baseline: Row } | null>(null),
    [discardedDetails, setDiscardedDetails] = useState<Row | null>(null),
    { busy, run } = useAction(),
    { confirm, dialog } = useConfirm()
  const claim = load.data
  const latest = claim?.details || {}
  const dirty =
    !!draft && stableDetails(latest) !== stableDetails(draft.details)
  const details = dirty && draft ? draft.details : latest
  const baseline = dirty && draft ? draft.baseline : latest
  const conflict =
    dirty && !!claim && stableDetails(latest) !== stableDetails(draft.baseline) &&
    discardedDetails !== latest
  function dropDraft() { setDraft(null); setDiscardedDetails(latest) }
  const editable = claim && (claim.status === "PENDING" || claim.tag_editable),
    fields =
      claim?.kind_snapshot === "PHYSICAL"
        ? ["recipient", "phone", "address", "note"]
        : ["VIRTUAL", "SERVICE"].includes(claim?.kind_snapshot)
          ? ["game_uid", "note"]
          : claim?.kind_snapshot === "TAG"
            ? ["tag", ...(!claim.tag_editable ? ["note"] : [])]
            : claim?.kind_snapshot === "NAMING"
              ? ["provider_name", "note"]
              : ["note"]
  useExpiryReload(
    claim?.kind_snapshot === "TAG" &&
      claim.status === "COMPLETED" &&
      !claim.tag_expired
      ? [claim.expires_at]
      : [],
    load.reload
  )
  async function save() {
    try {
      const result = await api.patch<any>(`/club/claims/${id}/`, {
        details,
        expected_details: baseline,
      })
      setDraft(null)
      setDiscardedDetails(null)
      load.setData(result)
    } catch (error) {
      load.reload()
      throw error
    }
  }
  function copyDraft() {
    void navigator.clipboard
      .writeText(
        Object.entries(details)
          .map(([key, value]) => `${claimLabels[key] || key}：${value}`)
          .join("\n")
      )
      .then(() => toast.success("资料草稿已复制"))
      .catch(() => toast.error("复制失败，请手动保留草稿"))
  }
  return (
    <>
      <BackLink to="/mine">个人中心</BackLink>
      <Title
        title={claim?.name_snapshot || "权益交付详情"}
        description={
          claim
            ? `权益 #${claim.id} · ${balanceAwardText(claim) ?? (claim.status_label || label(claim.status))}`
            : undefined
        }
        action={
          <Button
            variant="outline"
            onClick={load.reload}
            disabled={busy || load.loading}
          >
            刷新状态
          </Button>
        }
      />
      <State {...load}>
        {claim && (
          <>
            <Panel title="交付进度" className="boss-claim-progress">
              <div className={"boss-claim-current status-" + (claim.balance_amount === null ? "pending" : claim.status.toLowerCase())}><strong>{balanceAwardText(claim) ?? (claim.status_label || label(claim.status))}</strong><span>{claim.kind_snapshot === "TAG" ? "专属标签交付" : claim.kind_snapshot === "NAMING" ? "冠名权益交付" : claim.kind_snapshot === "VIRTUAL" ? "虚拟权益交付" : "权益交付"}</span></div>
              <Info
                entries={[
                  [
                    "当前进度",
                    balanceAwardText(claim) ?? (claim.delivery_note ||
                      (
                        {
                          PENDING: "补充资料后，俱乐部将为你安排",
                          FULFILLING: "俱乐部正在安排交付",
                          COMPLETED: "已完成交付",
                          CANCELLED: "本次权益已取消",
                        } as Row
                      )[claim.status]),
                  ],
                  [
                    "权益期限",
                    [
                      claim.duration_months
                        ? `${claim.duration_months} 个月`
                        : "",
                      claim.duration_days ? `${claim.duration_days} 天` : "",
                    ]
                      .filter(Boolean)
                      .join(" + ") || "无固定期限",
                  ],
                  [
                    "有效至",
                    claim.expires_at ? date(claim.expires_at) : undefined,
                  ],
                  [
                    "积分退回",
                    claim.points_returned
                      ? `已退回 ${claim.points_spent} 积分`
                      : undefined,
                  ],
                  [
                    "标签复核",
                    claim.tag_revision_submitted
                      ? "已提交修改，等待复核"
                      : claim.tag_editable
                        ? "标签暂停展示，可修改后提交"
                        : claim.tag_reviewed === false
                          ? "等待复核"
                          : undefined,
                  ],
                  ["客服意见", claim.tag_suspension_reason],
                  [
                    "标签状态",
                    claim.tag_expired ? "已到期，不再展示" : undefined,
                  ],
                ]}
              />
            </Panel>
            <Panel className="boss-claim-delivery"
              title={
                editable
                  ? claim.tag_editable
                    ? "修改 TAG"
                    : "交付资料"
                  : "已提交资料"
              }
            >
              {conflict && (
                <div className="boss-feedback error" role="alert">
                  <p>
                    资料已在其他位置更新。请先复制草稿，再选择使用最新资料。
                  </p>
                </div>
              )}
              {dirty && !editable && (
                <div className="boss-feedback error">
                  权益状态已变化，草稿尚未保存。请先复制内容，再联系客服。
                </div>
              )}
              <form
                className="boss-form"
                onSubmit={(event) => {
                  event.preventDefault()
                  void run(
                    save,
                    claim.tag_editable ? "资料已提交复核" : "交付资料已保存"
                  ).catch(() => {})
                }}
              >
                {editable || dirty ? (
                  fields.map((key) => (
                    <Field
                      key={key}
                      label={claimLabels[key]}
                      value={details[key] || ""}
                      onChange={(value) =>
                        setDraft({ details: { ...details, [key]: value }, baseline })
                      }
                      multiline={["address", "note"].includes(key)}
                      disabled={busy || !editable}
                      maxLength={
                        key === "tag"
                          ? 30
                          : ["address", "note"].includes(key)
                            ? 255
                            : key === "game_uid"
                              ? 80
                              : 50
                      }
                    />
                  ))
                ) : (
                  <Info
                    entries={Object.entries(details)
                      .filter(([, value]) => value)
                      .map(([key, value]) => [claimLabels[key] || key, value])}
                  />
                )}
                <div className="boss-actions">
                  {editable && !conflict && (
                    <Button
                      disabled={busy || !dirty || load.loading || !!load.error}
                    >
                      {busy ? "正在保存…" : claim.tag_editable ? "提交客服复核" : "保存交付资料"}
                    </Button>
                  )}
                  {(dirty || conflict) && (
                    <Button type="button" variant="outline" onClick={copyDraft}>
                      复制草稿
                    </Button>
                  )}
                  {conflict && (
                    <Button
                      type="button"
                      variant="outline"
                      onClick={() =>
                        confirm({
                          title: "使用最新资料",
                          description:
                            "未保存的草稿将被替换，可先复制草稿保留内容。",
                          confirm: "使用最新资料",
                          variant: "destructive",
                          action: async () => {
                            dropDraft()
                            load.reload()
                          },
                        })
                      }
                    >
                      使用最新资料
                    </Button>
                  )}
                </div>
              </form>
            </Panel>
            <div className="boss-actions">
              <Button asChild variant="outline">
                <Link to="/membership">管理展示标签</Link>
              </Button>
              <Button asChild variant="outline">
                <Link to="/support">联系俱乐部客服</Link>
              </Button>
            </div>
          </>
        )}
      </State>
      {dialog}
    </>
  )
}
