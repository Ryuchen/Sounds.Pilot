"""Store-local card tier configuration, without issuing or funding cards."""
from collections.abc import Mapping
from contextlib import contextmanager

from django.core.exceptions import PermissionDenied
from django.db import models, router, transaction as control_transaction
from rest_framework_simplejwt.tokens import AccessToken

from stores.context import current_database, current_store, store_context
from stores.db import transaction

from wallet.money import COIN_HUNDREDTHS, COIN_HUNDREDTHS_PER_FEN, coin_amount_limit
from wallet.store_card_terms import StoreCardOpeningTerms
from wallet.store_card_perk_models import normalize_promised_perks


REVIEW_REQUIRED_KEY = 'store_card_tier_review_required'
_TERM_FIELDS = ('name', 'opening_fen', 'minimum_renewal_fen', 'principal_ceiling_fen', 'price_rate',
                'eligible_service_ids')
_TIER_RESOURCE = 'store-card-tier'


class PrepaidCardProduct(models.Model):
    class Review(models.TextChoices):
        PENDING = 'PENDING', '待审核'
        APPROVED = 'APPROVED', '已通过'
        REJECTED = 'REJECTED', '未通过'
        EXEMPT = 'EXEMPT', '免审'

    name = models.CharField(max_length=80)
    version = models.PositiveIntegerField(default=1)
    opening_fen = models.PositiveBigIntegerField()
    minimum_renewal_fen = models.PositiveBigIntegerField()
    principal_ceiling_fen = models.PositiveBigIntegerField()
    price_rate = models.PositiveSmallIntegerField()
    eligible_service_ids = models.JSONField(default=list, blank=True)
    promised_perks = models.JSONField(default=list, blank=True)
    enabled = models.BooleanField(default=False)
    review = models.CharField(max_length=8, choices=Review.choices, default=Review.PENDING)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    version__gt=0, opening_fen__gt=0, minimum_renewal_fen__gt=0,
                    opening_fen__lte=models.F('principal_ceiling_fen'),
                    minimum_renewal_fen__lte=models.F('principal_ceiling_fen'),
                    principal_ceiling_fen__lte=coin_amount_limit(COIN_HUNDREDTHS) // COIN_HUNDREDTHS_PER_FEN,
                    price_rate__lte=100,
                ),
                name='store_card_product_terms_valid',
            ),
            models.CheckConstraint(
                condition=models.Q(review__in=['PENDING', 'APPROVED', 'REJECTED', 'EXEMPT'])
                & (models.Q(enabled=False) | models.Q(review__in=['APPROVED', 'EXEMPT'])),
                name='store_card_tier_review_allowed',
            ),
        ]

    def opening_terms(self, *, module_enabled):
        """Build a snapshot from the current available version and trusted module gate.

        Trusted request context selects the store, and the caller supplies the
        server-calculated entitlement. This method does not open a card.
        """
        store = current_store()
        if store is None or self._state.db != current_database():
            raise ValueError('店存卡档位不属于当前门店')
        if self._state.adding or module_enabled is not True:
            raise ValueError('店存卡档位未开放')
        tier = type(self).objects.filter(
            pk=self.pk, version=self.version, enabled=True, review=self.Review.APPROVED,
        ).first()
        if tier is None:
            raise ValueError('店存卡档位未开放')
        return StoreCardOpeningTerms(store.slug, tier.pk, tier.version, tier.price_rate, tier.eligible_service_ids)


def _lock_review_setting():
    from wallet.models import SystemConfig

    # Keep the existing per-store write mutex. Its stored value does not decide availability.
    SystemConfig.objects.bulk_create(
        [SystemConfig(key=REVIEW_REQUIRED_KEY, value='1', remark='本店店存卡档审核开关')],
        ignore_conflicts=True,
    )
    SystemConfig.objects.select_for_update().get(key=REVIEW_REQUIRED_KEY)


def _store_editor(account):
    from club_accounts.models import ClubAccount
    from console.permissions import get_account_permissions, is_console_account

    if (current_store() is None or not isinstance(account, ClubAccount) or account._state.adding
            or account._state.db != current_database()):
        raise PermissionDenied('需要本店字典编辑权限')
    actor = ClubAccount.objects.filter(pk=account.pk, business_cycle=account.business_cycle).first()
    if not is_console_account(actor) or 'dictionary:edit' not in get_account_permissions(actor):
        raise PermissionDenied('需要本店字典编辑权限')
    return actor


@contextmanager
def _platform_store(token, store_slug):
    from stores.dynamic_database import store_connection_ready
    from stores.models import Store
    from stores.platform_accounts import AccountChangeError, _locked_actor

    if not isinstance(token, AccessToken):
        raise AccountChangeError('需要已验证的平台登录', 401)
    if not isinstance(store_slug, str) or not store_slug:
        raise ValueError('请选择审核门店')
    with control_transaction.atomic(using='default'):
        actor = _locked_actor(token)
        store = Store.objects.select_for_update().filter(slug=store_slug).first()
        if store is not None and store.status == Store.Status.DISABLED:
            raise ValueError('门店已停用，不能修改店存卡档')
        if store is None or store.slug != store_slug or not store_connection_ready(store):
            raise ValueError('目标门店业务库未准备好')
        with store_context(store), transaction.atomic():
            yield actor


