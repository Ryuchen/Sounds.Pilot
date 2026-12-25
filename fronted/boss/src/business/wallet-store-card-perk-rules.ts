import type { StoreCardPerk } from "@pilot/shared"

export type ClaimQuantityResult = { ok: true; value: number } | { ok: false; message: string }

export function canClaimStoreCardPerkItem(perk: StoreCardPerk): boolean {
  return perk.status === "AVAILABLE" && perk.claimed_quantity < perk.total_quantity
}

export function remainingClaimableQuantity(perk: StoreCardPerk): number {
  return Math.max(0, perk.total_quantity - perk.claimed_quantity)
}

export function parseStoreCardClaimQuantity(raw: string, perk: StoreCardPerk): ClaimQuantityResult {
  const remaining = remainingClaimableQuantity(perk)
  const text = raw.trim()
  if (!/^\d+$/.test(text)) return { ok: false, message: "申请份数须为正整数" }
  const value = Number(text)
  if (!Number.isSafeInteger(value) || value < 1 || value > remaining) {
    return { ok: false, message: `申请份数须在 1 至 ${remaining} 份之间` }
  }
  return { ok: true, value }
}

export function storeCardClaimSignature(cardId: number, perkId: number, quantity: number): string {
  return `${cardId}:${perkId}:${quantity}`
}
