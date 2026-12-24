import { coinText } from "@pilot/shared"
import {
  CircleDollarSign as PointsBalance,
  Gift as PointsGift,
  Sparkles,
  Ticket as PointsTicket,
  Trophy,
} from "lucide-react"
import { Button } from "@pilot/shared/ui/button"
import { Image, type Row } from "../ui"
import { EmptySurface } from "../visual-states"

export function PointsShopSection({
  rewards,
  points,
  kind,
  locked,
  busy,
  onSelectKind,
  onRedeem,
}: {
  rewards: Row[]
  points: number
  kind: string
  locked: boolean
  busy: boolean
  onSelectKind: (kind: string) => void
  onRedeem: (reward: Row) => void
}) {
  const rewardKinds = [
    ["", "全部"],
    ["PHYSICAL", "实物礼物"],
    ["VIRTUAL", "虚拟物品"],
    ["SERVICE", "服务权益"],
    ["TAG", "专属标签"],
    ["NAMING", "专属冠名"],
    ["BALANCE", coinText("浪花兑换")],
    ["POINTS", "积分奖励"],
  ]
  return (
    <section aria-label="积分好礼">
      <div
        className="boss-points-filters"
        role="group"
        aria-label="好礼分类"
      >
        {rewardKinds.map(([value, title]) => (
          <button
            key={value || "all"}
            type="button"
            aria-pressed={kind === value}
            onClick={() => onSelectKind(value ?? "")}
          >
            {title}
          </button>
        ))}
      </div>
      {rewards.length ? (
        <div className="boss-points-rewards">
          {rewards.map((item) => {
            const Icon =
              item.kind === "BALANCE"
                ? PointsBalance
                : ["TAG", "NAMING"].includes(item.kind)
                  ? Sparkles
                  : ["SERVICE", "VIRTUAL"].includes(item.kind)
                    ? PointsTicket
                    : item.kind === "POINTS"
                      ? Trophy
                      : PointsGift
            const soldOut = item.stock === 0
            const insufficient = points < item.point_cost
            return (
              <article className="boss-points-reward" key={item.id}>
                <div className="boss-points-reward-art">
                  {item.image_url ? (
                    <Image
                      src={item.image_url}
                      alt={item.name}
                      className="boss-points-reward-image"
                    />
                  ) : (
                    <Icon
                      size={32}
                      strokeWidth={1.4}
                      aria-hidden="true"
                    />
                  )}
                </div>
                <p className="boss-points-reward-kind">
                  {item.kind_label ||
                    rewardKinds.find(([value]) => value === item.kind)?.[1] ||
                    "积分权益"}
                </p>
                <h2>{item.name}</h2>
                <p className="boss-points-reward-price">
                  {Number(item.point_cost).toLocaleString()}
                  <span>积分</span>
                </p>
                <p className="boss-points-reward-stock">
                  {soldOut
                    ? "已兑完"
                    : item.stock == null || item.stock < 0
                      ? "不限份数"
                      : `剩余 ${item.stock} 份`}
                </p>
                <Button
                  variant={soldOut ? "secondary" : "outline"}
                  disabled={locked || soldOut || insufficient}
                  onClick={() => onRedeem(item)}
                >
                  {busy
                    ? "正在兑换…"
                    : soldOut
                      ? "已兑完"
                      : insufficient
                        ? "积分不足"
                        : "兑换"}
                </Button>
              </article>
            )
          })}
        </div>
      ) : (
        <EmptySurface
          page="points"
          title={kind ? "当前分类暂无权益" : "暂无积分好礼"}
          description={
            kind
              ? "试试其他分类，继续挑选心仪权益。"
              : "礼物上架后会展示在这里，请稍后再来。"
          }
          action={
            kind ? (
              <Button variant="outline" onClick={() => onSelectKind("")}>
                查看全部权益
              </Button>
            ) : undefined
          }
        />
      )}
    </section>
  )
}