def _locked_tier(tier_id, expected_version, *, lock=True):
    if any(type(value) is not int or value <= 0 for value in (tier_id, expected_version)):
        raise ValueError('请选择有效的档位和版本')
    rows = PrepaidCardProduct.objects.filter(pk=tier_id)
    tier = (rows.select_for_update() if lock else rows).first()
    if tier is None or tier.version != expected_version:
        raise ValueError('卡档版本已变化，请重新读取')
    return tier


def _check_bound_tier(tier):
    if tier._state.adding or tier._state.db != current_database():
        raise ValueError('店存卡档位不属于当前门店')


def _tier_terms(tier):
    return {**{field: getattr(tier, field) for field in _TERM_FIELDS},
            'promised_perks': normalize_promised_perks(tier.promised_perks)}


def _tier_snapshot(tier):
    return {**_tier_terms(tier), 'version': tier.version, 'review': tier.review, 'enabled': tier.enabled}


def _audit(actor, resource, object_id, *, action, before, after, **evidence):
    from console.models import AdminAuditLog
    from stores.models import PlatformAccount

    platform = isinstance(actor, PlatformAccount)
    identity = ({'platform_account_id': str(actor.pk)} if platform else
                {'operator_business_cycle': actor.business_cycle})
    AdminAuditLog.objects.create(
        operator_account=None if platform else actor, operator_name=(actor.nickname or actor.username)[:150],
        method='SYSTEM', path='', resource=resource, object_id=str(object_id), status_code=200,
        request_body={'store_slug': current_store().slug, 'action': action, 'before': before, 'after': after,
                      **identity, **evidence},
    )


@transaction.atomic
def save_store_card_draft(account, *, configuration, product=None, expected_version=0):
    """Save new terms under the current store's dictionary permission."""
    _store_editor(account)
    keys = set(configuration) if isinstance(configuration, Mapping) else set()
    if (not isinstance(configuration, Mapping)
            or keys not in (set(_TERM_FIELDS), set(_TERM_FIELDS) | {'promised_perks'})
            or not isinstance(configuration['name'], str)
            or any(type(configuration[field]) is not int for field in _TERM_FIELDS[1:-1])
            or not isinstance(configuration['eligible_service_ids'], list)):
        raise ValueError('请填写有效的卡档配置')
    terms = {field: configuration[field] for field in _TERM_FIELDS}
    terms['name'] = terms['name'].strip()
    if any(type(value) is not int or value <= 0 for value in terms['eligible_service_ids']):
        raise ValueError('店存卡适用商品无效')
    terms['eligible_service_ids'] = sorted(set(terms['eligible_service_ids']))
    terms['promised_perks'] = normalize_promised_perks(
        configuration['promised_perks'] if 'promised_perks' in configuration
        else (product.promised_perks if product is not None else []))

    _lock_review_setting()
    before = None
    if product is None:
        if type(expected_version) is not int or expected_version != 0:
            raise ValueError('新卡档没有旧版本')
        tier = PrepaidCardProduct()
    else:
        _check_bound_tier(product)
        tier = _locked_tier(product.pk, expected_version)
    actor = _store_editor(account)
    if product is not None:
        if _tier_terms(tier) == terms:
            return tier
        before = _tier_snapshot(tier)
        tier.version += 1
    for field, value in terms.items():
        setattr(tier, field, value)
    tier.enabled = False
    tier.review = tier.Review.PENDING
    tier.full_clean()
    tier.save()
    _audit(actor, _TIER_RESOURCE, tier.pk, action='draft', before=before, after=_tier_snapshot(tier),
           review_required=True)
    return tier


def review_store_card_tier(token, *, store_slug, tier_id, expected_version, decision, reason):
    """Review one version using a token verified by PlatformAuthentication."""
    from console.models import AdminAuditLog

    review = PrepaidCardProduct.Review
    if (decision not in (review.APPROVED, review.REJECTED)
            or not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500):
        raise ValueError('请填写审核结论及依据')
    reason = reason.strip()
    with _platform_store(token, store_slug) as actor:
        _lock_review_setting()
        tier = _locked_tier(tier_id, expected_version)
        if tier.review != review.PENDING:
            if tier.review == decision and AdminAuditLog.objects.filter(
                resource=_TIER_RESOURCE, object_id=str(tier.pk), request_body__action='review',
                request_body__after__version=tier.version, request_body__after__review=decision,
                request_body__platform_account_id=str(actor.pk), request_body__store_slug=store_slug,
                request_body__reason=reason,
            ).exists():
                return tier
            raise ValueError('该卡档版本已审核或不在审核范围')
        before = _tier_snapshot(tier)
        tier.review = decision
        tier.enabled = False
        tier.save(update_fields=['review', 'enabled'])
        _audit(actor, _TIER_RESOURCE, tier.pk, action='review', before=before, after=_tier_snapshot(tier), reason=reason)
        return tier


