import { ChevronRight, History as PointsHistory } from "lucide-react"
import { Link } from "react-router"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { date, label, rows, type Row } from "../ui"
import { EmptySurface } from "../visual-states"
import { balanceAwardText } from "./community-shared"

const sourceLabel = (value: string) =>
  ({
    REDEMPTION: "积分兑换",
    LOTTERY: "幸运转盘",
    VIP: "会员权益",
    GIFT: "赠礼权益",
  })[value] || value

export function PointsClaimsSection({
  claims,
  claimBefore,
  loading,
  onReset,
  onLoadMore,
}: {
  claims: Row
  claimBefore: string
  loading: boolean
  onReset: () => void
  onLoadMore: (cursor: string) => void
}) {
  const claimRows = rows(claims.items)
  return (
    <section className="boss-points-claims" aria-label="权益记录">
      {claimRows.map((item) => {
        const notices = [
          ...new Set(
            [
              item.tag_revision_required ? "请按客服意见修改后提交" : "",
              item.kind_snapshot === "TAG" &&
              !item.tag_expired &&
              item.tag_editable
                ? item.tag_revision_submitted
                  ? "已提交修改，等待复核"
                  : "标签暂停展示，请修改后提交"
                : "",
              item.kind_snapshot === "TAG" &&
              !item.tag_expired &&
              !item.tag_editable &&
              item.status === "COMPLETED" &&
              item.tag_reviewed === false
                ? "标签待审核"
                : "",
              item.tag_expired ? "标签已到期" : "",
            ].filter(Boolean)
          ),
        ]
        return (
          <Link
            key={item.id}
            to={"/reward-claim?id=" + item.id}
            className="boss-points-claim"
          >
            <div className="boss-points-claim-heading">
              <div>
                <h2>{item.name_snapshot}</h2>
                <p>
                  {sourceLabel(item.source)} · {date(item.created_at)}
                </p>
              </div>
              <Badge variant="secondary">
                {balanceAwardText(item) ?? (item.status_label || label(item.status))}
              </Badge>
            </div>
            {notices.length > 0 && (
              <div className="boss-points-claim-notice">
                {notices.map((notice) => (
                  <p key={notice}>{notice}</p>
                ))}
              </div>
            )}
            <span className="boss-points-claim-link">
              查看交付详情
              <ChevronRight size={14} />
            </span>
          </Link>
        )
      })}
      {!claimRows.length && (
        <EmptySurface
          page="points"
          title="暂无权益记录"
          description="兑换后的权益与交付进度会在这里显示。"
        />
      )}
      <div className="boss-points-pagination">
        <Button
          variant="ghost"
          disabled={!claimBefore || loading}
          onClick={onReset}
        >
          <PointsHistory size={16} />
          返回最新
        </Button>
        {claims.next ? (
          <Button
            variant="ghost"
            disabled={loading}
            onClick={() => onLoadMore(String(claims.next))}
          >
            查看更多
            <ChevronRight size={14} />
          </Button>
        ) : (
          claimRows.length > 0 && (
            <span>
              {claimBefore ? "没有更早的记录" : "已显示全部权益记录"}
            </span>
          )
        )}
      </div>
    </section>
  )
}

export function PointsLedgerSection({
  points,
  ledgerBefore,
  loading,
  onReset,
  onLoadMore,
}: {
  points: Row
  ledgerBefore: string
  loading: boolean
  onReset: () => void
  onLoadMore: (cursor: string) => void
}) {
  const listRows = rows(points.list)
  return (
    <section className="boss-points-ledger" aria-label="积分明细">
      {listRows.map((item) => {
        const amount = item.amount ?? item.points
        return (
          <div className="boss-points-ledger-row" key={item.id}>
            <div>
              <h2>
                {item.reason || item.remark || item.kind_label || item.kind}
              </h2>
              <p>{date(item.created_at)}</p>
            </div>
            <strong className={amount > 0 ? "positive" : undefined}>
              {amount > 0 ? "+" : ""}
              {amount}
            </strong>
          </div>
        )
      })}
      {!listRows.length && (
        <EmptySurface
          page="points"
          title="暂无积分变动记录"
          description="积分获得与使用记录会在这里显示。"
        />
      )}
      <div className="boss-points-pagination">
        <Button
          variant="ghost"
          disabled={!ledgerBefore || loading}
          onClick={onReset}
        >
          <PointsHistory size={16} />
          返回最新
        </Button>
        {points.next ? (
          <Button
            variant="ghost"
            disabled={loading}
            onClick={() => onLoadMore(String(points.next))}
          >
            加载更多
            <ChevronRight size={14} />
          </Button>
        ) : (
          listRows.length > 0 && <span>没有更早的明细</span>
        )}
      </div>
    </section>
  )
}
