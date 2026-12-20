import { useState } from "react"
import { COIN_UNIT, HUNDREDTH_COIN_UNIT, coinUnit } from "@pilot/shared"
import { toast } from "sonner"
import { request } from "@/api/request"
import {
  DataPageState,
  Feedback,
  Field,
  MutationDialog,
  Pagination,
  ReadOnlyNotice,
  RefreshButton,
  useList,
  useLoad,
  type Row,
} from "@/components/business"
import { DataValue } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import { useAdminAuth } from "@/lib/auth"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import {
  SourceDirectoryCard,
  SourcePageHeader,
  useSourceReviewState,
} from "@/pages/Catalog"
import { TierEditorDialog } from "./TierEditorDialog"

function VipUpgradeReviewDialog({
  row,
  onClose,
  onSaved,
}: {
  row: Row
  onClose: () => void
  onSaved: () => void
}) {
  const [decision, setDecision] = useState("")
  const [note, setNote] = useState("")
  return (
    <MutationDialog
      title="核对历史升级权益"
      description={`老板 ${row.account_name || row.account_no} · ${row.tier_name}。请先核实历史发放情况。`}
      onClose={onClose}
      disabled={!decision || note.trim().length < 2}
      onSubmit={async () => {
        await request({
          url: `/vip-upgrade-reviews/${row.id}/resolve/`,
          method: "POST",
          data: { decision, note: note.trim() },
        })
        toast.success(
          decision === "ISSUE" ? "已核对并补发" : "已记录历史发放结果"
        )
        onSaved()
      }}
    >
      <p className="text-sm">
        重算时净消费：
        <DataValue known={row.evidence?.net_consumption != null}>
          {amountToPilotCoin(row.evidence?.net_consumption)}
        </DataValue>{" "}
        {coinUnit()}
        。如确认补发，将按当前等级配置补足，已有记录不会重复发放。
      </p>
      <p className="text-xs text-muted-foreground">
        确认历史已发时，不会伪造发放记录；若安全箱券历史记录缺失，系统也不会自动创建新券，请保留核对依据。
      </p>
      {decision === "ISSUE" && (
        <div className="space-y-1 rounded border p-3 text-sm">
          <p>当前陪玩赠券：{row.companion_quantity} 张</p>
          {(row.current_rewards || []).map((item: Row) => (
            <p key={item.id}>
              {item.name}：最多补足 {item.quantity} 项
            </p>
          ))}
          {row.tier_active === false && (
            <p>该等级已停用，暂不能补发。</p>
          )}
        </div>
      )}
      <Field
        field={{
          key: "vip-review-decision",
          label: "核对结果",
          type: "select",
          options: [
            ["", "请选择"],
            ["ALREADY_ISSUED", "确认历史已发"],
            ["ISSUE", "确认历史未发并补发"],
          ],
        }}
        value={decision}
        onChange={setDecision}
      />
      <Field
        field={{
          key: "vip-review-note",
          label: "核对依据",
          type: "textarea",
          maxLength: 500,
        }}
        value={note}
        onChange={setNote}
      />
    </MutationDialog>
  )
}

function VipUpgradeReviewPanel() {
  const auth = useAdminAuth()
  const list = useList("vip-upgrade-reviews", { status: "PENDING" })
  const [editing, setEditing] = useState<Row | null>(null)
  return (
    <div className="space-y-3">
      <SourceDirectoryCard
        snapshotAvailable={!!list.data}
        retry={list.reload}
        title="历史升级权益待核对"
        description="停用前规则无法核实时，系统先重算等级，不自动补发权益。"
        rows={list.rows}
        loading={list.loading}
        error={list.error}
        minWidth={900}
        columns={[
          { key: "account_no", label: "老板编号" },
          { key: "account_name", label: "老板" },
          { key: "tier_name", label: "待核对等级" },
          {
            key: "created_at",
            label: "产生时间",
            render: (row) => formatDateTime(row.created_at),
          },
          {
            key: "actions",
            label: "操作",
            align: "right",
            render: (row) =>
              auth.hasPerm("engagement:edit") && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={list.loading || !!list.error}
                  onClick={() => setEditing(row)}
                >
                  核对
                </Button>
              ),
          },
        ]}
      />
      <Feedback message={list.error} retry={list.reload} />
      <Pagination
        snapshotAvailable={!!list.data}
        page={list.page}
        total={list.total}
        loading={list.loading}
        onChange={list.setPage}
        pageSize={list.pageSize}
        onPageSizeChange={list.setPageSize}
      />
      {editing && (
        <VipUpgradeReviewDialog
          row={editing}
          onClose={() => setEditing(null)}
          onSaved={list.reload}
        />
      )}
    </div>
  )
}