@transaction.atomic
def set_store_card_tier_enabled(account, product, *, expected_version, enabled):
    _store_editor(account)
    _check_bound_tier(product)
    if type(enabled) is not bool:
        raise ValueError('请选择是否启用卡档')
    _lock_review_setting()
    tier = _locked_tier(product.pk, expected_version)
    actor = _store_editor(account)
    if enabled and tier.review != tier.Review.APPROVED:
        raise ValueError('该卡档版本须通过审核后才能启用')
    if enabled != tier.enabled:
        before = _tier_snapshot(tier)
        tier.enabled = enabled
        tier.save(update_fields=['enabled'])
        _audit(actor, _TIER_RESOURCE, tier.pk, action='availability', before=before, after=_tier_snapshot(tier))
    return tier


def set_store_card_review_required(token, *, store_slug, required):
    """Reject previous toggle actions in the forced-review release."""
    if type(required) is not bool:
        raise ValueError('请选择本店是否需要卡档审核')
    with _platform_store(token, store_slug):
        raise ValueError('审核开关暂未开放')


class BossCard(models.Model):
    """A buyer's store-local restricted principal, separate from Wallet."""

    class Status(models.TextChoices):
        ACTIVE = 'ACTIVE', '已激活'
        FROZEN = 'FROZEN', '已冻结'
        CLOSED = 'CLOSED', '已退卡'

    boss = models.ForeignKey(
        'club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='store_cards',
        limit_choices_to={'account_type': 'BOSS'},
    )
    product = models.ForeignKey(PrepaidCardProduct, on_delete=models.PROTECT, related_name='cards')
    status = models.CharField(max_length=8, choices=Status.choices)
    principal_hundredths = models.PositiveBigIntegerField(default=0)
    opening_version = models.PositiveIntegerField()
    opening_price_rate = models.PositiveSmallIntegerField()
    opening_service_ids = models.JSONField(default=list, blank=True)
    opening_perks = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    opening_version__gt=0, opening_price_rate__lte=100,
                    principal_hundredths__lte=coin_amount_limit(COIN_HUNDREDTHS),
                    status__in=['ACTIVE', 'FROZEN', 'CLOSED'],
                ),
                name='boss_card_terms_valid',
            ),
            models.CheckConstraint(
                condition=~models.Q(status='CLOSED') | models.Q(principal_hundredths=0),
                name='boss_card_closed_principal_zero',
            ),
        ]

    def opening_terms(self):
        """Read the recorded terms, never the current product configuration."""
        store = current_store()
        if store is None or self._state.db != router.db_for_read(type(self)):
            raise ValueError('店存卡不属于当前门店')
        return StoreCardOpeningTerms(
            store.slug, self.product_id, self.opening_version, self.opening_price_rate, self.opening_service_ids,
        )


class StoreCardReceipt(models.Model):
    """Store-local evidence link, not a balance posting or payment verifier."""

    class Kind(models.TextChoices):
        OPENING = 'OPENING', '开卡'
        RENEWAL = 'RENEWAL', '续充'

    card = models.ForeignKey(BossCard, on_delete=models.PROTECT, related_name='receipts')
    kind = models.CharField(max_length=8, choices=Kind.choices)
    paid_fen = models.PositiveBigIntegerField()
    trade_no = models.CharField(max_length=64)
    receipt_key = models.CharField(max_length=64, unique=True, editable=False)
    operator = models.ForeignKey(
        'club_accounts.ClubAccount', on_delete=models.PROTECT, related_name='+',
        limit_choices_to={'account_type': 'STAFF'},
    )
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(paid_fen__gt=0,
                                   paid_fen__lte=coin_amount_limit(COIN_HUNDREDTHS) // COIN_HUNDREDTHS_PER_FEN,
                                   kind__in=['OPENING', 'RENEWAL'])
                & ~models.Q(trade_no='') & ~models.Q(receipt_key=''),
                name='store_card_receipt_terms_valid',
            ),
        ]


class StoreReceiptClaim(models.Model):
    """Exclusive use of one normalized cash reference in a store database."""

    class Purpose(models.TextChoices):
        WALLET = 'WALLET', '普通钱包'
        CARD = 'CARD', '店存卡'

    receipt_key = models.CharField(max_length=64, primary_key=True, editable=False)
    purpose = models.CharField(max_length=6, choices=Purpose.choices)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(receipt_key='') & models.Q(purpose__in=['WALLET', 'CARD']),
                name='store_receipt_claim_valid',
            ),
        ]
