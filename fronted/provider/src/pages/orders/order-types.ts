import type { CoinUnitsPerCoin } from "@pilot/shared"

export type Application = {
  id: number
  team_size?: number
  order_id?: number
  order_no?: string
  service_name?: string
  created_at?: string
  registration_ended?: boolean
  status: string
  ready: boolean
  is_partner: boolean
  partner_confirmed: boolean
  my_recording_submitted?: boolean
  my_recording_unavailable?: boolean
  members: ({ id: number; nickname: string; level: string } | string)[]
}

export type Refund = {
  amount: number
  coin_units_per_coin?: CoinUnitsPerCoin
  income_coin_units_per_coin?: CoinUnitsPerCoin
  remaining_amount?: number | null
  negotiated_provider_burden?: number | null
  negotiated_provider_retained?: number | null
  recovered_amount?: number | null
  wallet_deduction?: number | null
  deposit_deduction?: number | null
  net_income?: number | null
  referral_recovered_amount?: number | null
  referral_net_income?: number | null
  remaining_frozen_amount?: number | null
  income_breakdown_unavailable?: boolean
  records?: { id: number; rounding_to_store_amount?: number }[]
}

export type SegmentSubmission = {
  version: number
  status: string
  submitted_at: string
  review_remark?: string
  freeze_until?: string | null
  entry_image_url?: string
  completion_image_url?: string
  result_images: { id: number; url: string }[]
}

export type SegmentReport = {
  status: string
  version: number
  submission?: SegmentSubmission | null
  history: SegmentSubmission[]
  draft_images: { id: number; url: string }[]
}

export type ParticipationSegment = {
  id: number
  accepted_at: string
  started_at: string | null
  released_at: string | null
  is_service_transfer: boolean
  entry_image_url?: string
  completion_image_url?: string
  completion_image_version?: string
  can_upload_completion?: boolean
  segment_report_available?: boolean
  segment_report?: SegmentReport | null
}

export type Order = {
  id: number
  order_no: string
  entity_no?: string
  status: string
  escort_mode?: string
  early_completion_hours?: unknown
  amount: number
  order_source?: string
  payment_status?: string
  auto_cancel_at?: string | null
  pending_deadline_expired?: boolean
  cancel_reason?: string
  aftersale_status?: string
  completion_block_reason?: string
  refund_summary?: Refund | null
  settlement_status?: string
  settled_at?: string | null
  fulfillment?: string
  gameplay_snapshot?: { rules?: string }
  reservation_origin?: {
    id: number
    start_time: string
    end_time: string
    can_open: boolean
  }
  my_assignment_released?: boolean | null
  my_assignment_departure?: string
  my_assignment_settled?: boolean
  my_participation_segments?: ParticipationSegment[]
  my_pending_work_stint?: { id: number } | null
  team_progress?: {
    stage: string
    submitted_count: number
    total_count: number
    members: { id: number; nickname: string; submitted: boolean }[]
  }
  participants?: { id: number; nickname: string }[]
  service_name_snapshot?: string
  service?: { name: string; game_category_name?: string }
  expected_income: number | null
  customer?: { nickname: string }
  remark?: string
  game_rounds: number
  quantity_unit?: string
  game_region?: string
  game_nickname?: string
  game_uid?: string
  allowed_actions?: string[]
  can_operate?: boolean
  can_reject?: boolean
  requires_boss_selection?: boolean
  audition_recordings_required?: boolean
  required_team_size?: number
  can_team_apply?: boolean
  dispatch_route?: string
  my_applications?: Application[]
  report_entry?: { available: boolean; reason: string }
  request_replayed?: boolean
  is_gift_snapshot?: boolean
  source_order?: unknown
  created_at?: string
  grabbed_at?: string | null
  in_service_at?: string | null
  completed_at?: string | null
  room_required_snapshot?: boolean | null
  cancelled_at?: string | null
  refunded_at?: string | null
  report_ready_at?: string | null
  consumption_ready_at?: string | null
  consumption_confirmed_at?: string | null
}

export type Stats = {
  escort_status: string
  rating_avg: number
  rating_count: number
  today_orders: number
  serving: number
  completion_rate: number
  total_income: number | null
  coin_units_per_coin?: CoinUnitsPerCoin
  active_orders: number
  max_concurrent_orders: number
}

export type OrderPage = {
  list: Order[]
  total: number
  page: number
  page_size: number
}

export type TeammateOption = {
  id: number
  nickname: string
  level: string
}

export type OrderActionKind =
  | "grab"
  | "start"
  | "transfer_start"
  | "complete"
  | "confirm_team"
  | "withdraw"

export type OrderActionState = {
  kind: OrderActionKind
  order: Order
  application?: Application
  requestId: string
  returnToDetail?: boolean
}

export type OrderActionRecovery = {
  message: string
  kind: "business" | "unknown"
  canSubmit: boolean
  canRead: boolean
  retryLabel: string
}

export type EarlyCompletionRoundsConfirmation = {
  id: number
  account_id?: number
  business_cycle?: number
  completed_rounds: number
  confirmed_at: string
}

export type EarlyCompletionRoundsState = {
  order_id: number
  state: string
  purchased_rounds: number
  agreed_rounds: number | null
  boss_confirmation: EarlyCompletionRoundsConfirmation | null
  provider_confirmation: EarlyCompletionRoundsConfirmation | null
}

export type ApplicationDetail = {
  order: {
    audition_recordings_required?: boolean
    order_no: string
    entity_no?: string
    service_name_snapshot?: string
    service?: { name: string }
    status: string
    reservation_origin?: { start_time: string; end_time: string }
  }
  application: Application
  can_confirm: boolean
  closed_reason?: string
  confirm_reason: string
  selectable?: boolean
  selection_reason?: string
}

export type Reservation = {
  id: number
  reservation_no: string
  status: string
  start_time: string
  end_time: string
  duration_minutes: number
  game_rounds: number
  game_region: string
  game_nickname: string
  game_uid: string
  remark: string
  cancel_reason: string
  reject_reason: string
  customer: { name: string }
  service: { name: string }
  order: number | null
  order_no: string
  allowed_actions: string[]
}

export type ReservationCursor = {
  start_time: string
  id: number
}
