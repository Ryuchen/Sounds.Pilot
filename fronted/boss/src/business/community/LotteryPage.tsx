import { useCallback, useEffect, useRef, useState } from "react"
import { Link } from "react-router"
import { toast } from "sonner"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import "../lottery.css"
import {
  api,
  BackLink,
  Info,
  Panel,
  Pending,
  readIntent,
  requestId,
  rows,
  State,
  storeIntent,
  submitIntent,
  Title,
  useAction,
  useConfirm,
  useLoad,
  type Intent,
  type Row,
} from "../ui"
import { lotteryMotionKey } from "./community-shared"
import { LotteryResultPanel } from "./LotteryResultPanel"
import { LotteryWheel } from "./LotteryWheel"

export function LotteryPage() {
  const load = useLoad(async () => {
      const [campaign, points] = await Promise.all([
        api.get<any>("/club/lottery/"),
        api.get<any>("/club/points/"),
      ])
      return { campaign, points }
    }),
    [intent, setIntent] = useState<Intent | null>(() => readIntent("lottery")),
    [result, setResult] = useState<Row | null>(null),
    [phase, setPhase] = useState<
      "idle" | "request" | "summon" | "reveal" | "done"
    >("idle"),
    [revealed, setRevealed] = useState(0),
    [rotation, setRotation] = useState(0),
    [wheelPrizes, setWheelPrizes] = useState<Row[]>([]),
    [drawError, setDrawError] = useState(""),
    [simpleMotion, setSimpleMotion] = useState(() => {
      try {
        return localStorage.getItem(lotteryMotionKey) === "true"
      } catch {
        return false
      }
    }),
    [systemMotion, setSystemMotion] = useState(
      () =>
        typeof window !== "undefined" &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches
    ),
    active = useRef(true),
    drawLock = useRef(false),
    responseRef = useRef<Row | null>(null),
    reduced = useRef(simpleMotion || systemMotion),
    { busy, run } = useAction(),
    { confirm, dialog } = useConfirm()
  const campaign = load.data?.campaign,
    reduceMotion = simpleMotion || systemMotion,
    presenting = phase === "summon" || phase === "reveal",
    locked = busy || phase === "request" || presenting
  useEffect(() => {
    reduced.current = reduceMotion
  }, [reduceMotion])
  const finishReveal = useCallback(() => {
    const received = responseRef.current
    if (!received || !active.current) return
    setRevealed(received.draws.length)
    setPhase("done")
    drawLock.current = false
  }, [])
  useEffect(() => {
    active.current = true
    const media = window.matchMedia("(prefers-reduced-motion: reduce)"),
      change = () => setSystemMotion(media.matches),
      visibility = () => {
        if (document.hidden && responseRef.current) finishReveal()
      }
    media.addEventListener("change", change)
    document.addEventListener("visibilitychange", visibility)
    return () => {
      active.current = false
      media.removeEventListener("change", change)
      document.removeEventListener("visibilitychange", visibility)
    }
  }, [finishReveal])
  useEffect(() => {
    if (!result || !presenting) return
    if (reduceMotion || document.hidden) {
      finishReveal()
      return
    }
    const timer = window.setTimeout(
      () => {
        if (phase === "summon") {
          setPhase("reveal")
          setRevealed(1)
        } else if (revealed < result.draws.length)
          setRevealed((value) => value + 1)
        else finishReveal()
      },
      phase === "summon"
        ? 2100
        : revealed >= result.draws.length
          ? 300
          : result.draws[revealed - 1]?.rarity === "SSR"
            ? 460
            : 130
    )
    return () => window.clearTimeout(timer)
  }, [phase, revealed, result, presenting, reduceMotion, finishReveal])
  async function draw(original: Intent) {
    if (drawLock.current) throw new Error("请先完成本次奖品揭晓")
    drawLock.current = true
    responseRef.current = null
    setResult(null)
    setRevealed(0)
    setDrawError("")
    setPhase("request")
    let accepted = false
    try {
      const response = await submitIntent("lottery", original)
      accepted = true
      if (!active.current) return
      const claims = new Set<number>()
      if (
        response.count !== original.payload.count ||
        !Array.isArray(response.draws) ||
        response.draws.length !== original.payload.count ||
        !Number.isFinite(response.points_balance) ||
        response.points_balance < 0 ||
        response.draws.some((item: Row) => {
          if (
            !Number.isInteger(item.id) ||
            item.id < 1 ||
            !Number.isInteger(item.prize_id) ||
            item.prize_id < 1 ||
            !Number.isInteger(item.claim?.id) ||
            item.claim.id < 1 ||
            !item.claim.name_snapshot ||
            !["SSR", "SR", "R"].includes(item.rarity) ||
            claims.has(item.claim.id)
          )
            return true
          claims.add(item.claim.id)
          return false
        })
      )
        throw new Error(
          "本次抽奖已受理，展示结果暂不可用，请在权益记录核对奖品"
        )
      responseRef.current = response
      setResult(response)
      const prizes =
        campaign?.id === original.payload.campaign_id
          ? rows(campaign.prizes)
          : []
      setWheelPrizes(prizes)
      const focus =
          response.draws.find((item: Row) => item.rarity === "SSR") ||
          response.draws.find((item: Row) => item.rarity === "SR") ||
          response.draws[0],
        index = prizes.findIndex((item) => item.id === focus.prize_id)
      if (index >= 0) {
        const target = (360 - (index * 360) / prizes.length) % 360
        setRotation(
          (value) => value + 1440 + ((target - (value % 360) + 360) % 360)
        )
      }
      if (reduced.current || document.hidden) finishReveal()
      else if (index < 0) {
        setPhase("reveal")
        setRevealed(1)
      } else setPhase("summon")
    } catch (error: any) {
      drawLock.current = false
      if (active.current) {
        setPhase("idle")
        setDrawError(
          accepted
            ? "本次抽奖已受理，展示结果暂不可用，请到权益记录核对奖品。"
            : error.message || "抽奖结果暂未确认，请保留原请求"
        )
      }
      throw error
    } finally {
      if (active.current) {
        setIntent(readIntent("lottery"))
        load.reload()
      }
    }
  }
  function prepare(count: number) {
    if (!campaign || drawLock.current) return
    confirm({
      title: count === 10 ? "确认十连抽" : "确认抽奖",
      description: `使用 ${count === 10 ? (campaign.ten_draw_cost ?? campaign.point_cost * 10) : campaign.point_cost} 积分进行 ${count} 次抽奖，奖品与规则以当前活动为准。`,
      confirm: "确认抽奖",
      action: async () => {
        if (drawLock.current) throw new Error("请先完成本次奖品揭晓")
        if (readIntent("lottery")) throw new Error("请先核对上次抽奖")
        const original = {
          id: requestId("lottery"),
          path: "/club/lottery/",
          display: {
            name: `${campaign.name} · ${count} 次抽奖`,
            point_cost:
              count === 10
                ? (campaign.ten_draw_cost ?? campaign.point_cost * 10)
                : campaign.point_cost,
          },
          payload: {
            campaign_id: campaign.id,
            version: campaign.version,
            count,
          },
        }
        storeIntent("lottery", original)
        setIntent(original)
        await draw(original)
      },
    })
  }
  return (
    <>
      <BackLink to="/mine">个人中心</BackLink>
      <Title
        title="幸运转盘"
        description="查看奖池与积分规则，再决定是否参与"
        action={
          <Button asChild variant="outline">
            <Link to="/points?tab=claims">查看中奖权益</Link>
          </Button>
        }
      />
      <Pending
        busy={busy}
        intent={intent}
        retry={() => {
          if (intent && !drawLock.current)
            void run(() => draw(intent), "").catch(() => {})
        }}
      />
      {drawError && (
        <div className="boss-feedback error" role="alert">
          <p>{drawError}</p>
          <Button asChild variant="outline">
            <Link to="/points?tab=claims">核对中奖权益记录</Link>
          </Button>
        </div>
      )}
      <State {...load} empty={!!load.data && !campaign} emptyTitle="当前暂无开放的转盘活动" emptyDescription="可稍后再来看看，积分和权益记录会继续保留。" emptyAction={<Button asChild variant="outline"><Link to="/points">返回积分与权益</Link></Button>}>
        {!load.loading && load.data && !campaign && (
          <Panel>
            <p>当前暂无开放的转盘活动，可稍后再来看看。</p>
            <Button asChild variant="outline">
              <Link to="/points">返回积分与权益</Link>
            </Button>
          </Panel>
        )}
        {campaign && (
          <>
            <Panel title={campaign.name || "当前活动"} className="boss-lottery-campaign"><div className="boss-lottery-account"><div><span>可用积分</span><strong>{load.data?.points.points}<small>积分</small></strong></div><div><span>今日剩余</span><strong>{campaign.daily_remaining == null ? "按活动规则" : campaign.daily_remaining}<small>次</small></strong></div></div>
              <div
                className={`boss-lottery-stage${phase === "summon" ? " is-spinning" : ""}${reduceMotion ? " is-reduced" : ""}`}
              >
                <LotteryWheel
                  prizes={
                    wheelPrizes.length ? wheelPrizes : rows(campaign.prizes)
                  }
                  rotation={rotation}
                />
                <p className="boss-muted">
                  转盘分区仅用于展示，基础概率以下方公示为准。
                </p>
                {locked && (
                  <p role="status" aria-live="polite">
                    {phase === "request"
                      ? "正在确认本次抽奖结果，请勿重复操作…"
                      : "结果已确认，正在揭晓奖品…"}
                  </p>
                )}
              </div>
              <Info
                entries={[
                  ["当前积分", load.data?.points.points],
                  ["单次消耗", campaign.point_cost + " 积分"],
                  [
                    "今日剩余",
                    campaign.daily_remaining == null
                      ? "按活动规则执行"
                      : campaign.daily_remaining + " 次",
                  ],
                  [
                    "保底进度",
                    campaign.pity?.enabled
                      ? `${campaign.pity.count} / ${campaign.pity.limit}`
                      : undefined,
                  ],
                  [
                    "保底奖品",
                    campaign.pity?.enabled
                      ? campaign.pity.target_name
                      : undefined,
                  ],
                  [
                    "距离保底",
                    campaign.pity?.enabled
                      ? `最多再 ${campaign.pity.remaining} 抽`
                      : undefined,
                  ],
                ]}
              />
              {campaign.ten_guarantee?.enabled && (
                <p className="boss-muted" style={{ marginTop: 16 }}>
                  每次十连至少获得 {campaign.ten_guarantee.min_non_points}{" "}
                  份非积分奖。单抽与十连共享活动保底进度。
                </p>
              )}
              <p className="boss-muted" style={{ marginTop: 16 }}>
                {campaign.description || campaign.rules}
              </p>
              <div className="boss-actions boss-lottery-draw-actions" style={{ marginTop: 20 }}>
                <Button
                  disabled={
                    locked ||
                    !!intent ||
                    !campaign.enabled ||
                    load.loading ||
                    !!load.error ||
                    load.data!.points.points < campaign.point_cost ||
                    campaign.daily_remaining === 0
                  }
                  onClick={() => prepare(1)}
                >
                  抽一次 · {campaign.point_cost} 积分
                </Button>
                <Button
                  variant="outline"
                  disabled={
                    locked ||
                    !!intent ||
                    !campaign.enabled ||
                    !campaign.ten_guarantee?.available ||
                    load.loading ||
                    !!load.error ||
                    load.data!.points.points <
                      (campaign.ten_draw_cost ?? campaign.point_cost * 10) ||
                    (Number.isInteger(campaign.daily_remaining) &&
                      campaign.daily_remaining < 10)
                  }
                  onClick={() => prepare(10)}
                >
                  十连抽 · {campaign.ten_draw_cost ?? campaign.point_cost * 10}{" "}
                  积分
                </Button>
              </div>
              <div className="boss-actions" style={{ marginTop: 16 }}>
                <label className="boss-checkbox">
                  <input
                    name="reduce_motion"
                    autoComplete="off"
                    type="checkbox"
                    checked={reduceMotion}
                    disabled={systemMotion}
                    onChange={(event) => {
                      const value = event.target.checked
                      setSimpleMotion(value)
                      reduced.current = value || systemMotion
                      try {
                        localStorage.setItem(lotteryMotionKey, String(value))
                      } catch {
                        toast.error("本次设置已生效，浏览器未能保存偏好")
                      }
                      if (value) finishReveal()
                    }}
                  />
                  减少动态效果
                </label>
                {presenting && (
                  <Button variant="outline" onClick={finishReveal}>
                    跳过揭晓，查看全部奖品
                  </Button>
                )}
              </div>
              {systemMotion && (
                <p className="boss-muted">已跟随系统的减少动态效果设置。</p>
              )}
              {load.data!.points.points < campaign.point_cost && <div className="boss-feedback" role="status">积分不足，继续累积后再来。</div>}
              {campaign.daily_remaining === 0 && <div className="boss-feedback" role="status">今日抽奖次数已用完，请按活动规则下次再来。</div>}
              {!campaign.enabled && <p role="status">当前活动尚未开放</p>}
              {!campaign.ten_guarantee?.available && (
                <p className="boss-muted">
                  {campaign.ten_guarantee?.unavailable_reason ||
                    campaign.ten_guarantee?.reason}
                </p>
              )}
            </Panel>
            <Panel title="本期奖池 · 基础概率" className="boss-lottery-odds">{rows(campaign.prizes).map(item => <div key={item.id} className="boss-lottery-odds-row"><Badge variant="secondary">{item.rarity}</Badge><div><strong>{item.name}</strong>{item.description && <p>{item.description}</p>}</div><span>{Number(item.probability) / 100}%</span></div>)}</Panel>
          </>
        )}
      </State>
      {result && (
        <LotteryResultPanel
          result={result}
          revealed={revealed}
          reduceMotion={reduceMotion}
          presenting={presenting}
          onSkipReveal={finishReveal}
        />
      )}
      {dialog}
    </>
  )
}
