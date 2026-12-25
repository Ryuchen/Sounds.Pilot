"""Read restricted card principal and its original evidence for closure preflight."""

from django.db.models import Exists, OuterRef, Prefetch

from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_FEN
from wallet.store_card_bank import StoreCardBankEntry, _purchase_facts
from wallet.store_card_cash_proof import StoreCardCashProof, _same_facts
from wallet.store_card_models import BossCard, StoreCardReceipt, StoreReceiptClaim
from wallet.store_card_refund_models import StoreCardRefundCase, verify_refund_case_evidence


def _matches_posted_receipt(card, receipt, credit, slug):
    proof = credit.cash_proof
    entry, order = proof.bank_entry, proof.purchase_order
    if not receipt.has_card_claim or entry is None or order is None:
        return False
    if receipt.kind == StoreCardReceipt.Kind.OPENING:
        card_matches = (proof.card_id is None and proof.product_version == card.opening_version
                        and credit.principal_before_hundredths == 0)
    else:
        card_matches = proof.card_id == card.pk
    # Full reversal advances the live proof version while preserving the original verified credit.
    return (
        card_matches and (proof.boss_id, proof.product_id) == (card.boss_id, card.product_id)
        and credit.cash_proof_version == 2 and proof.verified_at is not None
        and proof.status in (StoreCardCashProof.Status.VERIFIED, StoreCardCashProof.Status.REVERSED)
        and (receipt.operator_id, credit.operator_cycle) == (proof.verified_by_id, proof.verified_cycle)
        and entry.store_slug == order.store_slug == slug
        and entry.settlement == StoreCardBankEntry.Settlement.RECEIVED and entry.currency == 'CNY'
        and (order.order_no, order.expected_fen) == (entry.purchase_reference, entry.paid_fen)
        and _same_facts(proof, _purchase_facts(entry, order))
        and receipt.receipt_key == proof.receipt_key == entry.receipt_key
        and (receipt.trade_no, receipt.paid_fen, receipt.kind) == (proof.trade_no, proof.paid_fen, proof.kind)
        and credit.source_ref == proof.source_ref == entry.source_ref
        and (proof.content_sha256, proof.proof_image.name, proof.registered_by_id, proof.registered_cycle)
        == (entry.content_sha256, entry.proof_image.name, entry.recorded_by_id, entry.recorded_cycle)
        and credit.credited_hundredths == proof.paid_fen * COIN_HUNDREDTHS_PER_FEN
    )


def _card_facts(card, slug, refund_case=None, refund_invalid=False):
    receipts = card.receipts.all()
    credits = []
    for receipt in receipts:
        credit = getattr(receipt, 'credit', None)
        if credit is not None and _matches_posted_receipt(card, receipt, credit, slug):
            credits.append(credit)
    openings = [credit for credit in credits if credit.receipt.kind == StoreCardReceipt.Kind.OPENING]
    opening = openings[0] if len(openings) == 1 else None
    confirmed = []
    reversal_review = False
    for credit in credits:
        proof = credit.cash_proof
        if opening is not None and proof.boss_cycle != opening.cash_proof.boss_cycle:
            continue
        reversals = proof.bank_entry.closure_reversals
        if reversals or proof.status == StoreCardCashProof.Status.REVERSED:
            reversal_review = True
        confirmed.append({
            'credit_id': credit.pk,
            'kind': proof.kind,
            'paid_fen': proof.paid_fen,
            'credited_hundredths': credit.credited_hundredths,
            'cash_proof_version': credit.cash_proof_version,
            'recorded_reversal_fen': sum(row.paid_fen for row in reversals),
            'checked_reversal_fen': sum(row.paid_fen for row in reversals if row.version == 2),
        })

    terms = card.opening_terms()
    paid = refund_case is not None and verify_refund_case_evidence(refund_case, card, slug)
    reasons = [] if paid else ['PC04']
    if opening is None or len(confirmed) != len(receipts):
        reasons.append('CARD_LEDGER_REVIEW')
    if reversal_review:
        reasons.append('CARD_BANK_REVERSAL_REVIEW')
    if refund_invalid:
        reasons.append('CARD_REFUND_REVIEW')
    return {
        'reference': f'store_card:{card.pk}',
        'card_status': card.status,
        'principal_hundredths': card.principal_hundredths,
        'opening_terms': {
            'tier_id': terms.tier_id, 'tier_version': terms.tier_version, 'price_rate': terms.price_rate,
            'eligible_service_ids': sorted(terms.eligible_service_ids), 'credit_id': opening.pk if opening else None,
        },
        'confirmed_credits': confirmed,
        'refund_status': 'PAID' if paid else 'REVIEW_REQUIRED',
        'fee_fen': refund_case.fee_fen if paid else None,
        'refund_fen': refund_case.refund_fen if paid else None,
        'review_reasons': reasons,
    }


def read_closure_store_card_facts():
    """Project only the caller's authorized store context, allowing database errors to propagate."""
    store = current_store()
    if store is None:
        raise ValueError('读取闭店店存卡前须确定门店')
    claim = StoreReceiptClaim.objects.filter(receipt_key=OuterRef('receipt_key'), purpose=StoreReceiptClaim.Purpose.CARD)
    reversals = StoreCardBankEntry.objects.filter(
        store_slug=store.slug, settlement=StoreCardBankEntry.Settlement.REVERSED,
    ).only('reverses_id', 'paid_fen', 'version')
    receipts = StoreCardReceipt.objects.select_related(
        'credit__cash_proof__bank_entry', 'credit__cash_proof__purchase_order',
    ).annotate(has_card_claim=Exists(claim)).order_by('pk').prefetch_related(Prefetch(
        'credit__cash_proof__bank_entry__reversals', queryset=reversals, to_attr='closure_reversals',
    ))
    refund_cases = StoreCardRefundCase.objects.order_by('pk')
    cards = BossCard.objects.order_by('pk').prefetch_related(
        Prefetch('receipts', queryset=receipts),
        Prefetch('refund_cases', queryset=refund_cases, to_attr='closure_refund_cases'),
    )
    rows = []
    for card in cards:
        paid_cases = [case for case in card.closure_refund_cases if case.status == 'PAID']
        refund_case = paid_cases[-1] if paid_cases else None
        refund_invalid = bool(paid_cases) and not verify_refund_case_evidence(refund_case, card, store.slug)
        rows.append(_card_facts(card, store.slug, refund_case=refund_case, refund_invalid=refund_invalid))
    return {
        'store_slug': store.slug,
        'coin_units_per_coin': COIN_HUNDREDTHS,
        'cards': rows,
    }
