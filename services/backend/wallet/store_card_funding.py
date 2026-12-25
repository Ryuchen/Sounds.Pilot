"""Post independently verified cash to one store card's restricted principal."""
from django.core.exceptions import ValidationError
from django.db import models

from stores.context import current_store
from wallet.money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_FEN, coin_amount_limit
from wallet.store_card_bank import require_no_bank_reversal_on_card, require_verified_bank_source
from wallet.store_card_issuance import (
    _locked_card_purchase, _purchase_license, _require_high_amount_permit, _require_unposted_receipt,
)
from wallet.store_card_models import BossCard, StoreCardReceipt, StoreReceiptClaim
from wallet.store_card_terms import renewed_store_card_principal


_SCOPE = 'store-card.credit'


class StoreCardCreditQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ValidationError('店存卡入账流水不可修改')

    def delete(self):
        raise ValidationError('店存卡入账流水不可删除')


class StoreCardCredit(models.Model):
    """One committed principal credit and the independent evidence behind it."""

    objects = models.Manager.from_queryset(StoreCardCreditQuerySet)()
    receipt = models.OneToOneField(StoreCardReceipt, on_delete=models.PROTECT, related_name='credit')
    cash_proof = models.OneToOneField('wallet.StoreCardCashProof', on_delete=models.PROTECT, related_name='credit')
    request = models.OneToOneField('wallet.IdempotencyKey', on_delete=models.PROTECT, related_name='store_card_credit')
    cash_proof_version = models.PositiveIntegerField()
    source_ref = models.CharField(max_length=128)
    operator_cycle = models.PositiveIntegerField()
    license_id = models.UUIDField()
    policy_version = models.PositiveIntegerField()
    permit_ref = models.CharField(max_length=128, blank=True)
    principal_before_hundredths = models.PositiveBigIntegerField()
    credited_hundredths = models.PositiveBigIntegerField()
    principal_after_hundredths = models.PositiveBigIntegerField()

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(cash_proof_version__gt=0, operator_cycle__gt=0, policy_version__gt=0)
                & ~models.Q(source_ref=''), name='store_card_credit_provenance_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(
                    credited_hundredths__gt=0,
                    principal_after_hundredths__lte=coin_amount_limit(COIN_HUNDREDTHS),
                    principal_after_hundredths=models.F('principal_before_hundredths') + models.F('credited_hundredths'),
                ),
                name='store_card_credit_principal_valid',
            ),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('店存卡入账流水不可修改')
        kwargs['force_insert'] = True
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('店存卡入账流水不可删除')


def _matches_original_credit(credit, proof, *, historical=False):
    receipt = credit.receipt
    card = receipt.card
    if proof.card_id is None:
        card_matches = card.opening_version == proof.product_version and credit.principal_before_hundredths == 0
    else:
        card_matches = card.pk == proof.card_id
    original_version = proof.version
    if historical and proof.status == proof.Status.REVERSED:
        original_version -= 1
    return (
        credit.cash_proof_id == proof.pk and credit.cash_proof_version == original_version
        and credit.source_ref == proof.source_ref
        and (receipt.receipt_key, receipt.trade_no, receipt.paid_fen, receipt.kind)
        == (proof.receipt_key, proof.trade_no, proof.paid_fen, proof.kind)
        and (card.boss_id, card.product_id) == (proof.boss_id, proof.product_id)
        and card_matches
        and credit.credited_hundredths == proof.paid_fen * COIN_HUNDREDTHS_PER_FEN
        and credit.principal_after_hundredths == credit.principal_before_hundredths + credit.credited_hundredths
        and StoreReceiptClaim.objects.filter(receipt_key=proof.receipt_key, purpose=StoreReceiptClaim.Purpose.CARD).exists()
    )


