import { coinUnit, useCurrentStore } from "@pilot/shared"
import {
  ArrowRight as PointsArrowRight,
  ShieldCheck as PointsShield,
  Sparkles,
  Trophy,
} from "lucide-react"
import { useRef, useState } from "react"
import { Link, useNavigate } from "react-router"
import { Button } from "@pilot/shared/ui/button"
import {
  api,
  BackLink,
  money,
  Pending,
  queryUrl,
  readIntent,
  requestId,
  rows,
  State,
  storeIntent,
  submitIntent,
  useAction,
  useConfirm,
  useExpiryReload,
  useLoad,
  useQuery,
  type Intent,
  type Row,
} from "../ui"
import { rewardTerms } from "./community-shared"
import { PointsKookCard } from "./PointsKookCard"
import { PointsClaimsSection, PointsLedgerSection } from "./PointsRecordsSections"
import { PointsShopSection } from "./PointsShopSection"

export function PointsPage() {
  const store = useCurrentStore(),
    query = useQuery(),
    navigate = useNavigate(),
    tab = query.get("tab") || "shop",
    [kind, setKind] = useState(""),
    [claimBefore, setClaimBefore] = useState(""),
    [ledgerBefore, setLedgerBefore] = useState(""),
    [intent, setIntent] = useState<Intent | null>(() =>
      readIntent("redemption")
    ),
    [binding, setBinding] = useState<Row | null>(null),
    { busy, run } = useAction(),
    { confirm, dialog } = useConfirm()
  const load = useLoad(async () => {
    const [points, rewards, claims, kook] = await Promise.all([
      api.get<any>(queryUrl("/club/points/", { before: ledgerBefore })),
      api.get<any>("/club/rewards/"),
      api.get<any>(
        queryUrl("/club/claims/", { page_size: 20, before: claimBefore })
      ),
      api.get<any>("/club/kook-binding/"),
    ])
    return { points, rewards: rows(rewards), claims, kook }
  }, [claimBefore, ledgerBefore])
  async function redeem(original: Intent) {
    try {
      const claim = await submitIntent("redemption", original)
      void navigate("/reward-claim?id=" + claim.id)
    } finally {
      setIntent(readIntent("redemption"))
      load.reload()
    }
  }
  function prepare(reward: Row) {
    const description = [
      reward.description,
      reward.kind === "BALANCE"
        ? `到账 ${money(reward.balance_amount)} ${coinUnit()}`
        : "",
      reward.kind === "POINTS" ? `获得 ${reward.point_value} 积分` : "",
      reward.duration_months ? `${reward.duration_months} 个月` : "",
      reward.duration_days ? `${reward.duration_days} 天` : "",
    ]
      .filter(Boolean)
      .join("；")
    confirm({
      title: "确认积分兑换",
      description: (
        <>
          <p>
            使用 {reward.point_cost} 积分兑换「{reward.name}」。
          </p>
          <p>{description}</p>
          <p>兑换后可在权益记录中查看结果及补充交付资料。</p>
        </>
      ),
      confirm: "确认兑换",
      action: async () => {
        if (readIntent("redemption")) throw new Error("请先核对上次兑换")
        const original = {
          id: requestId("redeem"),
          path: "/club/redeem/",
          payload: {
            reward_id: reward.id,
            expected_point_cost: reward.point_cost,
            expected_terms: rewardTerms(reward),
          },
        }
        storeIntent("redemption", original)
        setIntent(original)
        await redeem(original)
      },
    })
  }
  const lastSnapshot = useRef<any>(null)
  if (load.data) lastSnapshot.current = load.data
  const data =
      load.data || (claimBefore || ledgerBefore ? lastSnapshot.current : null),
    visibleRewards = rows(data?.rewards).filter(
      (item) => !kind || item.kind === kind
    )
  useExpiryReload(
    rows(data?.claims.items)
      .filter(
        (claim) =>
          claim.kind_snapshot === "TAG" &&
          claim.status === "COMPLETED" &&
          !claim.tag_expired
      )
      .map((claim) => claim.expires_at),
    load.reload
  )
  const locked = busy || !!intent || load.loading || !!load.error
  return (
    <div className="boss-points-page">
      <BackLink to="/mine">个人中心</BackLink>
      <header className="boss-points-header"><p>{store.name}</p><h1>我的积分</h1><p>积分、兑换与权益记录</p></header>
      <Pending
        busy={busy}
        intent={intent}
        retry={() => {
          if (intent) void run(() => redeem(intent), "").catch(() => {})
        }}
      />
      <State
        {...load}
        data={data}
        errorAction={
          claimBefore || ledgerBefore ? (
            <Button
              variant="outline"
              onClick={() => {
                setClaimBefore("")
                setLedgerBefore("")
              }}
            >
              返回最新记录
            </Button>
          ) : undefined
        }
      >
        {data && (
          <div className="boss-points-sections">
            {load.error && (claimBefore || ledgerBefore) && (
              <p className="boss-points-stale" role="status">
                当前显示上次成功读取的记录，请重试加载或返回最新记录。
              </p>
            )}
            <section className="boss-points-hero" aria-label="积分账户">
              <span className="boss-points-orbit" aria-hidden="true" />
              <Trophy
                className="boss-points-trophy"
                strokeWidth={1}
                aria-hidden="true"
              />
              <div className="boss-points-hero-content">
                <p>可用积分</p>
                <strong>
                  {Number(data.points.points).toLocaleString()}
                  <small>积分</small>
                </strong>
                <div className="boss-points-hero-actions">
                  <Button asChild>
                    <Link to="/lottery">
                      <Sparkles size={16} />
                      幸运转盘
                      <PointsArrowRight size={14} />
                    </Link>
                  </Button>
                  <Button asChild variant="outline">
                    <Link to="/club-content?kind=POINT_RULES&from=points">积分规则</Link>
                  </Button>
                </div>
              </div>
            </section>
            {data.kook && (
              <PointsKookCard
                kook={data.kook}
                binding={binding}
                busy={busy}
                disabled={busy || load.loading || !!load.error}
                onBind={() =>
                  void run(async () => {
                    const result = await api.post<any>(
                      "/club/kook-binding/",
                      {}
                    )
                    setBinding({
                      ...result,
                      expires_at: new Date(
                        Date.now() + result.expires_in * 1000
                      ).toISOString(),
                    })
                  }, "").catch(() => {})
                }
              />
            )}
            <div
              className="boss-points-tabs"
              role="tablist"
              aria-label="积分记录视图"
            >
              {[
                ["shop", "积分好礼"],
                ["claims", "权益记录"],
                ["ledger", "积分明细"],
              ].map(([value, title]) => (
                <button
                  key={value}
                  type="button"
                  role="tab"
                  aria-selected={tab === value}
                  onClick={() => navigate(queryUrl("/points", { tab: value }))}
                >
                  {title}
                </button>
              ))}
            </div>
            {tab === "shop" && (
              <PointsShopSection
                rewards={visibleRewards}
                points={data.points.points}
                kind={kind}
                locked={locked}
                busy={busy}
                onSelectKind={setKind}
                onRedeem={prepare}
              />
            )}
            {tab === "claims" && (
              <PointsClaimsSection
                claims={data.claims}
                claimBefore={claimBefore}
                loading={load.loading}
                onReset={() => setClaimBefore("")}
                onLoadMore={setClaimBefore}
              />
            )}
            {tab === "ledger" && (
              <PointsLedgerSection
                points={data.points}
                ledgerBefore={ledgerBefore}
                loading={load.loading}
                onReset={() => setLedgerBefore("")}
                onLoadMore={setLedgerBefore}
              />
            )}
            <div className="boss-points-account-note">
              <PointsShield size={16} />
              <p>
                积分与兑换结果以账户记录为准；网络异常时请核对原申请，避免重复兑换。
              </p>
            </div>
          </div>
        )}
      </State>
      {dialog}
    </div>
  )
}
