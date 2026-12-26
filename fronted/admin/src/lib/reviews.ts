import { ApiError, getSession, getStoreSlug } from "@pilot/shared"

export interface PendingReview {
  key: string
  description: string
  path: string
  startedAt: string
  requestId?: string
  originalPayload?: Record<string, unknown>
  storeSlug?: string
  unattributed?: true
}
const namespace = ":pilot:fronted:admin:review:"
const depositRefundPath = /^\/admin\/escorts\/(\d+)\/deposit-refund\/$/
const walletConfigPath = /^\/admin\/(?:config\/(?:checkin|deposit-rules|provider-pass|withdraw)|(?:achievements|checkin-gifts|club-rewards|coupons|recharge-packages|service-items|vip-tiers)(?:\/\d+)?|lotteries\/\d+\/configure)\/?$/
const active = new Set<string>()
const changed = () => window.dispatchEvent(new Event("pilot:admin-reviews"))
const ownerPrefix = (store: string, owner: string | number) => `pilot:store:${store}${namespace}${owner}:`
const acknowledgedKey = (store: string, owner: string | number, key: string) =>
  `pilot:store:${store}:pilot:fronted:admin:review-ack:${owner}:${key}`
function storageKey(key: string) {
  const user = getSession("admin").user
  if (!user) throw new Error("请先登录。")
  const store = getStoreSlug()
  const current = ownerPrefix(store, user.id) + key
  if (localStorage.getItem(current) !== null) return current
  return storedReviews(store, user.id).get(key)?.storage ?? current
}
export function storeReviewKey(path: string) {
  return `${getStoreSlug()}:${path}`
}
function storedReviews(store: string, owner: string | number) {
  const current = ownerPrefix(store, owner)
  const neutral = ownerPrefix("", owner)
  const ownerMarker = `${namespace}${owner}:`
  const matches = new Map<string, { storage: string; review: PendingReview }>()
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const storage = localStorage.key(i)
      if (!storage?.startsWith("pilot:store:") || !storage.includes(ownerMarker)) continue
      try {
        const review = JSON.parse(localStorage.getItem(storage) || "null") as PendingReview | null
        if (!review || typeof review.key !== "string" || !review.description || typeof review.startedAt !== "string" ||
            !storage.endsWith(ownerMarker + review.key) || (review.storeSlug && review.storeSlug !== store)) continue
        if (storage === current + review.key) matches.set(review.key, { storage, review })
        // Before login the old physical prefix could be empty. Only explicit attribution can restore its body.
        else if (review.storeSlug === store && review.key.startsWith(`${store}:`) && !matches.has(review.key))
          matches.set(review.key, { storage, review })
        else if (storage === neutral + review.key && !review.storeSlug && review.key.startsWith("/") &&
            !matches.has(review.key) && localStorage.getItem(acknowledgedKey(store, owner, review.key)) !== review.startedAt)
          matches.set(review.key, { storage, review: { key: review.key, startedAt: review.startedAt,
            description: "旧操作记录待核对", path: depositRefundPath.test(review.key) ? "/escorts" : "/", unattributed: true } })
      } catch {
        // 单条记录无法解析时，继续核对其他请求，保留原记录。
        continue
      }
    }
  } catch {
    // 浏览器可能在遍历期间限制存储访问，返回已读到的记录。
    return matches
  }
  return matches
}
export function pendingReviews(): PendingReview[] {
  const user = getSession("admin").user
  if (!user) return []
  return [...storedReviews(getStoreSlug(), user.id).values()].map(value => value.review)
    .sort((a, b) => b.startedAt.localeCompare(a.startedAt))
}
export function reviewActive(key: string) {
  try {
    return active.has(storageKey(key))
  } catch {
    return false
  }
}
export function clearReview(key: string, requestId?: string) {
  const storage = storageKey(key)
  const user = getSession("admin").user!
  if (getStoreSlug() && key.startsWith("/") && storage === ownerPrefix("", user.id) + key) return
  if (requestId !== undefined) {
    try {
      const current = JSON.parse(localStorage.getItem(storage) || "null")
      if (current?.requestId !== requestId) return
    } catch { return }
  }
  localStorage.removeItem(storage)
  changed()
}
export function acknowledgeReview(review: PendingReview, store: string, owner: string | number) {
  if (!store || getStoreSlug() !== store || getSession("admin").user?.id !== owner)
    throw new Error("登录门店或账号已变化，请重新核对。")
  if (!review.unattributed) {
    clearReview(review.key, review.requestId)
    return
  }
  const original = JSON.parse(localStorage.getItem(ownerPrefix("", owner) + review.key) || "null")
  if (!review.key.startsWith("/") || original?.key !== review.key || original.storeSlug || original.startedAt !== review.startedAt)
    throw new Error("旧操作记录已变化，请重新核对。")
  // Acknowledging this old snapshot can neither remove it for another store nor clear a new request.
  localStorage.setItem(acknowledgedKey(store, owner, review.key), original.startedAt)
  changed()
}
export function reviewDescriptor(
  path: string,
  method = "POST"
): { description: string; path: string } | null {
  if (/\/orders\/dispatch\/$/.test(path))
    return { description: "快捷派单扣款与创建订单", path: "/orders" }
  const order = path.match(
    /\/orders\/(\d+)\/(refund|negotiated-refund|subsidy-negotiation-confirm|transfer|assign|start|complete|cancel|enable-team-evidence)\/$/
  )
  if (order)
    return {
      description: `订单 #${order[1]} ${{ refund: "退款", "negotiated-refund": "协商核账退款", "subsidy-negotiation-confirm": "报酬协商终止", transfer: "转单与收益分配", assign: "指派陪玩", start: "开始服务", complete: "完成服务", cancel: "取消订单", "enable-team-evidence": "启用双方凭证" }[order[2] as "refund"] || "订单处理"}`,
      path: `/orders?detail=${order[1]}`,
    }
  const aftersale = path.match(/\/aftersales\/(\d+)\/refund\/$/)
  if (aftersale)
    return { description: `售后 #${aftersale[1]} 退款并结案`, path: "/orders" }
  const negotiation = path.match(/\/aftersales\/(\d+)\/negotiation-execution\/$/)
  if (negotiation)
    return { description: `售后 #${negotiation[1]} 协商退款`, path: "/orders" }
  const report = path.match(/\/reports\/(\d+)\/(approve|reject)\/$/)
  if (report)
    return {
      description: `报单 #${report[1]} ${report[2] === "approve" ? "审核通过" : "驳回"}`,
      path: `/reports?keyword=${report[1]}`,
    }
  const withdraw = path.match(
    /\/withdrawals\/(\d+)\/(claim|approve|reject|release-claim)\/$/
  )
  if (withdraw)
    return {
      description: `提现 #${withdraw[1]} 领取或审核处理`,
      path: `/withdrawals?keyword=${withdraw[1]}`,
    }
  const wallet = path.match(
    /\/wallets\/(?:(\d+)\/adjust|recharge|platform-topup)\/$/
  )
  if (wallet)
    return {
      description: wallet[1]
        ? `钱包 #${wallet[1]} 调账`
        : path.includes("platform-topup")
          ? "平台线下补入"
          : "客服充值入账",
      path: wallet[1]
        ? `/transactions?wallet_id=${wallet[1]}`
        : "/recharge-records",
    }
  const depositRefund = path.match(depositRefundPath)
  if (depositRefund)
    return { description: `陪玩 #${depositRefund[1]} 退还押金`, path: "/escorts" }
  if (/\/escorts\/\d+\/dispose\/$/.test(path))
    return { description: "陪玩奖惩或退押金", path: "/dispose-records" }
  if (/\/orders\/reservations\/\d+\/convert\/$/.test(path))
    return { description: "预约扣款并转为履约订单", path: "/reservations" }
  if (method === "POST" && /\/orders\/reservations\/$/.test(path))
    return { description: "代老板创建预约", path: "/reservations" }
  const binding = path.match(
    /\/audition-links\/(\d+)\/(bind-boss|bind-provider)\/$/
  )
  if (binding)
    return {
      description: `试音招募 #${binding[1]} ${binding[2] === "bind-boss" ? "老板" : "陪玩"}入口绑定`,
      path: "/audition-links",
    }
  const auditionReview = path.match(
    /\/audition-signups\/(\d+)\/(approve|reject)\/$/
  )
  if (auditionReview)
    return {
      description: `试音报名 #${auditionReview[1]} ${auditionReview[2] === "approve" ? "审核通过" : "驳回"}`,
      path: "/audition-signups",
    }
  const claim = path.match(
    /\/club-claims\/(\d+)\/(process|review-tag|suspend-tag)\/$/
  )
  if (claim)
    return {
      description: `权益 #${claim[1]} 交付或标签处理`,
      path: "/club-claims",
    }
  const registration = path.match(
    /\/provider-registrations\/(\d+)\/(approve|reject)\/$/
  )
  if (registration)
    return {
      description: `陪玩注册 #${registration[1]} ${registration[2] === "approve" ? "审核开通" : "退回补充"}`,
      path: "/provider-registrations",
    }
  const config = path.match(/\/config\/([^/]+)\/?$/)
  if (config && method === "PUT")
    return {
      description: `${({ commission: "默认抽成", withdraw: "提现规则", "deposit-rules": "押金规则", "provider-pass": "通行证", checkin: "签到规则", "order-timeout": "待接单时限", "payment-fee": "支付费率", "kook-dispatch": "群派单配置", "reservation-deadlines": "预约时限" } as Record<string, string>)[config[1] ?? ""] || "后台配置"}保存`,
      path:
        (
          {
            commission: "/reports",
            withdraw: "/withdrawals",
            "deposit-rules": "/deposit-rules",
            "provider-pass": "/provider-passes",
            checkin: "/checkin",
            "order-timeout": "/orders",
            "payment-fee": "/payment-fee",
            "kook-dispatch": "/kook-dispatch",
            "reservation-deadlines": "/dictionaries?section=checklist",
          } as Record<string, string>
        )[config[1] ?? ""] || "/dashboard",
    }
  const lotteryConfiguration = path.match(/\/lotteries\/(\d+)\/configure\/$/)
  if (lotteryConfiguration)
    return {
      description: `转盘活动 #${lotteryConfiguration[1]} 奖池配置`,
      path: "/lotteries",
    }
  const resources: Record<string, [string, string]> = {
    "service-items": ["服务套餐", "/service-items"],
    "game-categories": ["游戏类目", "/service-items"],
    "service-categories": ["服务分类", "/service-items"],
    gameplays: ["玩法", "/gameplays"],
    "boss-types": ["老板分级", "/boss-types"],
    "escort-levels": ["陪玩等级", "/escort-levels"],
    users: ["老板资料", "/users"],
    escorts: ["陪玩档案", "/escorts"],
    promotions: ["促销活动", "/promotions"],
    coupons: ["优惠券", "/coupons"],
    banners: ["轮播图", "/banners"],
    announcements: ["公告", "/announcements"],
    "support-cards": ["客服名片", "/support-cards"],
    achievements: ["成就规则", "/achievements"],
    "checkin-gifts": ["签到礼物", "/checkin"],
    admins: ["后台成员", "/admins"],
    roles: ["角色权限", "/roles"],
    "club-rewards": ["积分礼品", "/club-rewards"],
    "club-content": ["运营内容", "/club-content"],
    "recharge-packages": ["充值档位", "/recharge-packages"],
    "gift-benefits": ["赠礼附送权益", "/gift-benefits"],
    "broadcast-rules": ["播报规则", "/broadcast-rules"],
    broadcasts: ["播报展示", "/broadcasts"],
    "provider-namings": ["陪玩冠名", "/provider-namings"],
    "vip-tiers": ["VIP 权益", "/vip-tiers"],
    lotteries: ["转盘活动", "/lotteries"],
    "audition-links": ["试音招募", "/audition-links"],
    "external-points": ["外部积分登记", "/external-points"],
    "club-config": ["运营设置", "/member-settings"],
    "dictionary-items": ["业务字典", "/dictionaries"],
  }
  const resource = path.match(/^\/admin\/([a-z-]+)\/(\d+\/)?$/)
  const resourceEntry = resource?.[1] ? resources[resource[1]] : undefined
  if (resource && resourceEntry) {
    const [name, url] = resourceEntry
    return {
      description: `${name}${resource[2] ? ` #${resource[2].slice(0, -1)}` : ""} ${method === "DELETE" ? "删除" : method === "POST" ? "创建" : "保存"}`,
      path: url,
    }
  }
  return null
}
export function refundPlanChanged(path: string, cause: unknown) {
  return /^\/admin\/(orders|aftersales)\/\d+\/refund\/$/.test(path) &&
    cause instanceof ApiError && cause.status === 409 && cause.errorCode === "REFUND_PLAN_CHANGED"
}

