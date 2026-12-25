import { couponPresentation } from "@pilot/shared"
import { ChevronDown, ChevronUp, Clock3 } from "lucide-react"
import { useState } from "react"
import { useNavigate } from "react-router"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import {
  api,
  BackLink,
  date,
  Info,
  rows,
  State,
  Title,
  useAction,
  useLoad,
  useQuery,
  type Row,
} from "../ui"

export const couponStatusLabels: Record<string, string> = {
  UNUSED: "待使用",
  USED: "已使用",
  EXPIRED: "已过期",
  DISABLED: "已停用",
}
export function couponStatusLabel(status: string) {
  return couponStatusLabels[status] || status
}

export function CouponsPage() {
  const query = useQuery(),
    navigate = useNavigate(),
    [tab, setTab] = useState(
      query.get("tab") === "mine" ? "mine" : "available"
    ),
    [status, setStatus] = useState("UNUSED"),
    load = useLoad(
      () => api.get<any>(tab === "mine" ? "/coupons/mine/" : "/coupons/"),
      [tab]
    ),
    [claimIssue, setClaimIssue] = useState(""),
    [expanded, setExpanded] = useState<number | null>(null),
    { busy, run } = useAction()
  const visible = rows(load.data).filter(
    (item) =>
      tab !== "mine" || (item.availability_status || item.status) === status
  )
  async function claim(item: Row) {
    setClaimIssue("")
    try { await api.post(`/coupons/${item.id}/claim/`) }
    catch (error: any) { if (!error?.status || error.status >= 500) setClaimIssue("领取结果待确认，请先查看我的券，避免重复领取。"); throw error }
    finally { load.reload() }
  }
  async function openCouponServices(item: Row) {
    const current = rows(await api.get("/coupons/mine/?usable=1")).find(
      (row) => row.id === item.id
    )
    if (!current) {
      load.reload()
      throw new Error("优惠券状态已变化，请重新查看")
    }
    if (Array.isArray(current.service_ids) && !current.service_ids.length)
      throw new Error("适用套餐待配置，请联系客服")
    void navigate("/catalog?coupon_id=" + current.id)
  }
  return (
    <>
      <BackLink to="/mine">个人中心</BackLink>
      <Title title="优惠券" description="领取适用优惠，结算时核对最终报价" />
      <div className="boss-tabs">
        <Button
          variant={tab === "available" ? "secondary" : "ghost"} aria-pressed={tab === "available"}
          onClick={() => setTab("available")}
        >
          领券中心
        </Button>
        <Button
          variant={tab === "mine" ? "secondary" : "ghost"} aria-pressed={tab === "mine"}
          onClick={() => setTab("mine")}
        >
          我的券
        </Button>
      </div>
      {tab === "mine" && (
        <div className="boss-tabs">
          {[
            ["UNUSED", "待使用"],
            ["USED", "已使用"],
            ["EXPIRED", "已过期"],
            ["DISABLED", "已停用"],
          ].map(([value, title]) => (
            <Button
              key={value}
              variant={status === value ? "secondary" : "ghost"} aria-pressed={status === value}
              onClick={() => setStatus(value ?? "")}
            >
              {title}
            </Button>
          ))}
        </div>
      )}
      {claimIssue && <div className="boss-feedback boss-pending-operation" role="alert"><p>{claimIssue}</p><Button variant="outline" onClick={() => { setTab("mine"); setStatus("UNUSED"); setClaimIssue("") }}>查看我的券</Button></div>}
      <State {...load} empty={!visible.length}>
        <div className="boss-grid">
          {visible.map((item) => (
            <article className={"boss-coupon-card" + (tab === "mine" && ["USED", "EXPIRED", "DISABLED"].includes(item.status) ? " inactive" : "")} key={item.id}><div className="boss-coupon-benefit">{couponPresentation(item).benefitText}</div><div className="boss-coupon-body"><div className="boss-coupon-title"><h2>{item.name}</h2>{tab === "mine" && status !== "UNUSED" && <Badge variant="secondary">{couponStatusLabel(item.status || status)}</Badge>}</div><p className="boss-coupon-threshold">{couponPresentation(item).thresholdText}</p><p className="boss-muted boss-coupon-validity"><Clock3 size={14} />{item.valid_to ? date(item.valid_to) : item.experience_kind === "DAILY_VALUE" ? "领取当日有效" : "永久有效"}</p><div className="boss-coupon-actions"><button type="button" className="boss-coupon-toggle" aria-expanded={expanded === item.id} aria-controls={"boss-coupon-details-" + item.id} onClick={() => setExpanded(value => value === item.id ? null : item.id)}>{expanded === item.id ? "收起说明" : "使用说明"}{expanded === item.id ? <ChevronUp size={16} /> : <ChevronDown size={16} />}</button>
              {tab === "mine" ? status === "UNUSED" ? (
                <Button variant="outline"
                  disabled={
                    busy || status !== "UNUSED" || load.loading || !!load.error
                  }
                  onClick={() =>
                    void run(() => openCouponServices(item), "").catch(() => {})
                  }
                >
                  查看可用服务
                </Button>
              ) : null : (
                <Button variant="outline"
                  disabled={
                    busy ||
                    !couponPresentation(item).claimable ||
                    load.loading ||
                    !!load.error
                  }
                  onClick={() =>
                    void run(
                      () => claim(item),
                      "领取成功，可在我的券查看"
                    ).catch(() => {})
                  }
                >
                  {couponPresentation(item).claimLabel}
                </Button>
              )}
            </div></div>{expanded === item.id && <div className="boss-coupon-expanded" id={"boss-coupon-details-" + item.id}>
              <Info
                entries={[
                  ["使用门槛", couponPresentation(item).thresholdText],
                  [
                    "适用套餐",
                    Array.isArray(item.service_ids)
                      ? item.service_ids.length + " 款指定套餐"
                      : item.scope_variant || item.scope,
                  ],
                  ["可用份数", item.limit_units || undefined],
                  [
                    "有效期",
                    item.valid_to
                      ? date(item.valid_to)
                      : item.experience_kind === "DAILY_VALUE"
                        ? "领取当日有效"
                        : "永久有效",
                  ],
                  [
                    "最高优惠",
                    couponPresentation(item).maxDiscountText,
                  ],
                  [
                    "平台",
                    item.platform === "PC"
                      ? "端游"
                      : item.platform === "MOBILE"
                        ? "手游"
                        : undefined,
                  ],
                ]}
              />
              <p className="boss-muted" style={{ marginBlock: 12 }}>
                {item.description}
                {couponPresentation(item).rateNotice}
              </p>
              </div>}</article>
          ))}
        </div>
      </State>
    </>
  )
}