export function TiersPage() {
  const list = useList("vip-tiers")
  const pointsConfig = useLoad(
    async () => (await request<Row>({ url: "/club-config/" })).data
  )
  const canConfigurePoints =
    typeof pointsConfig.data?.base_points_rate === "number"
  const auth = useAdminAuth()
  const review = useSourceReviewState("/admin/vip-tiers/")
  const units = list.data?.coin_units_per_coin
  const locked =
    list.loading ||
    !!list.error ||
    review.locked ||
    (units !== COIN_UNIT && units !== HUNDREDTH_COIN_UNIT)
  const [editing, setEditing] = useState<Row | null>(null)

  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="vip-tiers"
    >
      <div className="space-y-4">
        <SourcePageHeader
          title="VIP 等级"
          description="累计确认消费达到门槛后自动升级，按权益类别补差，不以充值额代替实销。"
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
          {auth.hasPerm("engagement:edit") && (
            <Button
              variant="secondary"
              disabled={locked}
              onClick={() =>
                setEditing({
                  boss_type: null,
                  level: 1,
                  consumption_threshold: 0,
                  coin_units_per_coin: units,
                  benefits: {},
                  upgrade_rewards: [],
                  companion_service_ids: [],
                  safe_box_service_ids: [],
                  monthly_discount: 90,
                  monthly_coupon_count: 0,
                  season_discount: 80,
                  ...(canConfigurePoints ? { points_rate: 100 } : {}),
                  active: true,
                })
              }
            >
              新增等级
            </Button>
          )}
        </SourcePageHeader>
        <ReadOnlyNotice
          canEdit={auth.hasPerm("engagement:edit")}
          subject="VIP 权益"
        />
        <Feedback message={list.error} retry={list.reload} />
        <Feedback
          message={
            pointsConfig.error
              ? `积分倍率配置未读取：${pointsConfig.error}`
              : ""
          }
          retry={pointsConfig.reload}
        />
        <SourceDirectoryCard
          snapshotAvailable={!!list.data}
          retry={list.reload}
          title="VIP 等级权益"
          minWidth={1040}
          rows={list.rows}
          error={list.error}
          loading={list.loading}
          columns={[
            { key: "level", label: "VIP 等级" },
            { key: "name", label: "老板分级" },
            {
              align: "right",
              key: "consumption_threshold",
              label: "累计确认消费门槛",
              render: (row) =>
                `${amountToPilotCoin(row.consumption_threshold ?? row.recharge_threshold, row.coin_units_per_coin)} ${coinUnit()}`,
            },
            {
              key: "monthly_discount",
              label: "月券折扣",
              render: (row) => `${row.monthly_discount}%`,
            },
            { key: "monthly_coupon_count", label: "月券张数" },
            {
              key: "points_rate",
              label: "积分倍率",
              render: (row: Row) => {
                const rate = row.points_rate
                const rateKnown =
                  (typeof rate === "number" ||
                    (typeof rate === "string" && rate.trim() !== "")) &&
                  Number.isFinite(Number(rate))
                return (
                  <DataValue
                    known={!!pointsConfig.data}
                    loading={pointsConfig.loading}
                  >
                    {canConfigurePoints ? (
                      <DataValue known={rateKnown}>
                        {rateKnown ? `${Number(rate) / 100} 倍` : null}
                      </DataValue>
                    ) : (
                      "未开放"
                    )}
                  </DataValue>
                )
              },
            },
            {
              key: "season_discount",
              label: "赛季折扣",
              render: (row) => `${row.season_discount}%`,
            },
            {
              key: "active",
              label: "状态",
              align: "center",
              render: (row) => (row.active ? "启用" : "停用"),
            },
            {
              key: "actions",
              label: "操作",
              align: "right",
              render: (row) =>
                auth.hasPerm("engagement:edit") && (
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={locked}
                    onClick={() => setEditing(row)}
                  >
                    编辑权益
                  </Button>
                ),
            },
          ]}
        />
        <Pagination
          snapshotAvailable={!!list.data}
          page={list.page}
          total={list.total}
          loading={list.loading}
          onChange={list.setPage}
          pageSize={list.pageSize}
          onPageSizeChange={list.setPageSize}
        />
        {pointsConfig.data?.vip_threshold_recalculation_enabled === true && (
          <VipUpgradeReviewPanel />
        )}
        {editing && (
          <TierEditorDialog
            row={editing}
            canConfigurePoints={canConfigurePoints}
            canConfigureCouponTerms={
              pointsConfig.data?.vip_coupon_terms_config_enabled === true
            }
            couponTermsReadState={
              typeof pointsConfig.data?.vip_coupon_terms_config_enabled ===
              "boolean"
                ? undefined
                : !pointsConfig.data && pointsConfig.loading
                  ? "loading"
                  : !pointsConfig.data && pointsConfig.error
                    ? "error"
                    : "unread"
            }
            canRetireSafely={
              pointsConfig.data?.vip_coupon_protection_enabled === true
            }
            canRecalculateThreshold={
              pointsConfig.data?.vip_threshold_recalculation_enabled === true
            }
            vipEnabled={pointsConfig.data?.vip_enabled !== false}
            locked={locked}
            onClose={() => setEditing(null)}
            onSaved={list.reload}
          />
        )}
      </div>
    </DataPageState>
  )
}