export async function trackReview<T>(
  key: string,
  descriptor: { description: string; path: string },
  requestId: string | undefined,
  run: () => Promise<T>,
  recovery?: { originalPayload: Record<string, unknown>; resume: boolean; blockLegacy?: boolean }
): Promise<T> {
  const storeSlug = recovery ? getStoreSlug() : undefined
  const reviewKey = recovery ? storeReviewKey(key) : key
  const storage = storageKey(reviewKey)
  const current = localStorage.getItem(storage)
  const legacyStorage = recovery && !recovery.resume ? storageKey(key) : null
  const legacy = legacyStorage && localStorage.getItem(legacyStorage) !== null &&
    (recovery?.blockLegacy || legacyStorage === ownerPrefix("", getSession("admin").user!.id) + key)
  const original = current && recovery?.resume ? pendingReviews().find(review => review.key === reviewKey) : undefined
  const resume = !!original && !!requestId && original.requestId === requestId && !active.has(storage) &&
    JSON.stringify(original.originalPayload) === JSON.stringify(recovery?.originalPayload)
  if ((legacy && !recovery?.resume) || (current && !resume) || (recovery?.resume && !resume))
    throw new Error(
      "同一项操作有一笔结果待核对，请先使用页面上方的处理记录核对并解除限制。"
    )
  const saved = current ?? JSON.stringify({ key: reviewKey, ...descriptor, startedAt: new Date().toISOString(), requestId,
    originalPayload: recovery?.originalPayload, storeSlug } satisfies PendingReview)
  localStorage.setItem(storage, saved)
  function clearOwnReview() {
    if (localStorage.getItem(storage) === saved) localStorage.removeItem(storage)
  }
  active.add(storage)
  changed()
  try {
    const result = await run()
    clearOwnReview()
    return result
  } catch (cause) {
    if (!cause || typeof cause !== "object") throw cause
    const status = "status" in cause && typeof cause.status === "number" && cause.status >= 400
      ? cause.status : "code" in cause && typeof cause.code === "number" ? cause.code : 0
    const refusedConfig = cause instanceof ApiError && walletConfigPath.test(key) && (
      (status === 409 && ["WALLET_UNIT_CHANGED", "CONFIG_CHANGED", "WITHDRAW_CONFIG_CHANGED"].includes(cause.errorCode ?? "")) ||
      (status === 503 && cause.errorCode === "WALLET_BOOK_WRITE_PAUSED")
    )
    // 房间确认时限与预约时限配置的 409 均仅表示乐观锁版本不符，事务内未做任何写入，属于确定拒绝而非结果未知。
    const refusedOptimisticConfig = status === 409 && /^\/admin\/config\/(room-confirmation|reservation-deadlines)\/?$/.test(key)
    if (
      refundPlanChanged(key, cause) || !resume && (refusedConfig || refusedOptimisticConfig ||
        (Number.isInteger(status) && status >= 400 && status < 500 && ![408, 409, 429].includes(status)))
    )
      clearOwnReview()
    throw cause
  } finally {
    active.delete(storage)
    changed()
  }
}