def _previous_credit(account, request, request_id, fingerprint, proof, policy_version):
    if request is None:
        return None
    if (request.scope, request.request_id, request.request_fingerprint) != (_SCOPE, request_id, fingerprint):
        raise ValueError('请求编号已用于其他操作或店存卡实收内容不同')
    credit = StoreCardCredit.objects.select_related('receipt__card').filter(request=request).first()
    if (credit is None or request.response != {'credit_id': credit.pk}
            or credit.receipt.operator_id != account.pk or credit.operator_cycle != account.business_cycle
            or credit.policy_version != policy_version or not _matches_original_credit(credit, proof, historical=True)):
        raise ValueError('原店存卡入账结果缺少可核对的回执')
    if proof.kind == StoreCardReceipt.Kind.OPENING and StoreCardReceipt.objects.filter(
        card_id=credit.receipt.card_id, kind=StoreCardReceipt.Kind.OPENING,
    ).exclude(pk=credit.receipt_id).exists():
        raise ValueError('原开卡入账卡号待核对')
    return credit


def require_locked_card_opening_credit(card, *, boss_cycle, lock=True, historical=False):
    from wallet.store_card_cash_proof import StoreCardCashProof

    openings = list(StoreCardCredit.objects.filter(receipt__card=card, receipt__kind=StoreCardReceipt.Kind.OPENING)
                    .select_related('receipt__card')[:2])
    if len(openings) != 1:
        raise ValueError('原开卡入账依据待核对')
    original = openings[0]
    proofs = StoreCardCashProof.objects
    opening_proof = (proofs.select_for_update() if lock else proofs).get(pk=original.cash_proof_id)
    verified = opening_proof.status == StoreCardCashProof.Status.VERIFIED
    reversed_after_credit = historical and opening_proof.status == StoreCardCashProof.Status.REVERSED
    if (not (verified or reversed_after_credit) or opening_proof.card_id is not None
            or (opening_proof.store_slug, opening_proof.boss_cycle) != (current_store().slug, boss_cycle)
            or not _matches_original_credit(original, opening_proof, historical=historical)):
        raise ValueError('原开卡入账依据或老板在店周期待核对')
    require_verified_bank_source(opening_proof, lock=lock, historical=historical)
    return original


def _lock_renewal_card(card_id, proof, *, new_credit):
    cards = BossCard.objects.filter(
        pk=card_id, boss_id=proof.boss_id, product_id=proof.product_id, status=BossCard.Status.ACTIVE,
    )
    card = (cards.select_for_update() if new_credit else cards).first()
    if card is None:
        raise ValueError('只可为本店同一老板的原档正常卡续充')
    if new_credit:
        require_no_bank_reversal_on_card(card.pk)
    require_locked_card_opening_credit(card, boss_cycle=proof.boss_cycle, lock=new_credit, historical=not new_credit)
    return card


def _write_credit(account, request_id, fingerprint, *, tier, card, proof, before, after, license_id, policy, permit):
    from wallet.models import IdempotencyKey
    from wallet.services import claim_fund_write
    from wallet.store_card_receipts import claim_store_receipt

    allowed, reason = claim_fund_write(account=account, request_id=request_id, scope=_SCOPE)
    if not allowed:
        raise ValueError(reason)
    if not claim_store_receipt(proof.trade_no, purpose=StoreReceiptClaim.Purpose.CARD):
        raise ValueError('原收款流水已登记，请核对原回执')
    request = IdempotencyKey.objects.get(account=account, request_id=request_id, scope=_SCOPE)
    opening = card is None
    if opening:
        from wallet.store_card_perk_models import normalize_promised_perks
        terms = tier.opening_terms(module_enabled=True)
        card = BossCard.objects.create(
            boss_id=proof.boss_id, product=tier, status=BossCard.Status.ACTIVE, principal_hundredths=after,
            opening_version=terms.tier_version, opening_price_rate=terms.price_rate,
            opening_service_ids=sorted(terms.eligible_service_ids),
            opening_perks=normalize_promised_perks(tier.promised_perks),
        )
    else:
        card.principal_hundredths = after
        card.save(update_fields=['principal_hundredths'])
    receipt = StoreCardReceipt.objects.create(
        card=card, kind=proof.kind, paid_fen=proof.paid_fen, trade_no=proof.trade_no,
        receipt_key=proof.receipt_key, operator=account,
    )
    credit = StoreCardCredit.objects.create(
        receipt=receipt, cash_proof=proof, request=request, cash_proof_version=proof.version,
        source_ref=proof.source_ref, operator_cycle=account.business_cycle, license_id=license_id,
        policy_version=policy.version, permit_ref=permit.permit_ref if permit is not None else '',
        principal_before_hundredths=before, credited_hundredths=proof.paid_fen * COIN_HUNDREDTHS_PER_FEN,
        principal_after_hundredths=after,
    )
    request.request_fingerprint = fingerprint
    request.response = {'credit_id': credit.pk}
    request.save(update_fields=['request_fingerprint', 'response'])
    if opening:
        from django.utils import timezone
        from wallet.store_card_perks import create_opening_perks_for_card
        create_opening_perks_for_card(card, now=timezone.now(), operator_id=account.pk,
                                     operator_cycle=account.business_cycle)
    return credit


