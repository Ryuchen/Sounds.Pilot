import { coinUnit } from "@pilot/shared"
import PrivateImage from "@/components/PrivateImage"
import { DataTable, Feedback, Status, type Row } from "@/components/business"
import { Images, UsersRound } from "@/components/ui/icons"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import {
  SegmentReportReview,
  SegmentSettlementPlan,
} from "./OrderSegmentReview"

export { SegmentReportReview, SegmentSettlementPlan }

export function OrderFulfillmentSections({
  orderId,
  row,
  canViewOrder,
  canViewReport,
  canAuditReport,
  onReload,
}: {
  orderId: number
  row: Row
  canViewOrder: boolean
  canViewReport: boolean
  canAuditReport: boolean
  onReload: () => Promise<unknown>
}) {
  return (
    <>
      {row.team_progress && (
        <DataTable
          title={
            row.team_progress.stage === "ENTRY"
              ? "入队截图进度"
              : row.team_progress.stage === "COMPLETION"
                ? "结单截图进度"
                : "履约截图进度"
          }
          titleIcon={Images}
          description={`已提交 ${row.team_progress.submitted_count ?? "—"}/${row.team_progress.total_count ?? "—"}`}
          rows={row.team_progress.members || []}
          columns={[
            { key: "nickname", label: "陪玩" },
            {
              key: "submitted",
              label: "提交状态",
              render: (member) => (
                <Status
                  value={
                    member.submitted == null
                      ? undefined
                      : member.submitted
                        ? "SUBMITTED"
                        : "WAITING"
                  }
                  label={
                    member.submitted == null
                      ? undefined
                      : member.submitted
                        ? "已提交"
                        : "等待提交"
                  }
                  tone={member.submitted ? "success" : "warning"}
                />
              ),
            },
          ]}
        />
      )}
      {row.application_progress && (
        <p className="rounded-xl border p-4 text-sm">
          接单申请 {row.application_progress.total} 组 · 等待搭档确认{" "}
          {row.application_progress.waiting_partner} 组
        </p>
      )}
      {row.prestart_handoffs?.length > 0 && (
        <section className="space-y-3 rounded-xl border p-4">
          <h3 className="font-semibold">服务前更换陪玩记录</h3>
          {row.prestart_handoffs.map((item: Row) => (
            <article key={item.id} className="space-y-1 border-t pt-3 text-sm">
              <p>
                {item.old_snapshot?.provider_name_snapshot ||
                  `陪玩 #${item.old_provider}`}{" "}
                →{" "}
                {item.new_snapshot?.provider_name_snapshot ||
                  `陪玩 #${item.new_provider}`}
              </p>
              <p className="text-muted-foreground">
                {formatDateTime(item.created_at)} ·{" "}
                {item.operator_name || `员工 #${item.operator}`} · {item.reason}
              </p>
              {item.new_snapshot?.legacy_minimum_review && (
                <p className="text-xs text-muted-foreground">
                  历史最低等级核对：
                  {item.new_snapshot.legacy_minimum_review.original_requirement}
                  ；按
                  {item.new_snapshot.legacy_minimum_review.choice === "NONE"
                    ? "不限等级"
                    : item.new_snapshot.legacy_minimum_review.level_name}
                  校验。依据：{item.new_snapshot.legacy_minimum_review.evidence}
                </p>
              )}
              <p className="text-xs text-muted-foreground">
                原预期收益{" "}
                {amountToPilotCoin(
                  Number(item.old_snapshot?.provider_income || 0) +
                    Number(item.old_snapshot?.subsidy_amount || 0),
                )}{" "}
                {coinUnit()}；接替预期收益{" "}
                {amountToPilotCoin(
                  Number(item.new_snapshot?.provider_income || 0) +
                    Number(item.new_snapshot?.subsidy_amount || 0),
                )}{" "}
                {coinUnit()}。抽成：
                {item.new_snapshot?.commission_type === "FIXED"
                  ? `固定 ${amountToPilotCoin(item.new_snapshot?.commission_fixed || 0)} ${coinUnit()}`
                  : `${item.new_snapshot?.commission_rate ?? "—"}%`}
              </p>
            </article>
          ))}
        </section>
      )}
      {row.original_attribution?.segments?.length > 0 && (
        <section className="space-y-3 rounded-xl border p-4">
          <h3 className="font-semibold">履约凭证</h3>
          {row.original_attribution.segments.map((segment: Row) => (
            <article key={segment.id} className="space-y-2 border-t pt-3 text-sm">
              <p>
                陪玩 #{segment.provider} · 履约段 #{segment.id} · 入队{" "}
                {segment.started_at
                  ? formatDateTime(segment.started_at)
                  : "尚未入队"}
                {segment.released_at
                  ? ` · 转出 ${formatDateTime(segment.released_at)}`
                  : ""}
              </p>
              {canViewReport ? (
                <div className="flex flex-wrap gap-3">
                  {segment.entry_image_url ? (
                    <PrivateImage
                      label="查看入队截图"
                      urls={[segment.entry_image_url]}
                    />
                  ) : (
                    <span className="text-muted-foreground">暂无入队截图</span>
                  )}
                  {segment.completion_image_url ? (
                    <PrivateImage
                      label="查看结单截图"
                      urls={[segment.completion_image_url]}
                    />
                  ) : (
                    <span className="text-muted-foreground">暂无结单截图</span>
                  )}
                </div>
              ) : (
                <p className="text-muted-foreground">查看凭证需要报单查看权限</p>
              )}
              {segment.segment_report && (
                <SegmentReportReview
                  orderId={orderId}
                  segmentId={segment.id}
                  report={segment.segment_report}
                  canAudit={canAuditReport}
                  onSaved={onReload}
                />
              )}
            </article>
          ))}
        </section>
      )}
      {row.original_attribution?.transfers?.length > 0 && (
        <section className="space-y-3 rounded-xl border p-4">
          <h3 className="font-semibold">转单原价份额记录</h3>
          {row.original_attribution.transfers.map((item: Row) => (
            <article key={item.id} className="space-y-1 border-t pt-3 text-sm">
              <p>
                陪玩 #{item.old_provider} → 陪玩 #{item.new_provider}：原份额{" "}
                {amountToPilotCoin(item.original_share_before)} {coinUnit()}，原陪玩{" "}
                {amountToPilotCoin(item.retained_share)}，接替陪玩{" "}
                {amountToPilotCoin(item.transferred_share)}
              </p>
              <p className="text-muted-foreground">
                {formatDateTime(item.created_at)} ·{" "}
                {item.operator_name || `员工 #${item.operator}`} ·{" "}
                {item.agreement}
              </p>
            </article>
          ))}
        </section>
      )}
      {row.original_attribution?.financial_capture && (
        <section className="space-y-3 rounded-xl border p-4">
          <h3 className="font-semibold">接入时成交与抽成快照</h3>
          <p className="text-xs text-muted-foreground">
            本记录用于核对，不代表实际结算或打款。
          </p>
          {canViewOrder &&
            canViewReport &&
            row.original_attribution?.segments?.some(
              (segment: Row) => segment.segment_report,
            ) && <SegmentSettlementPlan orderId={orderId} revision={row} />}
          {row.original_attribution.financial_capture.status === "REVIEW" && (
            <p className="text-sm">
              待核对：{row.original_attribution.financial_capture.review_reason}
            </p>
          )}
          {row.original_attribution.financial_capture.segments.map((item: Row) => (
            <article key={item.segment} className="space-y-1 border-t pt-3 text-sm">
              <p>
                陪玩 #{item.provider} · 履约段 #{item.segment} · 接入成交基数{" "}
                {amountToPilotCoin(item.incoming_basis)} {coinUnit()}
              </p>
              <p className="text-muted-foreground">
                抽成{" "}
                {item.commission_type === "FIXED"
                  ? `固定 ${amountToPilotCoin(item.commission_fixed)} ${coinUnit()}`
                  : `${item.commission_rate}%`}{" "}
                · 接入时预计收益 {amountToPilotCoin(item.income_at_entry)}{" "}
                {coinUnit()}
                {item.retained_basis != null
                  ? ` · 转出后保留基数 ${amountToPilotCoin(item.retained_basis)} ${coinUnit()}`
                  : ""}
              </p>
            </article>
          ))}
          {(row.original_attribution.financial_capture.transfers || []).map(
            (item: Row) => (
              <article
                key={`basis-${item.id}`}
                className="space-y-1 border-t pt-3 text-sm"
              >
                <p>
                  陪玩 #{item.old_provider} → 陪玩 #{item.new_provider} ·
                  转单前成交基数 {amountToPilotCoin(item.basis_before)} {coinUnit()}
                </p>
                <p className="text-muted-foreground">
                  原陪玩保留 {amountToPilotCoin(item.retained_basis)}，接替陪玩{" "}
                  {amountToPilotCoin(item.transferred_basis)} {coinUnit()}；
                  {row.original_attribution.financial_capture.segments.some(
                    (segment: Row) => segment.segment === item.new_segment,
                  )
                    ? "逐段结算待核对。"
                    : "接替抽成和结算待核对。"}
                </p>
                {item.fixed_fee_store_shortfall > 0 && (
                  <p className="text-muted-foreground">
                    门店承担固定抽成差额{" "}
                    {amountToPilotCoin(item.fixed_fee_store_shortfall)}{" "}
                    {coinUnit()}，尚未结算。
                  </p>
                )}
              </article>
            ),
          )}
        </section>
      )}
      {(row.provider_requirement?.label ||
        row.gameplay_snapshot?.name ||
        row.roulette_result?.name) && (
        <section className="space-y-3 rounded-xl border p-4">
          <h3 className="font-semibold">玩法与履约快照</h3>
          {row.provider_requirement?.label && (
            <p className="text-sm">接单范围：{row.provider_requirement.label}</p>
          )}
          {row.gameplay_snapshot?.name && (
            <p className="text-sm">
              {row.gameplay_snapshot.name} ·{" "}
              {row.gameplay_snapshot.platform_name} ·{" "}
              {row.gameplay_snapshot.security_level_name}
            </p>
          )}
          {row.roulette_result?.name && (
            <p className="text-sm">
              转盘目标：{row.roulette_result.name} ·{" "}
              {row.roulette_result.description}
            </p>
          )}
          {row.gameplay_snapshot?.rules && (
            <p className="text-sm leading-6 whitespace-pre-wrap">
              {row.gameplay_snapshot.rules}
            </p>
          )}
        </section>
      )}
      <DataTable
        title="履约陪玩"
        titleIcon={UsersRound}
        rows={row.providers || []}
        columns={[
          { key: "provider_name", label: "陪玩" },
          { key: "provider_no", label: "编号" },
          {
            key: "status",
            label: "履约状态",
            render: (person) => <Status value={person.status} />,
          },
          {
            align: "right",
            key: "provider_income",
            label: "分账收益",
            render: (person) => {
              const precise = person.precise_income
              const amount = precise
                ? precise.posted_income
                : person.provider_income
              if (amount == null) {
                return precise?.expected_income != null ? "待入账" : "待核对"
              }
              return `${amountToPilotCoin(amount, precise?.coin_units_per_coin)} ${coinUnit()}`
            },
          },
          {
            align: "right",
            key: "expected_income",
            label: "预计收益",
            render: (person) => {
              const precise = person.precise_income
              const amount = precise
                ? precise.expected_income
                : person.expected_income
              return amount == null
                ? "待核对"
                : `${amountToPilotCoin(amount, precise?.coin_units_per_coin)} ${coinUnit()}`
            },
          },
        ]}
      />
      {row.service_action_block_reason && (
        <Feedback message={row.service_action_block_reason} />
      )}
    </>
  )
}
