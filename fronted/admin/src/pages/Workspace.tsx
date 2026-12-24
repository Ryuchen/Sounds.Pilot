import { useState } from "react"
import { Link } from "react-router"
import {
  ArrowRight,
  ChevronDown,
  ClipboardList,
  FileCheck2,
  Headphones,
  Package,
  ShieldCheck,
  UsersRound,
} from "@/components/ui/icons"
import { useCurrentStore } from "@pilot/shared"
import { useAdminAuth } from "@/lib/auth"
import { canReadStoreOrderExportAudit } from "@/lib/order-export-audit"
import { Button } from "@/components/ui/button"
import { PageHeader } from "@/components/business"

export default function WorkspacePage() {
  const auth = useAdminAuth(),
    store = useCurrentStore()
  const [identityOpen, setIdentityOpen] = useState(false)
  const tasks = [
    {
      to: "/dictionaries",
      name: store.status === "CONFIGURING" ? "开店设置清单" : "快捷配置",
      description: store.status === "CONFIGURING" ? "核对本店开业所需的核心配置" : "按业务查找本店规则与配置入口",
      action: store.status === "CONFIGURING" ? "开始配置" : "打开配置",
      permission: ["dictionary:view", "dictionary:edit"],
      icon: ShieldCheck,
    },
    {
      to: "/deposit-rules",
      name: "押金与结款规则",
      description: "核对本店陪玩资格和收益规则",
      action: "核对规则",
      permission: "deposit_rule:view",
      icon: ShieldCheck,
    },
    {
      to: "/orders?dispatch=quick",
      name: "新建客服代单",
      description: "核对老板、服务、价格与付款确认",
      action: "开始代单",
      permission: "order:dispatch",
      icon: Headphones,
    },
    {
      to: "/orders?queue=staff_dispatch",
      name: "查看待派订单",
      description: "查看本店待派订单、服务信息和当前状态",
      action: "查看订单",
      permission: "order:view",
      icon: ClipboardList,
    },
    {
      to: "/reports",
      name: auth.hasPerm("report:audit") ? "审核履约报单" : "查看履约报单",
      description: "核对陪玩提交的履约凭证、分账份额和审核结果",
      action: auth.hasPerm("report:audit") ? "审核报单" : "查看报单",
      permission: "report:view",
      icon: ShieldCheck,
    },
    {
      to: "/users",
      name: "本店老板资料",
      description: "查看本店客户资料和关联业务",
      action: "查看资料",
      permission: "user:view",
      icon: UsersRound,
    },
    {
      to: "/modules",
      name: "老板端 H5 与品牌",
      description: "查看购买授权、客户侧定制和需求记录",
      action: "查看授权",
      permission: ["module:view", "module:manage"],
      icon: Package,
    },
    {
      to: "/order-export-audit",
      name: "订单导出审计",
      description: "核对本店订单导出凭证、操作人与服务器脱敏筛选摘要",
      action: "查看导出审计",
      permission: "order_export_audit:view",
      icon: FileCheck2,
    },
  ].filter(
    (task) =>
      (task.to === "/order-export-audit"
        ? canReadStoreOrderExportAudit(auth.user)
        : auth.hasPerm(task.permission)) &&
      (task.to !== "/orders?dispatch=quick" || auth.hasPerm("order:view")) &&
      (store.status !== "CONFIGURING" ||
        ["/dictionaries", "/deposit-rules", "/modules"].includes(task.to))
  )
  const firstTask = store.status === "CONFIGURING" ? tasks[0]
    : tasks.find(task => task.to === "/orders?queue=staff_dispatch") ?? tasks.find(task => task.to === "/reports") ?? tasks[0]
  const otherTasks = tasks.filter(task => task !== firstTask)
  const roleLabel = auth.profile?.is_superuser
    ? "俱乐部管理员 / 经营者"
    : auth.hasPerm("order:dispatch")
      ? "客服工作区"
      : "本店业务工作区"
  const headerDescription = store.status === "CONFIGURING"
    ? `${roleLabel} · ${store.name} · 完成开店准备后可使用已授权业务`
    : `${roleLabel} · ${store.name} · 仅当前俱乐部数据 · 可用功能由账号权限决定`
  return (
    <div className="space-y-4">
      <PageHeader
        title="我的工作台"
        tag={store.status === "CONFIGURING" ? "待配置" : undefined}
        description={headerDescription}
      />
      <section aria-labelledby="workspace-tasks-heading" className="rounded-lg border bg-card text-card-foreground">
        <h2 id="workspace-tasks-heading" className="border-b px-4 py-3 text-sm font-semibold">
          {store.status === "CONFIGURING" ? "开店准备" : "当前可用任务"}
        </h2>
        {firstTask ? (
          <ul className="divide-y">
            <li className="flex items-center gap-3 px-4 py-3">
              <firstTask.icon className="size-4 shrink-0 text-primary" aria-hidden="true" />
              <div className="min-w-0 flex-1">
                <h3 className="text-sm font-semibold">{firstTask.name}</h3>
                <p className="mt-0.5 text-xs leading-5 text-muted-foreground">{firstTask.description}</p>
              </div>
              <Button asChild className="shrink-0 duration-[160ms]">
                <Link to={firstTask.to === "/dictionaries" && store.status === "CONFIGURING" ? "/dictionaries?section=checklist" : firstTask.to} aria-label={`${firstTask.action}：${firstTask.name}`}>
                  {firstTask.action}
                  <ArrowRight size={16} />
                </Link>
              </Button>
            </li>
            {otherTasks.map((task) => (
              <li key={task.to}>
                <Link
                  to={task.to}
                  className="group flex items-center gap-3 px-4 py-3 transition-colors duration-[160ms] hover:bg-muted/50 focus-visible:outline-2 focus-visible:outline-ring motion-reduce:transition-none"
                >
                  <task.icon className="size-4 shrink-0 text-primary" aria-hidden="true" />
                  <span className="min-w-0 flex-1">
                    <span className="block text-sm font-medium">{task.name}</span>
                    <span className="mt-0.5 block text-xs leading-5 text-muted-foreground">{task.description}</span>
                  </span>
                  <ArrowRight className="size-4 shrink-0 text-muted-foreground transition-transform duration-[160ms] group-hover:translate-x-0.5 motion-reduce:transition-none motion-reduce:transform-none" aria-hidden="true" />
                </Link>
              </li>
            ))}
          </ul>
        ) : (
          <p className="px-4 py-6 text-sm text-muted-foreground">
            当前账号暂未获得业务任务权限，请联系本店管理员。
          </p>
        )}
        <div className="border-t px-4 py-2">
          <button
            type="button"
            className="inline-flex items-center gap-1.5 rounded-md text-xs font-medium text-muted-foreground transition-colors duration-[160ms] hover:text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring motion-reduce:transition-none"
            aria-expanded={identityOpen}
            aria-controls="workspace-identity"
            onClick={() => setIdentityOpen(open => !open)}
          >
            <span>{identityOpen ? "收起身份说明" : "展开身份说明"}</span>
            <ChevronDown className={`size-3.5 shrink-0 transition-transform duration-[160ms] motion-reduce:transition-none ${identityOpen ? "rotate-180" : ""}`} aria-hidden="true" />
          </button>
          <div id="workspace-identity" hidden={!identityOpen} className="mt-2 border-t pt-3">
            <dl className="grid grid-cols-2 gap-x-8 gap-y-3">
              <div>
                <dt className="text-xs text-muted-foreground">门店经营者 / 店长</dt>
                <dd className="mt-1 text-sm">本店管理账号登录后台，查看已授权的经营和产品配置。</dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">客服</dt>
                <dd className="mt-1 text-sm">本店员工账号登录后台，负责派单、咨询与获授权审核。</dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">陪玩人员</dt>
                <dd className="mt-1 text-sm">使用本店陪玩入口，处理本人接单、履约、报单与收益。</dd>
              </div>
              <div>
                <dt className="text-xs text-muted-foreground">消费老板</dt>
                <dd className="mt-1 text-sm">使用本店老板端 H5 微信登录，查看本人订单与权益。</dd>
              </div>
            </dl>
            <p className="mt-3 border-t pt-3 text-xs leading-5 text-muted-foreground">
              平台人员通过独立平台身份进入统一运营中心。店内管理员与平台管理员的授权分别管理；更换店内身份需要重新登录。
            </p>
          </div>
        </div>
      </section>
    </div>
  )
}
