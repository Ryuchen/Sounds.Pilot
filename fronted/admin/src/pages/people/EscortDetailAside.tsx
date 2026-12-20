import { coinText, coinUnit } from "@pilot/shared"
import type { Row } from "@/components/business"
import { DataRegion, DataValue } from "@/components/page-data-state"
import PrivateImage from "@/components/PrivateImage"
import { Button } from "@/components/ui/button"
import {
  BadgeCheck,
  Banknote,
  Medal,
  ShieldAlert,
  WalletCards,
} from "@/components/ui/icons"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import { RecordSection as FormSection } from "../OrderRecordVisual"
import { depositCoins, pendingDepositRefund } from "./people-helpers"

export function EscortDetailAside({
  row,
  loading,
  error,
  mediaFailed,
  onMediaError,
  hasPerm,
  onEdit,
  onOperation,
}: {
  row: Row | null | undefined
  loading: boolean
  error: string
  mediaFailed: boolean
  onMediaError: () => void
  hasPerm: (perm: string) => boolean
  onEdit: (row: Row) => void
  onOperation: (kind: string, row: Row) => void
}) {
  return (
    <aside className="admin-provider-detail-aside space-y-4">
      <FormSection title="档案操作" note="敏感操作均需复核">
        <DataRegion label="档案操作" loading={loading} hasSnapshot={!!row}>
          {row && (
            <div className="admin-provider-detail-actions">
              {hasPerm("escort:edit") && (
                <Button
                  className="h-11"
                  disabled={loading || !!error}
                  onClick={() => onEdit(row)}
                >
                  编辑陪玩资料
                </Button>
              )}
              {hasPerm("escort:verify") && (
                <Button
                  variant="outline"
                  className="h-11"
                  disabled={loading || !!error}
                  onClick={() => onOperation("verify", row)}
                >
                  <BadgeCheck size={16} />
                  {row.is_verified ? "取消认证" : "认证陪玩"}
                </Button>
              )}
              {hasPerm("escort:dispose") && (
                <Button
                  variant="outline"
                  className="h-11"
                  disabled={loading || !!error}
                  onClick={() => onOperation("dispose", row)}
                >
                  <Medal size={16} />
                  奖励 / 罚款
                </Button>
              )}
              {hasPerm("escort:deposit_refund") && (
                <Button
                  variant="outline"
                  className="h-11"
                  disabled={
                    loading ||
                    !!error ||
                    (!(row.has_paid_deposit ?? row.deposit_paid > 0) &&
                      !pendingDepositRefund(row.id))
                  }
                  onClick={() => onOperation("deposit-refund", row)}
                >
                  <WalletCards size={16} />
                  {pendingDepositRefund(row.id)
                    ? "核对退押金"
                    : (row.has_paid_deposit ?? row.deposit_paid > 0)
                      ? "退还押金"
                      : "暂无可退押金"}
                </Button>
              )}
              {hasPerm("escort:deposit_topup") && row.deposit_mode === "CASH" && (
                <Button
                  variant="outline"
                  className="h-11"
                  disabled={loading || !!error}
                  onClick={() => onOperation("deposit-topup", row)}
                >
                  <Banknote size={16} />
                  线下押金补差
                </Button>
              )}
              <Button
                variant="ghost"
                className="h-11"
                onClick={() => onOperation("ban-history", row)}
              >
                <ShieldAlert size={16} />
                封禁记录
              </Button>
              {hasPerm("user:ban") && (
                <div className="grid grid-cols-2 gap-2">
                  <Button
                    variant="outline"
                    disabled={loading || !!error}
                    onClick={() => onOperation("ban", row)}
                  >
                    封禁账号
                  </Button>
                  <Button
                    variant="outline"
                    disabled={loading || !!error}
                    onClick={() => onOperation("unban", row)}
                  >
                    解除封禁
                  </Button>
                </div>
              )}
            </div>
          )}
        </DataRegion>
      </FormSection>
      <FormSection title="押金与通行证">
        <DataRegion label="押金与通行证" loading={loading} hasSnapshot={!!row}>
          {row && (
            <dl className="space-y-4 text-sm">
              {[
                [
                  "已缴押金",
                  row.deposit_paid == null
                    ? "—"
                    : depositCoins(row.deposit_paid) + coinText(" 浪花"),
                ],
                [
                  "应缴押金",
                  (row.effective_deposit_required ?? row.deposit_required) ==
                  null
                    ? "—"
                    : depositCoins(
                        row.effective_deposit_required ?? row.deposit_required,
                      ) + coinText(" 浪花"),
                ],
                [
                  "押金方式",
                  row.deposit_mode === "CASH"
                    ? "现金押金"
                    : row.deposit_mode === "EARNINGS"
                      ? "单抵押金"
                      : "—",
                ],
                [
                  "通行证",
                  row.pass_tier_display ||
                    (row.active_pass_tier === null ? "无通行证" : "—"),
                ],
                ["通行证到期", formatDateTime(row.pass_expires_at)],
              ].map(([label, value]) => (
                <div key={label}>
                  <dt className="text-xs text-muted-foreground">{label}</dt>
                  <dd className="mt-1 font-medium tabular-nums">{value}</dd>
                </div>
              ))}
            </dl>
          )}
        </DataRegion>
      </FormSection>
      <FormSection title="业绩与奖惩">
        <DataRegion label="业绩与奖惩" loading={loading} hasSnapshot={!!row}>
          {row && (
            <>
              <div className="admin-provider-performance">
                <div>
                  <strong>{row.rating_avg ?? "—"}</strong>
                  <p>综合评分</p>
                </div>
                <div>
                  <strong>{row.completed_order_count ?? "—"}</strong>
                  <p>完成订单</p>
                </div>
              </div>
              <dl className="admin-record-definition">
                <div>
                  <dt>累计奖励</dt>
                  <dd className="text-success">
                    <DataValue known={row.total_reward != null}>
                      +
                      {amountToPilotCoin(
                        row.total_reward,
                        row.dispose_coin_units_per_coin,
                      )}{" "}
                      {coinUnit()}
                    </DataValue>
                  </dd>
                </div>
                <div>
                  <dt>累计罚款</dt>
                  <dd className="text-destructive">
                    <DataValue known={row.total_penalty != null}>
                      {amountToPilotCoin(
                        -Number(row.total_penalty),
                        row.dispose_coin_units_per_coin,
                      )}{" "}
                      {coinUnit()}
                    </DataValue>
                  </dd>
                </div>
              </dl>
            </>
          )}
        </DataRegion>
      </FormSection>
      <FormSection title="介绍与资质材料">
        <DataRegion
          label="介绍与资质材料"
          loading={loading}
          hasSnapshot={!!row}
        >
          {row && (
            <>
              <PrivateImage label="防作弊凭证" urls={[row.cheat_proof_url]} />
              {row.intro_video_url && (
                <div className="mt-4">
                  {mediaFailed ? (
                    <p className="text-sm text-destructive">
                      视频暂不可读取，请刷新档案后重试。
                    </p>
                  ) : (
                    <video
                      controls
                      preload="metadata"
                      src={row.intro_video_url}
                      onError={onMediaError}
                      className="aspect-video w-full rounded-xl bg-muted"
                    />
                  )}
                </div>
              )}
            </>
          )}
        </DataRegion>
      </FormSection>
    </aside>
  )
}
