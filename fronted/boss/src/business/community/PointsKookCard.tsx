import { Copy as PointsCopy, Headphones as PointsHeadphones, Link2 as PointsLink } from "lucide-react"
import { toast } from "sonner"
import { Badge } from "@pilot/shared/ui/badge"
import { Button } from "@pilot/shared/ui/button"
import { date, type Row } from "../ui"

export function PointsKookCard({
  kook,
  binding,
  busy,
  disabled,
  onBind,
}: {
  kook: Row
  binding: Row | null
  busy: boolean
  disabled: boolean
  onBind: () => void
}) {
  return (
    <section
      className="boss-points-kook"
      aria-labelledby="points-kook-title"
    >
      <header>
        <span className="boss-points-kook-icon">
          <PointsHeadphones size={20} />
        </span>
        <div>
          <h2 id="points-kook-title">KOOK 积分</h2>
          <p>
            {kook.enabled
              ? "绑定本人账号后，在线与签到自动计分"
              : "当前 KOOK 积分活动未启用"}
          </p>
        </div>
        <Badge variant="secondary">
          {kook.bound
            ? "已连接"
            : kook.enabled
              ? "待绑定"
              : "未启用"}
        </Badge>
      </header>
      {kook.bound && (
        <div className="boss-points-kook-connected">
          <p>
            {kook.nickname || kook.kook_user_id || "已绑定本人账号"}
            {kook.online_points != null && ` · 在线获得 ${kook.online_points} 积分`}
          </p>
          {kook.checked_in != null && (
            <p>{kook.checked_in ? "今日已签到" : "今日尚未签到"}</p>
          )}
          {kook.rules && <p>{kook.rules}</p>}
        </div>
      )}
      {!kook.bound && kook.enabled && (
        <Button
          variant="outline"
          className="boss-points-bind"
          disabled={disabled}
          onClick={onBind}
        >
          <PointsLink size={16} />
          {busy ? "正在获取…" : "获取绑定码"}
        </Button>
      )}
      {binding && !kook.bound && (
        <div className="boss-points-binding">
          <strong>绑定 {binding.code}</strong>
          <p>{binding.instruction}</p>
          <p>有效至 {date(binding.expires_at)}</p>
          <Button
            variant="outline"
            onClick={() =>
              void navigator.clipboard
                .writeText("绑定 " + binding.code)
                .then(() => toast.success("绑定指令已复制"))
                .catch(() => toast.error("复制失败，请手动复制绑定码"))
            }
          >
            <PointsCopy size={16} />
            复制绑定指令
          </Button>
        </div>
      )}
    </section>
  )
}
