import { request } from "./request"

export type FeedReceipt = {
  status?: string
  decision_id?: number
  approval_id?: number | null
  publication_id?: number
  draft_version?: number
  published_version?: number
  rule_version?: number
  rule_set_sha256?: string
  compliance_receipt_id?: number
  content_sha256?: string
  reason?: string
}

export type FeedRow = {
  id: number
  text?: string
  content?: string
  review_id?: number
  publication_id?: number
  draft_version?: number
  published_version?: number
  status?: string
  approval_id?: number | null
  moderation?: FeedReceipt
  approval?: FeedReceipt | null
  publication?: { id: number; approval_id: number; status: "PUBLISHED" | "TAKEN_DOWN"; approval: FeedReceipt | null } | null
}

export type FeedGrant = {
  account_id: number
  account_no: string
  version: number
  is_active: boolean
}

export function readProviderFeed<T>(path: string, signal?: AbortSignal, beforeId?: number) {
  return request<T>({
    url: `/provider-feed/${path}/`,
    signal,
    params: beforeId === undefined ? undefined : { before_id: beforeId },
  }).then(response => response.data)
}

export function writeProviderFeed<T>(path: string, data: Record<string, string | number>) {
  return request<T>({ url: `/provider-feed/${path}/`, method: "POST", data }).then(response => response.data)
}
