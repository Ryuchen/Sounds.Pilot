/**
 * 后台「切换门店」下拉的确认动作。
 *
 * 中立后台入口（isAdminEntry）下服务端禁用端内切店：POST /stores/switch/ 恒返回 409
 * 「切换门店员工身份请重新登录对应账号」。这里不再调用该接口，改为退出当前账号，
 * 让用户用目标门店授权的后台账号重新登录。
 */

export type AdminStoreSwitchTarget = { slug: string; name: string }

export type AdminStoreSwitchPlan =
  | { kind: "relogin"; storeSlug: string; storeName: string }
  | { kind: "switch"; storeSlug: string; storeName: string }

export type AdminStoreSwitchDeps = {
  clearSession: (role: "admin") => void
  navigate: (path: string, options?: { replace?: boolean }) => void
  switchStore: (slug: string) => void
}

export function planAdminStoreSwitch(
  adminEntry: boolean,
  target: AdminStoreSwitchTarget,
): AdminStoreSwitchPlan {
  return adminEntry
    ? { kind: "relogin", storeSlug: target.slug, storeName: target.name }
    : { kind: "switch", storeSlug: target.slug, storeName: target.name }
}

export function applyAdminStoreSwitch(plan: AdminStoreSwitchPlan, deps: AdminStoreSwitchDeps): void {
  if (plan.kind === "relogin") {
    deps.clearSession("admin")
    deps.navigate("/login", { replace: true })
    return
  }
  deps.switchStore(plan.storeSlug)
}

export function adminStoreSwitchDescription(
  adminEntry: boolean,
  targetName: string,
): string {
  return adminEntry
    ? `根据安全规则，后台切换门店需使用${targetName}授权的后台账号重新登录，不能在当前登录态直接切换。`
    : `切换后直接读取${targetName}数据，不会携带当前门店的草稿或未确认请求。平台授权会在服务端再次核验。`
}

export function adminStoreSwitchActionLabel(adminEntry: boolean): string {
  return adminEntry ? "退出当前账号去重新登录" : "确认切换"
}
