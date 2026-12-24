export type Receipt = { id: number; external_reference: string; amount: number; received_at: string; evidence: string;
  registered_by: string; verified_by: string | null; verified_at: string | null;
  allocated_amount: number | null; unallocated_amount: number | null;
  allocated_coin_hundredths?: number | null; unallocated_coin_hundredths?: number | null }
export type Reconciliation = { slug: string; status: "OK" | "PENDING" | "REVIEW"; currency_name: string; read_at: string;
  claims: { claim_id: string; request_id: string; status: "RECORDED" | "PENDING" | "REVIEW" | "VOIDED"; receipt: Receipt | null; void_reason?: string }[];
  refunds: { refund_id: number; shortfall_amount: number; allocated_amount: number | null; remaining_amount: number | null;
    shortfall_coin_hundredths?: number | null; remaining_coin_hundredths?: number | null }[];
  operations: { operation_id: string; request_id: string; claim_id: string; kind: "VERIFY" | "ALLOCATE";
    status: "PENDING" | "COMPLETED" | "REJECTED" | "VOIDED"; created_at: string; actor_id: string;
    result: { refund_id?: number; amount?: number } | null; rejection_message: string | null }[];
  points_operations?: { operation_id: string; request_id: string; claim_id: string; actor_id: string; created_at: string;
    status: "PENDING" | "COMPLETED" | "REJECTED" | "VOIDED" | "REVIEW";
    result: { receipt_id?: number; allocation_id?: number; order_id?: number; amount?: number | null; coin_units_per_coin?: number | null } | null;
    rejection_message: string | null }[] }
