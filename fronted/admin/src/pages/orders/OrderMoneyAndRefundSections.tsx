import { coinText, coinUnit, orderRefundRemaining, refundRoundingText } from "@pilot/shared"
import OrderSettlementBreakdown from "@/components/OrderSettlementBreakdown"
import type { Row } from "@/components/business"
import { amountToPilotCoin, formatDateTime } from "@/lib/format"
import { RecordSection as FormSection } from "../OrderRecordVisual"

export function OrderMoneyAndRefundSections({
  orderId,
  row,
  canViewSettlement,
}: {
  orderId: number
  row: Row
  canViewSettlement: boolean
}) {
  return (
    <>
      <FormSection
        title="金额与收益"
        note="成交金额、预计收益与结算状态分别展示"
      >
        <div className="admin-order-money-grid">
          {[
            ["original_amount", "原价"],
            ["boss_discount", "老板折扣优惠"],
            ["promo_discount", "活动优惠"],
            ["coupon_discount", "优惠券优惠"],
            [
              "provider_income",
              row.payment_status?.includes("REFUND")
                ? row.precise_income
                  ? "退款后保留收益"
                  : "原预计陪玩收益"
                : row.settlement_status === "SETTLED"
                  ? "陪玩实得"
                  : "预计陪玩收益",
            ],
            ["inviter_commission", "推荐人收益"],
            [
              "shop_income",
              row.is_gift_snapshot &&
              row.precise_income &&
              row.payment_status?.includes("REFUND")
                ? "退款后店铺留存"
                : "店铺留存快照",
            ],
          ].map(([key = "", label = ""]) => {
            const precise = ["provider_income", "shop_income"].includes(key)
              ? row.precise_income
              : null
            const amount = precise ? precise[key] : row[key]
            return (
              <div key={key}>
                <p className="text-xs text-muted-foreground">{label}</p>
                <p className="mt-1 tabular-nums">
                  {amount == null &&
                  ["provider_income", "inviter_commission", "shop_income"].includes(
                    key,
                  )
                    ? "待核对"
                    : `${amountToPilotCoin(amount, precise?.coin_units_per_coin ?? row.coin_units_per_coin)} ${coinText(" 浪花")}`}
                </p>
              </div>
            )
          })}
        </div>
        <p className="mt-3 rounded-lg bg-muted/50 p-3 text-xs leading-5 text-muted-foreground">
          订单净额和店铺留存均不等于利润，退款后按实际追回与冲正流水核对。
        </p>
      </FormSection>{" "}
      {canViewSettlement && (
        <OrderSettlementBreakdown orderId={orderId} revision={row} />
      )}
      {row.refund_summary && (
        <FormSection
          title="实际退款与追回"
          note="以实际退款与冲正流水为准"
        >
          <div className="admin-order-money-grid">
            {[
              [
                "累计退款",
                row.refund_summary.amount,
                row.refund_summary.coin_units_per_coin,
              ],
              ["原实付金额", row.amount, row.coin_units_per_coin],
              [
                "退款后保留金额",
                orderRefundRemaining(row),
                row.refund_summary.coin_units_per_coin,
              ],
            ].map(([label, value, units]) => (
              <div key={String(label)}>
                <p>{label}</p>
                <strong>
                  {value == null
                    ? "待核对"
                    : `${amountToPilotCoin(value, units)} ${coinUnit()}`}
                </strong>
              </div>
            ))}
          </div>
          <dl className="admin-record-definition">
            <div>
              <dt>退款笔数</dt>
              <dd>
                {row.refund_summary.refund_count ??
                  row.refund_summary.records?.length ??
                  "—"}{" "}
                笔
              </dd>
            </div>
            {row.refund_summary.recovered_amount != null && (
              <div>
                <dt>
                  {row.refund_summary.records?.some(
                    (refund: Row) => refund.deposit_deduction != null,
                  )
                    ? "累计资金追回"
                    : "累计追回收益"}
                </dt>
                <dd>
                  {amountToPilotCoin(
                    row.refund_summary.recovered_amount,
                    row.refund_summary.recovered_coin_units_per_coin,
                  )}{" "}
                  {coinUnit()}
                </dd>
              </div>
            )}
          </dl>
          <div className="admin-order-refund-records">
            {(row.refund_summary.records || []).map((refund: Row) => (
              <article key={refund.id}>
                <div>
                  <strong>
                    退款 #{refund.id} ·{" "}
                    {amountToPilotCoin(
                      refund.amount,
                      row.refund_summary.coin_units_per_coin,
                    )}{" "}
                    {coinUnit()}
                  </strong>
                  <time>{formatDateTime(refund.created_at)}</time>
                </div>
                <p>{refund.reason || "未填写退款原因"}</p>
                {refund.wallet_credit === null ? (
                  <p>原路入账待核对</p>
                ) : (
                  refund.wallet_credit && (
                    <p>
                      实际退回{" "}
                      {amountToPilotCoin(
                        refund.wallet_credit.amount,
                        refund.wallet_credit.coin_units_per_coin,
                      )}{" "}
                      {coinUnit()}
                    </p>
                  )
                )}
                {refund.points_return_hundredths === null ? (
                  <p>积分退回待核对</p>
                ) : (
                  typeof refund.points_return_hundredths === "number" && (
                    <p>退回 {refund.points_return_hundredths / 100} 积分</p>
                  )
                )}
                {refund.recovered_amount != null && (
                  <p>
                    已追回{" "}
                    {amountToPilotCoin(
                      refund.recovered_amount,
                      refund.recovered_coin_units_per_coin,
                    )}{" "}
                    {coinUnit()}
                  </p>
                )}
                {refund.deposit_deduction != null &&
                  refund.wallet_deduction != null && (
                    <p>
                      可用钱包扣款{" "}
                      {amountToPilotCoin(
                        refund.wallet_deduction,
                        refund.deduction_coin_units_per_coin ??
                          refund.recovered_coin_units_per_coin,
                      )}{" "}
                      {coinUnit()}
                      {" · "}现金押金扣款{" "}
                      {amountToPilotCoin(
                        refund.deposit_deduction,
                        refund.deduction_coin_units_per_coin ??
                          refund.recovered_coin_units_per_coin,
                      )}{" "}
                      {coinUnit()}
                    </p>
                  )}
                {refund.rounding_to_store != null && (
                  <p>
                    取整差额已入门店{" "}
                    {refundRoundingText(
                      refund.rounding_to_store.amount,
                      refund.rounding_to_store.coin_units_per_coin,
                    ) ?? "待核对"}
                  </p>
                )}
              </article>
            ))}
          </div>
        </FormSection>
      )}
    </>
  )
}
