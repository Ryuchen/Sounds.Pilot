import { Link } from "react-router"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { Progress } from "@pilot/shared/ui"
import { Info, label, Panel, rows, type Row } from "../ui"
import { balanceAwardText } from "./community-shared"

export function LotteryResultPanel({
  result,
  revealed,
  reduceMotion,
  presenting,
  onSkipReveal,
}: {
  result: Row
  revealed: number
  reduceMotion: boolean
  presenting: boolean
  onSkipReveal: () => void
}) {
  return (
    <Panel title="本次抽奖结果">
      <Info
        entries={[
          ["抽奖次数", result.count],
          ["本次消耗", result.total_point_cost + " 积分"],
          ["剩余积分", result.points_balance],
        ]}
      />
      <div
        className={
          reduceMotion
            ? "boss-lottery-results is-reduced"
            : "boss-lottery-results"
        }
      >
        <p role="status" aria-live="polite" aria-atomic="true">
          已揭晓 {revealed} / {result.draws.length} 份奖品
        </p>
        <Progress
          aria-label="奖品揭晓进度"
          value={(revealed / result.draws.length) * 100}
        />
        <div className="boss-lottery-result-grid">
          {rows(result.draws).map((item, index) => (
            <article
              className={`boss-lottery-result-card${index < revealed ? " is-revealed" : " is-concealed"}`}
              key={item.id}
              aria-label={
                index < revealed
                  ? `第 ${index + 1} 份奖品`
                  : `第 ${index + 1} 份奖品等待揭晓`
              }
            >
              <span className="boss-muted">
                {String(index + 1).padStart(2, "0")}
              </span>
              {index < revealed ? (
                <>
                  <Badge
                    variant={item.rarity === "SSR" ? "default" : "secondary"}
                  >
                    {item.rarity}
                  </Badge>
                  <h3>{item.claim.name_snapshot}</h3>
                  <p className="boss-muted">
                    {balanceAwardText(item.claim) ??
                      (item.claim.status_label || label(item.claim.status))}
                    {item.is_pity ? " · 保底奖励" : ""}
                    {item.is_ten_guarantee ? " · 十连保障" : ""}
                  </p>
                  <Button asChild variant="outline">
                    <Link to={"/reward-claim?id=" + item.claim.id}>
                      {item.claim.status === "COMPLETED"
                        ? "查看奖励"
                        : "领取奖励"}
                    </Link>
                  </Button>
                </>
              ) : (
                <p>等待揭晓</p>
              )}
            </article>
          ))}
        </div>
        <p className="boss-muted">
          本次全部结果已由服务器确认并保存；积分奖励以实际到账为准，其他奖励可在权益记录查看。
        </p>
        {presenting && (
          <Button variant="outline" onClick={onSkipReveal}>
            跳过揭晓，查看全部奖品
          </Button>
        )}
      </div>
    </Panel>
  )
}