def credit_store_card_cash(account, *, boss, product, product_version, policy_version, trade_no, receipt_version,
                           client_request_id, card=None):
    """Internal cashier operation. An existing card selects renewal; otherwise open.

    Call outside an existing transaction. Posting always reads the independently
    registered and verified bank entry and the original purchase order.
    """
    from wallet.receipts import fingerprint_for
    from wallet.services import DERIVED_KEY_PREFIX, normalize_request_id

    if not isinstance(client_request_id, str):
        raise ValueError('资金请求编号无效')
    request_id = normalize_request_id(client_request_id)
    if not request_id or request_id != client_request_id.strip() or request_id.startswith(DERIVED_KEY_PREFIX):
        raise ValueError('资金请求编号无效')
    with _locked_card_purchase(account, boss=boss, product=product, product_version=product_version,
                               policy_version=policy_version, trade_no=trade_no, receipt_version=receipt_version,
                               card=card, posting_request_id=request_id) as (store, tier, policy, proof, request_key):
        fingerprint = fingerprint_for(_SCOPE, {
            'store': store.slug, 'operator_cycle': account.business_cycle, 'proof': proof.pk,
            'proof_version': receipt_version, 'source': proof.source_ref, 'receipt_key': proof.receipt_key,
            'bank_entry': proof.bank_entry_id, 'purchase_order': proof.purchase_order_id,
            'kind': proof.kind, 'card': proof.card_id, 'boss': proof.boss_id, 'boss_cycle': proof.boss_cycle,
            'product': tier.pk, 'product_version': tier.version, 'policy_version': policy.version, 'paid_fen': proof.paid_fen,
        })
        previous = _previous_credit(account, request_key, request_id, fingerprint, proof, policy_version)
        require_verified_bank_source(proof, posting_actor=account, lock=previous is None, historical=previous is not None)
        if previous is None:
            _require_unposted_receipt(proof)
        if card is None:
            before, after = 0, proof.paid_fen * COIN_HUNDREDTHS_PER_FEN
        else:
            card = _lock_renewal_card(card.pk, proof, new_credit=previous is None)
            before = previous.principal_before_hundredths if previous else card.principal_hundredths
            after = renewed_store_card_principal(
                card_tier_id=card.product_id, current_tier_id=tier.pk, principal_hundredths=before,
                paid_fen=proof.paid_fen, minimum_fen=tier.minimum_renewal_fen, ceiling_fen=tier.principal_ceiling_fen,
            )
        license_id = _purchase_license()
        permit = _require_high_amount_permit(store, policy, after)
        if previous is not None:
            return previous
        return _write_credit(account, request_id, fingerprint, tier=tier, card=card, proof=proof, before=before,
                             after=after, license_id=license_id, policy=policy, permit=permit)
