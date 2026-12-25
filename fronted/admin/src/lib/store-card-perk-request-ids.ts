/** 承诺权益核销/顺延的请求号存储：刷新页面后同一操作仍复用原 client_request_id。 */

export type PerkRequestIdStorage = {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
}

export function perkRequestIdsStorageKey(storeSlug: string, owner: string | number): string {
  return `pilot:store:${storeSlug}:pilot:fronted:admin:store-card-perk-request-ids:v1:${owner}`
}

/** 读取映射；存储不可用或内容非法时返回空 Map，不抛错。 */
export function readPerkRequestIds(
  storage: PerkRequestIdStorage | null | undefined,
  key: string,
): Map<string, string> {
  const ids = new Map<string, string>()
  if (!storage) return ids
  try {
    const raw = storage.getItem(key)
    if (!raw) return ids
    const parsed: unknown = JSON.parse(raw)
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return ids
    for (const [name, value] of Object.entries(parsed)) {
      if (typeof value === "string" && value) ids.set(name, value)
    }
  } catch {
    return new Map()
  }
  return ids
}

/** 写回映射；写入失败只降级为内存行为，不阻塞主流程。 */
export function writePerkRequestIds(
  storage: PerkRequestIdStorage | null | undefined,
  key: string,
  ids: ReadonlyMap<string, string>,
): void {
  if (!storage) return
  try {
    storage.setItem(key, JSON.stringify(Object.fromEntries(ids)))
  } catch {
    // 隐私模式或配额已满时保持内存行为。
  }
}
