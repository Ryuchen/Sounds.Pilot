import { coinText, coinUnit } from "@pilot/shared"
import { useState } from "react"
import { Link } from "react-router"
import { request } from "@/api/request"
import {
  Details,
  RefreshButton,
  Status,
  useLiveReload,
  useLoad,
  type Row,
} from "@/components/business"
import { DataRegion } from "@/components/page-data-state"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { CheckCircle2, Gamepad2 } from "@/components/ui/icons"
import { useAdminAuth } from "@/lib/auth"
import { amountToPilotCoin } from "@/lib/format"
import {
  RecordSection as FormSection,
  RecordNotice,
} from "../OrderRecordVisual"
import { EscortDetailAside } from "./EscortDetailAside"
import { ProviderVerification } from "./PeopleShared"
import { providerStatusText, qualificationText } from "./people-helpers"

export function EscortDetail({
  id,
  onClose,
  onEdit,
  onOperation,
}: {
  id: number
  onClose: () => void
  onEdit: (row: Row) => void
  onOperation: (kind: string, row: Row) => void
}) {
  const auth = useAdminAuth()
  const result = useLoad(
    async () => (await request<Row>({ url: "/escorts/" + id + "/" })).data,
    [id],
  )
  const [mediaFailed, setMediaFailed] = useState(false)
  useLiveReload(result.reload)
  const row = result.data
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose()
      }}
    >
      <DialogContent className="admin-provider-detail-dialog max-h-[94dvh] overflow-y-auto sm:max-w-[1440px]">
        <DialogHeader>
          <DialogTitle>陪玩档案详情</DialogTitle>
          <DialogDescription>核对接单资格、资料与资金快照。</DialogDescription>
        </DialogHeader>
        <div className="space-y-4">
          <section className="admin-provider-detail-hero rounded-xl border border-[#10285b] bg-[#10285b] p-6 text-white">
            <DataRegion
              label="陪玩档案摘要"
              loading={result.loading}
              hasSnapshot={!!row}
              error={result.error}
              retry={result.reload}
            >
              {row && (
                <div className="grid items-center gap-5 xl:grid-cols-[minmax(0,1fr)_auto]">
                  <div className="flex min-w-0 items-center gap-4">
                    {row.avatar_url ? (
                      <img
                        src={row.avatar_url}
                        alt=""
                        width={80}
                        height={80}
                        className="size-20 shrink-0 rounded-2xl object-cover"
                      />
                    ) : (
                      <span className="grid size-20 shrink-0 place-items-center rounded-2xl border border-white/15 bg-white/10 text-2xl font-semibold">
                        {String(row.display_name || row.username).slice(0, 1)}
                      </span>
                    )}
                    <div className="min-w-0">
                      <h2 className="flex flex-wrap items-center gap-2 text-2xl font-semibold tracking-tight">
                        {row.display_name || row.username}
                        <Status
                          value={row.status}
                          label={providerStatusText(row.status)}
                        />
                        <ProviderVerification value={row.is_verified} />
                      </h2>
                      <p className="mt-2 text-sm text-blue-100">
                        {row.escort_no} · {row.username}
                      </p>
                      <p className="mt-2 max-w-2xl text-sm leading-6 text-blue-100/80">
                        {row.bio || "未填写个人介绍"}
                      </p>
                    </div>
                  </div>
                  <dl className="grid grid-cols-3 gap-5">
                    {[
                      [row.rating_avg ?? "—", "综合评分"],
                      [row.completed_order_count ?? "—", "完成订单"],
                      [
                        row.price_per_hour == null
                          ? "—"
                          : amountToPilotCoin(
                              row.price_per_hour,
                              row.coin_units_per_coin,
                            ),
                        coinText("参考时价 · 浪花"),
                      ],
                    ].map(([value, label]) => (
                      <div key={label} className="border-l border-white/15 pl-4">
                        <dt className="text-xs text-blue-100">{label}</dt>
                        <dd className="mt-2 text-2xl font-semibold tabular-nums">
                          {value}
                        </dd>
                      </div>
                    ))}
                  </dl>
                </div>
              )}
            </DataRegion>
          </section>
          <div className="flex flex-wrap gap-2">
            <RefreshButton
              loading={result.loading}
              reload={() => {
                setMediaFailed(false)
                void result.reload()
              }}
            />
            {row && auth.hasPerm("escort:edit") && (
              <Button
                disabled={result.loading || !!result.error}
                onClick={() => onEdit(row)}
              >
                编辑资料
              </Button>
            )}
          </div>
          {row && !row.is_verified && (
            <div
              role="status"
              className="rounded-xl border border-warning/35 bg-warning/5 p-4 text-sm"
            >
              该陪玩尚未认证，请核对资料与接单资格后处理。
            </div>
          )}
          <div className="admin-provider-detail-grid">
            <div className="space-y-4">
              <FormSection
                title="基础资料"
                note="账号、展示资料与私密素材归档状态"
              >
                <DataRegion
                  label="基础资料"
                  loading={result.loading}
                  hasSnapshot={!!row}
                >
                  <Details
                    data={row || {}}
                    fields={[
                      ["phone", "联系手机"],
                      ["gender_display", "性别"],
                      ["city", "城市"],
                      ["service_area", "服务区域"],
                      ["level_name", "陪玩等级"],
                      ["rank_tier", "游戏段位"],
                      ["win_rate", "胜率（%）"],
                      ["created_at", "入驻时间"],
                    ]}
                  />
                </DataRegion>
              </FormSection>
              <FormSection
                title="接单资格"
                note={
                  Array.isArray(row?.qualifications) &&
                  row.qualifications.every(
                    (item: Row) => typeof item.is_active === "boolean",
                  )
                    ? `${row.qualifications.filter((item: Row) => item.is_active).length} 项启用 · 同范围可接低档，不同范围互不授权`
                    : "同范围可接低档，不同范围互不授权"
                }
              >
                <DataRegion
                  label="接单资格"
                  loading={result.loading}
                  hasSnapshot={!!row}
                >
                  {row && (
                    <>
                      <div className="admin-provider-qualifications">
                        {(row.qualifications || []).map(
                          (item: Row, index: number) => (
                            <section key={item.id || index}>
                              <div>
                                <strong>
                                  <Gamepad2 size={16} />
                                  {item.game_category_name}
                                </strong>
                                <Status
                                  value={item.is_active}
                                  label={
                                    item.is_active == null
                                      ? undefined
                                      : item.is_active
                                        ? "已启用"
                                        : "已停用"
                                  }
                                  tone={item.is_active ? "success" : "muted"}
                                />
                                <span>
                                  {item.price_per_hour === undefined
                                    ? "—"
                                    : item.price_per_hour === null
                                      ? "未设参考时价"
                                      : `${amountToPilotCoin(item.price_per_hour, row.coin_units_per_coin)} ${coinUnit()} / 小时`}
                                </span>
                              </div>
                              <dl>
                                {[
                                  [
                                    "服务方向",
                                    qualificationText(item.provider_kind),
                                  ],
                                  ["平台", qualificationText(item.platform)],
                                  [
                                    "难度",
                                    qualificationText(item.security_level),
                                  ],
                                  ["最高档位", item.grade_name || item.grade],
                                ].map(([label, value]) => (
                                  <div key={label}>
                                    <dt>{label}</dt>
                                    <dd>{value}</dd>
                                  </div>
                                ))}
                              </dl>
                            </section>
                          ),
                        )}
                      </div>
                      {!Array.isArray(row.qualifications) ? (
                        <Status readState="unread" />
                      ) : (
                        !row.qualifications.length && (
                          <div className="admin-record-empty">
                            <Gamepad2 size={24} />
                            <h3>尚未配置接单资格</h3>
                            <p>请在编辑资料中选择游戏、服务范围和最高档位。</p>
                          </div>
                        )
                      )}
                      <div className="mt-4">
                        <RecordNotice title="参考时价用于展示和排序">
                          订单价格以服务商品为准，派单时仍会重新核验资格。
                        </RecordNotice>
                      </div>
                    </>
                  )}
                </DataRegion>
              </FormSection>
              <FormSection
                title="服务技能"
                note={
                  row
                    ? `${row.game_category_names?.length ?? "—"} 款可接游戏 · ${row.service_item_names?.length ?? "—"} 项服务技能`
                    : "核对可接游戏与服务技能"
                }
              >
                <DataRegion
                  label="服务技能"
                  loading={result.loading}
                  hasSnapshot={!!row}
                >
                  {row && (
                    <>
                      <div className="admin-provider-game-tags">
                        {(row.game_category_names || []).map((name: string) => (
                          <span key={name}>{name}</span>
                        ))}
                        {!Array.isArray(row.game_category_names) ? (
                          <Status readState="unread" />
                        ) : (
                          !row.game_category_names.length && (
                            <Status
                              value="UNCONFIGURED"
                              label="尚未配置可接游戏"
                            />
                          )
                        )}
                      </div>
                      <div className="admin-provider-service-skills">
                        {!Array.isArray(row.service_item_names) && (
                          <Status readState="unread" />
                        )}
                        {(row.service_item_names || []).map((name: string) => (
                          <div key={name}>
                            <CheckCircle2 size={16} />
                            {name}
                          </div>
                        ))}
                      </div>
                    </>
                  )}
                </DataRegion>
              </FormSection>
              <FormSection
                title="操作记录"
                note="资料、认证与资金操作分别留痕"
              >
                <p className="text-sm text-muted-foreground">
                  完整操作记录可在审计日志中核对。
                </p>
                {auth.hasPerm("audit:view") && (
                  <Button asChild variant="outline" className="mt-4">
                    <Link to="/audit-logs">查看审计日志</Link>
                  </Button>
                )}
              </FormSection>
            </div>
            <EscortDetailAside
              row={row}
              loading={result.loading}
              error={result.error}
              mediaFailed={mediaFailed}
              onMediaError={() => setMediaFailed(true)}
              hasPerm={auth.hasPerm}
              onEdit={onEdit}
              onOperation={onOperation}
            />
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}
