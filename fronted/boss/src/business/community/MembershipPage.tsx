import { formatRmb, storeBrandLogo, useCurrentStore } from "@pilot/shared"
import { Check, ChevronRight, Crown, Waves } from "lucide-react"
import { useState } from "react"
import { Link } from "react-router"
import { toast } from "sonner"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { Progress } from "@pilot/shared/ui"
import {
  api,
  BackLink,
  Choice,
  date,
  Field,
  Info,
  Panel,
  rows,
  State,
  Title,
  useAction,
  useConfirm,
  useLoad,
  type Row,
} from "../ui"

type MemberVip = {
  id?: number | string
  name?: string
  level?: number
  discount_rate?: number
  consumption_threshold: number
  benefits?: unknown
}

type MemberProfile = {
  vip?: MemberVip | null
  boss_type?: { id?: number | string; name?: string; discount_rate?: number } | null
  next_vip?: MemberVip | null
  tiers?: MemberVip[]
  tags?: Row[]
  selected_tags?: string[]
  consumption_amount: number
  pending_consumption_amount: number
  birthday?: string | null
  birthday_public?: boolean
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function discountText(value: unknown): string {
  const rate = Number(value)
  if (!Number.isFinite(rate) || rate <= 0 || rate > 100) return ""
  if (rate >= 100) return "原价"
  return `${rate / 10} 折`
}

function formatBenefitValue(value: unknown): string {
  if (typeof value === "string") return value.trim()
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : ""
  if (typeof value === "boolean") return value ? "是" : "否"
  if (Array.isArray(value))
    return value
      .map(formatBenefitValue)
      .filter(Boolean)
      .join("、")
  return ""
}

function formatIssuance(value: unknown): string {
  if (!isRecord(value)) return ""
  const parts: string[] = []
  const quantity = Number(value.companion_quantity)
  if (Number.isFinite(quantity) && quantity > 0) {
    const variant =
      typeof value.companion_variant === "string"
        ? value.companion_variant.trim()
        : ""
    parts.push(`陪玩赠券 ${quantity} 张${variant ? `（${variant}）` : ""}`)
  }
  if (value.safety_box === true)
    parts.push(
      value.safety_box_refresh === true
        ? "赛季安全箱（可刷新）"
        : "赛季安全箱"
    )
  if (value.birthday === true) {
    const birthdayDiscount = discountText(value.birthday_discount)
    parts.push(
      birthdayDiscount && birthdayDiscount !== "原价"
        ? `生日折扣 ${birthdayDiscount}`
        : "生日权益"
    )
  }
  const rewardQuantity = Number(value.birthday_reward_quantity)
  if (Number.isFinite(rewardQuantity) && rewardQuantity > 0)
    parts.push(`生日礼物 ${rewardQuantity} 份`)
  if (value.highlighted === true) parts.push("高亮标签")
  return parts.join("、")
}

function benefitEntries(benefits: unknown): [string, string][] {
  if (!isRecord(benefits)) return []
  const entries: [string, string][] = []
  for (const [name, value] of Object.entries(benefits)) {
    if (!name || name.startsWith("_")) continue
    if (isRecord(value)) {
      if (name === "issuance") {
        const text = formatIssuance(value)
        if (text) entries.push(["发放权益", text])
      }
      continue
    }
    const text = formatBenefitValue(value)
    if (text) entries.push([name, text])
  }
  return entries
}

export function MembershipPage() {
  const store = useCurrentStore()
  const load = useLoad(() => api.get<MemberProfile>("/club/me/")),
    // 标签和生日只记用户改过的草稿，未改时直接读服务端值，不再在 effect 里回填。
    [selectedDraft, setSelectedDraft] = useState<string[] | null>(null),
    [birthdayDraft, setBirthdayDraft] = useState(""),
    [tier, setTier] = useState(""),
    { busy, run } = useAction(),
    { confirm, dialog } = useConfirm()
  const member = load.data ?? undefined
  const tiers = rows(member?.tiers)
  const selected: string[] = selectedDraft ?? (member?.selected_tags || [])
  const dirty = selectedDraft !== null
  const birthday = member?.birthday ? String(member.birthday) : birthdayDraft
  const tierValue =
    tier || String(member?.vip?.id || tiers[0]?.id || "")
  const shownTier = tiers.find((item) => String(item.id) === tierValue)
  const hasVip = Boolean(member?.vip)
  const vipLevel = hasVip
    ? Math.min(6, Math.max(1, Number(member?.vip?.level) || 1))
    : 0
  const currentDiscount = discountText(
    member?.vip?.discount_rate ?? member?.boss_type?.discount_rate
  )
  const currentBenefit =
    currentDiscount && currentDiscount !== "原价"
      ? `下单 ${currentDiscount}`
      : "暂无会员折扣"
  const showGrowth = Boolean(member?.next_vip) || hasVip
  const shownTierIsCurrent =
    Boolean(member?.vip) && shownTier?.id === member?.vip?.id
  const shownTierEntries: [string, string][] = []
  if (shownTier) {
    const tierDiscount = discountText(shownTier.discount_rate)
    if (tierDiscount)
      shownTierEntries.push([
        shownTierIsCurrent ? "当前等级折扣" : "预览等级折扣",
        tierDiscount,
      ])
    shownTierEntries.push(...benefitEntries(shownTier.benefits))
  }
  async function update(payload: Row) {
    await api.patch("/club/me/", payload)
    if ("selected_tags" in payload) setSelectedDraft(null)
    if ("birthday" in payload) setBirthdayDraft("")
    load.reload()
  }
  function toggle(key: string) {
    if (selected.includes(key))
      setSelectedDraft(selected.filter((item) => item !== key))
    else if (selected.length < 5) setSelectedDraft([...selected, key])
    else {
      toast.error("最多展示 5 个标签")
      return
    }
  }
  return (
    <>
      <BackLink to="/mine">个人中心</BackLink>
      <Title
        title="我的会员"
        description="已确认的实销用于会员成长，具体权益以当前等级为准"
      />
      <State {...load}>
        {member && (
          <>
            <Panel
              className={`boss-member-summary ${hasVip ? `vip-level-${vipLevel}` : "boss-member-plain"}`}
            >
              {hasVip && (
                <>
                  <span className="boss-member-orbit" aria-hidden="true" />
                  <Waves
                    className="boss-member-waves"
                    size={128}
                    strokeWidth={1}
                    aria-hidden="true"
                  />
                  <span className="boss-member-card-chip" aria-hidden="true" />
                </>
              )}
              <img className="boss-member-brand-mark" src={storeBrandLogo(store, import.meta.env.BASE_URL)} alt="" width={32} height={32} />
              <div className="boss-member-level"><div><p><Crown size={14} />当前身份</p><h2>{member.vip?.name || member.boss_type?.name || "普通会员"}</h2></div><Badge variant="outline">{member.vip ? (member.next_vip ? "成长中" : "当前最高等级") : tiers.length ? (member.next_vip ? "成长中" : "暂无等级") : "暂无会员等级"}</Badge></div>
              <div className="boss-member-consumption"><div><p>累计确认实销</p><strong><small>¥</small>{formatRmb(member.consumption_amount)}</strong></div><div><p>待确认实销</p><strong><small>¥</small>{formatRmb(member.pending_consumption_amount)}</strong></div></div>
              <p className="boss-member-growth-note">已确认实销用于会员成长，待确认金额尚未计入。</p>
              {showGrowth && (
                <div className="boss-member-growth">
                  <div>
                    <div>
                      <p>{member.next_vip ? "下一等级" : "等级进度"}</p>
                      <h3>{member.next_vip?.name || (member.vip ? "已达到当前最高等级" : "暂无会员等级")}</h3>
                    </div>
                    {member.next_vip && (
                      <div>
                        <p>升级还差</p>
                        <strong><small>¥</small>{formatRmb(Math.max(0, member.next_vip.consumption_threshold - member.consumption_amount))}</strong>
                      </div>
                    )}
                  </div>
                  {tiers.length > 0 && (
                    <Progress
                      className="boss-member-progress"
                      aria-label="会员成长进度"
                      value={member.next_vip ? Math.min(100, Math.max(0, member.consumption_amount / Math.max(1, member.next_vip.consumption_threshold) * 100)) : member.vip ? 100 : 0}
                    />
                  )}
                  <div className="boss-member-growth-range">
                    <span>当前 <small>¥</small>{formatRmb(member.consumption_amount)}</span>
                    {member.next_vip && (
                      <span>目标 <small>¥</small>{formatRmb(member.next_vip.consumption_threshold)}</span>
                    )}
                  </div>
                </div>
              )}
              <div className="boss-member-benefit"><div><p>当前权益</p><strong>{currentBenefit}</strong></div><Button asChild variant="outline"><Link to="/club-content?kind=RIGHTS&from=membership">预存福利<ChevronRight size={14} /></Link></Button></div>
              <div className="boss-member-related-links"><Button asChild variant="ghost"><Link to="/coupons?tab=mine">我的优惠券<ChevronRight size={14} /></Link></Button><Button asChild variant="ghost"><Link to="/points?tab=claims">会员权益记录<ChevronRight size={14} /></Link></Button></div>
            </Panel>
            {tiers.length > 0 && (
              <Panel title="会员权益">
                <div className="boss-form" style={{ marginTop: 20 }}>
                  <div className="boss-member-tier">
                    <Choice
                      label="查看等级权益"
                      value={tierValue}
                      onChange={setTier}
                      options={tiers.map((item) => ({
                        value: item.id,
                        label: item.name,
                      }))}
                    />
                  </div>
                  {shownTier && (
                    <>
                      <p className="boss-muted">
                        {shownTierIsCurrent
                          ? "当前等级已生效"
                          : "正在预览此等级，不影响当前权益"}
                      </p>
                      <Info entries={shownTierEntries} />
                    </>
                  )}
                </div>
              </Panel>
            )}
            <Panel title="展示标签">
              <p className="boss-muted">
                最多选择 5 个标签。标签是否可用及有效时间由平台核定。
              </p>
              <div className="boss-member-tags">
                {rows(member.tags).map((item) => (
                  <Button
                    variant={
                      selected.includes(item.key) ? "secondary" : "outline"
                    }
                    key={item.key}
                    className="boss-choice-button"
                    aria-pressed={selected.includes(item.key)}
                    disabled={busy}
                    onClick={() => toggle(item.key)}
                  >
                    {selected.includes(item.key) && <Check size={14} />}
                    {item.title}
                    {item.expires_at ? " · " + date(item.expires_at) : ""}
                  </Button>
                ))}
              </div>
              {!rows(member.tags).length && (
                <p className="boss-muted">尚无可展示标签，可查看成就和权益。</p>
              )}
              <div className="boss-actions">
                <Button
                  disabled={busy || !dirty || load.loading || !!load.error}
                  onClick={() =>
                    void run(
                      () => update({ selected_tags: selected }),
                      "展示标签已保存"
                    ).catch(() => {})
                  }
                >
                  保存展示标签
                </Button>
                {dirty && (
                  <Button
                    variant="ghost"
                    onClick={() => {
                      setSelectedDraft(null)
                    }}
                  >
                    恢复已保存标签
                  </Button>
                )}
                <Button asChild variant="outline">
                  <Link to="/achievements">查看成就</Link>
                </Button>
              </div>
            </Panel>
            <Panel title="生日设置">
              <div className="boss-form">
                <Field
                  label="生日"
                  type="date"
                  value={birthday}
                  onChange={(value) => setBirthdayDraft(value)}
                  disabled={busy || !!member.birthday}
                  hint={
                    member.birthday
                      ? "生日登记后修改需联系客服核对"
                      : "生日用于生日祝福和当日消费积分规则"
                  }
                />
                {!member.birthday && (
                  <Button
                    disabled={busy || !birthday || load.loading || !!load.error}
                    onClick={() =>
                      confirm({
                        title: "确认登记生日",
                        description: `登记生日为 ${birthday}。登记后修改需要客服核对。`,
                        confirm: "确认登记",
                        action: () => update({ birthday }),
                      })
                    }
                  >
                    登记生日
                  </Button>
                )}
                <label className="boss-checkbox">
                  <input
                    name="birthday_public"
                    autoComplete="off"
                    type="checkbox"
                    checked={!!member.birthday_public}
                    disabled={busy || load.loading}
                    onChange={(event) =>
                      void run(
                        () => update({ birthday_public: event.target.checked }),
                        "生日展示设置已保存"
                      ).catch(() => {})
                    }
                  />
                  允许生日祝福公开展示
                </label>
              </div>
            </Panel>
          </>
        )}
      </State>
      {dialog}
    </>
  )
}
