from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.db import close_old_connections, connection
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from console.models import AdminAuditLog
from engagement.models import MemberProfile, PointLedger
from orders.models import AfterSale, Order, OrderRefund, ServiceItem
from stores.closure_clock import CLOCK_SOURCE, ControlClockEvidence
from stores.context import store_context
from stores.models import PlatformAuditEvent
from stores.tests_foundation import admin
from wallet.closure_card_readiness import read_closure_store_card_facts
from wallet.models import (
    BossCard, IdempotencyKey, StoreCardOrderPayment, StoreCardRefundCase,
    StoreCardRefundEvent, Wallet,
)
from wallet.money import COIN_HUNDREDTHS
from wallet.store_card_refund_case import (
    CardRefundError, calculate_refund_amounts, prepare_card_refund,
)
from wallet.store_card_refund_models import verify_refund_case_evidence
from wallet.test_store_card_issuance import StoreCardIssuanceFixtures, store_card_test_settings


FUNDING = '/api/admin/store-card-funding/card-refunds/'
PROOF_SHA = 'b' * 64


@store_card_test_settings
class StoreCardRefundTestCase(StoreCardIssuanceFixtures, TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        super().setUp()
        self.set_feature_mode('FULL')
        self.configure(store=self.store, threshold=600_000)
        self.clock = patch('stores.closure.read_control_clock', side_effect=lambda: ControlClockEvidence(
            self.now, CLOCK_SOURCE, 'pc04-test-control:default',
        ))
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def closure_url(self, store=None, suffix=''):
        store = store or self.store
        return f'/api/admin/platform/store-management/{store.pk}/closure{suffix}'

    def platform_url(self, store=None, suffix=''):
        store = store or self.store
        return f'/api/admin/platform/store-management/{store.pk}/closure/card-returns{suffix}'

    def start_notice(self, store=None):
        response = self.platform_client().post(self.closure_url(store), {
            'reason_category': 'OPERATOR_REQUEST', 'reason': 'PC04 店存卡退卡测试闭店',
            'client_request_id': f'pc04-notice-{uuid4().hex[:12]}',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)

    def confirm_expiry(self, store=None):
        response = self.platform_client().get(self.closure_url(store))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['status'], 'SETTLEMENT_PENDING')

    def withdraw_notice(self, store=None):
        response = self.platform_client().post(self.closure_url(store, '/withdraw'), {
            'reason': '撤回闭店公示', 'client_request_id': f'pc04-withdraw-{uuid4().hex[:12]}',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)

    def open_card(self, *, renewal_fen=None):
        sale = self.seed_opening(self.store, bank=True)
        with store_context(self.store):
            credit = self.credit(sale, f'pc04-open-{uuid4().hex[:12]}')
            card = credit.receipt.card
            card.refresh_from_db()
            if renewal_fen is not None:
                renewal = self.seed_renewal(sale, card, f'PILOT-PC04-RENEW-{uuid4().hex[:8]}', renewal_fen)
                self.credit(renewal, f'pc04-renew-{uuid4().hex[:12]}')
                card.refresh_from_db()
        return sale, credit, card

    def prepare(self, card, *, request_id=None, expected=None, client=None, **extra):
        body = {
            'card_id': card.pk,
            'expected_principal_hundredths': card.principal_hundredths if expected is None else expected,
            'client_request_id': request_id or f'pc04-prepare-{uuid4().hex[:12]}',
        }
        body.update(extra)
        return (client or self.platform_client()).post(self.platform_url(suffix='/prepare'), body, format='json')

    def payment_body(self, case, *, request_id=None, amount_fen=None, reference='BANK-PC04-REF-0001',
                     proof=PROOF_SHA, occurred_at=None):
        return {
            'amount_fen': case.refund_fen if amount_fen is None else amount_fen,
            'external_reference': reference,
            'proof_sha256': proof,
            'occurred_at': (occurred_at or timezone.now()).isoformat(),
            'client_request_id': request_id or f'pc04-pay-{uuid4().hex[:12]}',
        }

    def pay(self, case, *, client=None, **overrides):
        return (client or self.platform_client()).post(
            self.platform_url(suffix=f'/{case.pk}/record-payment'), self.payment_body(case, **overrides), format='json',
        )

    def release(self, case, *, request_id=None, reason='核对未实际打款，解除冻结', client=None):
        return (client or self.platform_client()).post(
            self.platform_url(suffix=f'/{case.pk}/release'),
            {'reason': reason, 'client_request_id': request_id or f'pc04-release-{uuid4().hex[:12]}'},
            format='json',
        )

    def test_simplified_card_list_and_confirm_offline_idempotent(self):
        _sale, _credit, card = self.open_card()
        self.start_notice()
        listing = self.platform_client().get(self.closure_url(suffix='/cards'))
        self.assertEqual(listing.status_code, 200, listing.content)
        row = next(r for r in listing.data['data']['list'] if r['card_id'] == card.pk)
        self.assertEqual((row['status'], row['principal_hundredths']), ('READY_TO_REFUND', card.principal_hundredths))
        body = {
            'card_id': card.pk, 'external_reference': 'BANK-PC04-SIMPLE-001',
            'client_request_id': 'pc04-simple-confirm-1',
        }
        paid = self.platform_client().post(self.closure_url(suffix='/cards/confirm-offline'), body, format='json')
        self.assertEqual(paid.status_code, 200, paid.content)
        self.assertEqual(paid.data['data']['status'], 'PAID')
        replay = self.platform_client().post(self.closure_url(suffix='/cards/confirm-offline'), body, format='json')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        with store_context(self.store):
            card.refresh_from_db()
            self.assertEqual((card.status, card.principal_hundredths), (BossCard.Status.CLOSED, 0))
        conflicts = self.platform_client().post(self.closure_url(suffix='/cards/confirm-offline'), {
            **body, 'external_reference': 'BANK-PC04-SIMPLE-OTHER',
        }, format='json')
        self.assertEqual(conflicts.status_code, 409)
        self.assertEqual(conflicts.data['errorCode'], 'CARD_REFUND_REQUEST_CONFLICT')

    def card_facts(self, card):
        with store_context(self.store):
            facts = read_closure_store_card_facts()
        row = next(row for row in facts['cards'] if row['reference'] == f'store_card:{card.pk}')
        self.assertEqual(set(row), {
            'reference', 'card_status', 'principal_hundredths', 'opening_terms', 'confirmed_credits',
            'refund_status', 'fee_fen', 'refund_fen', 'review_reasons',
        })
        return row

    def staff(self, permissions, *, name=None):
        with store_context(self.store):
            account = admin(name or f'pc04-staff-{uuid4().hex[:8]}')
            role = account.admin_membership.roles.get(code__startswith='foundation_')
            role.permissions = list(permissions)
            role.save(update_fields=['permissions'])
            token = issue_account_tokens(account)[0]
        return account, token

    def staff_client(self, token, host='admin.esports.club'):
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')

    def case_obj(self, case):
        case_id = case['case_id'] if isinstance(case, dict) else getattr(case, 'pk', case)
        with store_context(self.store):
            return StoreCardRefundCase.objects.get(pk=case_id)

    def owner_client(self, account, host='sl.esports.club'):
        with store_context(self.store):
            token = issue_account_tokens(account)[0]
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION=f'Bearer {token}')

    def prepared_case(self, card, **extra):
        response = self.prepare(card, **extra)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['data']

    def test_percent_fee_flow_payment_closes_card_and_clears_pc04(self):
        sale, _credit, card = self.open_card(renewal_fen=14_333)
        self.assertEqual(card.principal_hundredths, 3_643_330)
        self.start_notice()
        response = self.prepare(
            card, fee_mode='PERCENT', fee_rate_bp=500,
            request_id='pc04-percent-prepare',
            agreement_reference='CONTRACT-PC04-0001',
        )
        self.assertEqual(response.status_code, 201, response.content)
        case = response.json()['data']
        self.assertEqual((case['status'], case['principal_hundredths'], case['tail_hundredths'],
                          case['gross_refund_fen'], case['fee_mode'], case['fee_rate_bp'],
                          case['fee_fen'], case['refund_fen'], case['fee_policy']),
                         ('FROZEN', 3_643_330, 0, 364_333, 'PERCENT', 500, 18_216, 346_117, 'PC04_PERCENT_V1'))
        self.assertFalse(case['replayed'])
        with store_context(self.store):
            card.refresh_from_db()
            self.assertEqual((card.status, card.principal_hundredths), ('FROZEN', 3_643_330))
            saved = self.case_obj(case['case_id'])
            self.assertEqual((saved.status, saved.active_key, saved.version), ('FROZEN', 'ACTIVE', 1))
            self.assertEqual(StoreCardRefundEvent.objects.filter(case=saved, kind='PREPARED').count(), 1)
            self.assertTrue(AdminAuditLog.objects.filter(
                resource='store_card_refund', object_id=str(saved.pk),
                request_body__action='prepared',
            ).exists())
            self.assertTrue(PlatformAuditEvent.objects.filter(
                action='store_card_refund.prepared', target_store_slug=self.store.slug,
                target_type='store_card_refund_event',
            ).exists())

        frozen = self.card_facts(card)
        self.assertEqual((frozen['card_status'], frozen['principal_hundredths'],
                          frozen['refund_status'], frozen['fee_fen'], frozen['refund_fen'],
                          frozen['review_reasons']),
                         ('FROZEN', 3_643_330, 'REVIEW_REQUIRED', None, None, ['PC04']))

        self.confirm_expiry()
        paid = self.pay(
            self.case_obj(case['case_id']),
            request_id='pc04-percent-pay',
            reference='BANK-PC04-PERCENT-0001',
        )
        self.assertEqual(paid.status_code, 201, paid.content)
        paid_data = paid.json()['data']
        self.assertEqual((paid_data['status'], paid_data['refund_paid_fen'],
                          paid_data['refund_reference_masked'], paid_data['proof_sha256'],
                          paid_data['fee_fen'], paid_data['refund_fen']),
                         ('PAID', 346_117, paid_data['refund_reference_masked'], PROOF_SHA, 18_216, 346_117))
        self.assertNotEqual(paid_data['refund_reference_masked'], 'BANK-PC04-PERCENT-0001')
        self.assertIn('*', paid_data['refund_reference_masked'])
        with store_context(self.store):
            card.refresh_from_db()
            self.assertEqual((card.status, card.principal_hundredths), ('CLOSED', 0))
            saved = self.case_obj(case['case_id'])
            self.assertEqual((saved.status, saved.active_key, saved.version, saved.paid_by),
                             ('PAID', None, 2, str(self.platform.pk)))
            self.assertEqual(StoreCardRefundEvent.objects.filter(case=saved).count(), 2)
            serialized = str(saved.terms_snapshot) + str(
                list(saved.events.values_list('detail', 'response'))
            ) + str(list(AdminAuditLog.objects.filter(resource='store_card_refund').values_list('request_body', flat=True)))
            self.assertNotIn('BANK-PC04-PERCENT-0001', serialized)
            self.assertTrue(PlatformAuditEvent.objects.filter(
                action='store_card_refund.payment_recorded', target_store_slug=self.store.slug,
            ).exists())

        settled = self.card_facts(card)
        self.assertEqual((settled['card_status'], settled['principal_hundredths'],
                          settled['refund_status'], settled['fee_fen'], settled['refund_fen'],
                          settled['review_reasons']),
                         ('CLOSED', 0, 'PAID', 18_216, 346_117, []))

        detail = self.platform_client().get(self.platform_url(suffix=f"/{case['case_id']}"))
        self.assertEqual(detail.status_code, 200, detail.content)
        detail_data = detail.json()['data']
        self.assertEqual([event['kind'] for event in detail_data['events']],
                         ['PREPARED', 'PAYMENT_RECORDED'])
        listing = self.platform_client().get(self.platform_url(suffix=''))
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual(listing.json()['data']['total'], 1)

        owner = self.owner_client(sale.boss)
        owner_list = owner.get(f'/api/wallet/store-cards/{card.pk}/refunds/')
        self.assertEqual(owner_list.status_code, 200, owner_list.content)
        rows = owner_list.json()['data']
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row['case_id'], row['status'], row['refund_status'],
                          row['principal_hundredths'], row['gross_refund_fen'], row['fee_fen'],
                          row['refund_fen'], row['tail_hundredths'], row['refund_paid_fen'],
                          row['refund_reference_masked']),
                         (case['case_id'], 'PAID', 'PAID', 3_643_330, 364_333, 18_216, 346_117, 0,
                          346_117, paid_data['refund_reference_masked']))
        self.assertIsNotNone(row['paid_at'])
        self.assertNotIn('BANK-PC04-PERCENT-0001', owner_list.content.decode())

    def test_none_fee_default_and_growth_points_unaffected(self):
        sale, _credit, card = self.open_card()
        with store_context(self.store):
            MemberProfile.objects.create(account=sale.boss, points_balance=321)
            PointLedger.objects.create(
                account=sale.boss, event_key='pc04-growth-points', kind='TEST',
                amount=321, balance_after=321, remark='已得成长积分',
            )
            before_profile = MemberProfile.objects.values().get(account=sale.boss)
            before_ledger = list(PointLedger.objects.order_by('pk').values())
            before_wallets = list(Wallet.objects.order_by('pk').values())
            before_perks = list(sale.boss.store_cards.values_list('perks', flat=True))
        self.start_notice()
        case = self.prepared_case(card, request_id='pc04-none-prepare')
        self.assertEqual((case['fee_mode'], case['fee_fen'], case['fee_policy'],
                          case['gross_refund_fen'], case['refund_fen'], case['tail_hundredths']),
                         ('NONE', 0, 'PC04_NONE_V1', 350_000, 350_000, 0))
        paid = self.pay(self.case_obj(case['case_id']), request_id='pc04-none-pay',
                        reference='BANK-PC04-NONE-0001')
        self.assertEqual(paid.status_code, 201, paid.content)
        with store_context(self.store):
            self.assertEqual(MemberProfile.objects.values().get(account=sale.boss), before_profile)
            self.assertEqual(list(PointLedger.objects.order_by('pk').values()), before_ledger)
            self.assertEqual(list(Wallet.objects.order_by('pk').values()), before_wallets)
            self.assertEqual(list(sale.boss.store_cards.values_list('perks', flat=True)), before_perks)
            self.assertEqual(MemberProfile.objects.get(account=sale.boss).points_balance, 321)

    def test_fixed_fee_zero_refund_and_calculation_rounding(self):
        self.assertEqual(calculate_refund_amounts(12_345), {
            'principal_hundredths': 12_345, 'tail_hundredths': 5, 'gross_refund_fen': 1_234,
            'fee_mode': 'NONE', 'fee_rate_bp': None, 'fee_fixed_fen': None, 'fee_fen': 0,
            'refund_fen': 1_234, 'fee_policy': 'PC04_NONE_V1',
        })
        percent = calculate_refund_amounts(12_345, 'PERCENT', fee_rate_bp=500)
        self.assertEqual((percent['gross_refund_fen'], percent['fee_fen'], percent['refund_fen']),
                         (1_234, 61, 1_173))
        fixed = calculate_refund_amounts(12_345, 'FIXED', fee_fixed_fen=500)
        self.assertEqual((fixed['fee_fen'], fixed['refund_fen'], fixed['fee_policy']),
                         (500, 734, 'PC04_FIXED_V1'))
        for kwargs in (
            {'fee_mode': 'FIXED', 'fee_fixed_fen': 1_235},
            {'fee_mode': 'PERCENT', 'fee_rate_bp': 10001},
            {'fee_mode': 'PERCENT', 'fee_rate_bp': -1},
            {'fee_mode': 'FIXED', 'fee_fixed_fen': -1},
            {'fee_mode': 'NONE', 'fee_rate_bp': 0},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(CardRefundError):
                calculate_refund_amounts(12_345, **kwargs)

        _sale, _credit, card = self.open_card()
        self.start_notice()
        case = self.prepared_case(
            card, fee_mode='FIXED', fee_fixed_fen=350_000, request_id='pc04-fixed-prepare',
        )
        self.assertEqual((case['fee_mode'], case['fee_fen'], case['refund_fen'], case['fee_policy']),
                         ('FIXED', 350_000, 0, 'PC04_FIXED_V1'))
        paid = self.pay(self.case_obj(case['case_id']), request_id='pc04-fixed-pay',
                        amount_fen=0, reference='BANK-PC04-ZERO-0001')
        self.assertEqual(paid.status_code, 201, paid.content)
        data = paid.json()['data']
        self.assertEqual((data['status'], data['refund_paid_fen'], data['refund_fen']), ('PAID', 0, 0))
        facts = self.card_facts(card)
        self.assertEqual((facts['card_status'], facts['refund_status'], facts['fee_fen'], facts['refund_fen'],
                          facts['review_reasons']),
                         ('CLOSED', 'PAID', 350_000, 0, []))

    def test_release_restores_active_readiness_and_closure_states(self):
        _sale, _credit, card = self.open_card()
        denied = self.prepare(card, request_id='pc04-before-notice')
        self.assertEqual(denied.status_code, 409, denied.content)
        self.assertEqual(denied.json()['errorCode'], 'CLOSURE_PHASE_RESTRICTED')
        self.start_notice()
        case = self.prepared_case(card, request_id='pc04-release-prepare')
        self.assertIn('PC04', self.card_facts(card)['review_reasons'])
        release = self.release(self.case_obj(case['case_id']), request_id='pc04-release-1')
        self.assertEqual(release.status_code, 201, release.content)
        released = release.json()['data']
        self.assertEqual((released['status'], released['release_reason']), ('RELEASED', '核对未实际打款，解除冻结'))
        with store_context(self.store):
            card.refresh_from_db()
            self.assertEqual((card.status, card.principal_hundredths), ('ACTIVE', 3_500_000))
        facts = self.card_facts(card)
        self.assertEqual((facts['card_status'], facts['refund_status'], facts['fee_fen'],
                          facts['refund_fen'], facts['review_reasons']),
                         ('ACTIVE', 'REVIEW_REQUIRED', None, None, ['PC04']))

        replay = self.release(self.case_obj(case['case_id']), request_id='pc04-release-1')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.json()['data']['replayed'])
        with store_context(self.store):
            self.assertEqual(StoreCardRefundCase.objects.count(), 1)
            self.assertEqual(StoreCardRefundEvent.objects.count(), 2)
        again = self.release(self.case_obj(case['case_id']),
                             request_id='pc04-release-again')
        self.assertEqual(again.status_code, 409, again.content)

        second = self.prepared_case(card, request_id='pc04-release-prepare-2')
        self.assertNotEqual(second['case_id'], case['case_id'])
        self.withdraw_notice()
        with store_context(self.store):
            self.assertEqual(
                StoreCardRefundCase.objects.get(pk=second['case_id']).status,
                StoreCardRefundCase.Status.RELEASED,
            )
            card.refresh_from_db()
            self.assertEqual((card.status, card.principal_hundredths), ('ACTIVE', 3_500_000))
            self.assertEqual(StoreCardRefundCase.objects.count(), 2)
        blocked = self.prepare(card, request_id='pc04-after-withdraw')
        self.assertEqual(blocked.status_code, 409, blocked.content)
        self.assertEqual(blocked.json()['errorCode'], 'CLOSURE_PHASE_RESTRICTED')

    def test_idempotency_conflicts_and_external_reference_duplicate(self):
        _sale, _credit, card = self.open_card()
        self.start_notice()
        first = self.prepare(card, request_id='pc04-idem-prepare')
        self.assertEqual(first.status_code, 201, first.content)
        original = first.json()['data']
        replay = self.prepare(card, request_id='pc04-idem-prepare')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay.json()['data'], {**original, 'replayed': True})
        with store_context(self.store):
            self.assertEqual(StoreCardRefundCase.objects.count(), 1)
            self.assertEqual(StoreCardRefundEvent.objects.count(), 1)
            self.assertEqual(PlatformAuditEvent.objects.filter(action='store_card_refund.prepared').count(), 1)
        conflict = self.prepare(card, request_id='pc04-idem-prepare', fee_mode='PERCENT', fee_rate_bp=100)
        self.assertEqual(conflict.status_code, 409, conflict.content)
        self.assertEqual(conflict.json()['errorCode'], 'CARD_REFUND_REQUEST_CONFLICT')
        other_request = self.prepare(card, request_id='pc04-idem-second')
        self.assertEqual(other_request.status_code, 409, other_request.content)

        case = self.case_obj(original['case_id'])
        occurred = timezone.now()
        paid = self.pay(case, request_id='pc04-idem-pay', reference='BANK-PC04-IDEM-0001',
                        occurred_at=occurred)
        self.assertEqual(paid.status_code, 201, paid.content)
        paid_data = paid.json()['data']
        pay_replay = self.pay(case, request_id='pc04-idem-pay', reference='BANK-PC04-IDEM-0001',
                              occurred_at=occurred)
        self.assertEqual(pay_replay.status_code, 200, pay_replay.content)
        self.assertEqual(pay_replay.json()['data'], {**paid_data, 'replayed': True})
        pay_conflict = self.pay(case, request_id='pc04-idem-pay', reference='BANK-PC04-IDEM-0002',
                                occurred_at=occurred)
        self.assertEqual(pay_conflict.status_code, 409, pay_conflict.content)
        self.assertEqual(pay_conflict.json()['errorCode'], 'CARD_REFUND_REQUEST_CONFLICT')
        with store_context(self.store):
            self.assertEqual(StoreCardRefundEvent.objects.count(), 2)

        with store_context(self.store):
            boss = ClubAccount.objects.get(pk=card.boss_id)
            second_card = BossCard.objects.create(
                boss=boss, product=card.product, status='FROZEN', principal_hundredths=10_000,
                opening_version=card.opening_version, opening_price_rate=card.opening_price_rate,
                opening_service_ids=card.opening_service_ids,
            )
            amounts = calculate_refund_amounts(10_000)
            second_case = StoreCardRefundCase.objects.create(
                card=second_card, boss=boss, store_slug=self.store.slug,
                business_cycle=boss.business_cycle, status='FROZEN', active_key='ACTIVE', version=1,
                prepared_by=str(self.platform.pk), prepared_at=timezone.now(), terms_snapshot={},
                **amounts,
            )
        duplicate = self.pay(second_case, request_id='pc04-dup-ref', reference='BANK-PC04-IDEM-0001')
        self.assertEqual(duplicate.status_code, 409, duplicate.content)
        self.assertEqual(duplicate.json()['errorCode'], 'CARD_REFUND_REFERENCE_CONFLICT')
        with store_context(self.store):
            second_card.refresh_from_db()
            second_case.refresh_from_db()
            self.assertEqual((second_card.status, second_card.principal_hundredths), ('FROZEN', 10_000))
            self.assertEqual(second_case.status, 'FROZEN')

    def test_fee_validation_rejects_out_of_range_and_bad_fields(self):
        _sale, _credit, card = self.open_card()
        self.start_notice()
        cases = [
            {'fee_mode': 'PERCENT', 'fee_rate_bp': 10001},
            {'fee_mode': 'PERCENT'},
            {'fee_mode': 'PERCENT', 'fee_rate_bp': 500, 'fee_fixed_fen': 1},
            {'fee_mode': 'FIXED', 'fee_fixed_fen': -1},
            {'fee_mode': 'FIXED', 'fee_fixed_fen': 350_001},
            {'fee_mode': 'NONE', 'fee_rate_bp': 0},
            {'fee_mode': 'UNKNOWN'},
            {'unknown': 1},
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                response = self.prepare(card, **extra)
                self.assertEqual(response.status_code, 400, response.content)
        with store_context(self.store):
            card.refresh_from_db()
            self.assertEqual((card.status, card.principal_hundredths), ('ACTIVE', 3_500_000))
            self.assertFalse(StoreCardRefundCase.objects.exists())
            self.assertFalse(StoreCardRefundEvent.objects.exists())

    def test_permissions_platform_staff_owner_and_cross_store(self):
        sale, _credit, card = self.open_card()
        other_store = self.make_store('xinan', 'store_b')
        self.start_notice()
        _, finance_token = self.platform_identity('pc04-finance', role='FINANCE', scope=self.store.slug)
        _, viewer_token = self.platform_identity('pc04-viewer', role='ORDER_VIEWER')
        _, other_token = self.platform_identity('pc04-other', role='SUPER_ADMIN', scope=other_store.slug)

        anon = APIClient(HTTP_HOST='admin.esports.club')
        self.assertEqual(anon.get(self.platform_url(suffix='')).status_code, 401)
        self.assertEqual(anon.post(self.platform_url(suffix='/prepare'), {}, format='json').status_code, 401)
        viewer = self.platform_client(viewer_token)
        self.assertEqual(viewer.get(self.platform_url(suffix='')).status_code, 403)
        self.assertEqual(viewer.post(self.platform_url(suffix='/prepare'), {}, format='json').status_code, 403)
        finance = self.platform_client(finance_token)
        self.assertEqual(finance.get(self.platform_url(suffix='')).status_code, 200)
        self.assertEqual(self.prepare(card, client=finance).status_code, 403)
        other = self.platform_client(other_token)
        self.assertEqual(other.get(self.platform_url(suffix='')).status_code, 403)
        wrong_host = APIClient(HTTP_HOST='sl.esports.club', HTTP_AUTHORIZATION=f'Bearer {self.token}')
        self.assertEqual(wrong_host.get(self.platform_url(suffix='')).status_code, 403)

        platform_prepared = self.prepared_case(card, request_id='pc04-perm-platform')
        self.assertEqual(self.release(self.case_obj(platform_prepared['case_id']),
                                      request_id='pc04-perm-platform-release').status_code, 201)

        _, no_perm_token = self.staff(['dashboard:view'], name='pc04-no-perm')
        no_perm = self.staff_client(no_perm_token)
        self.assertEqual(no_perm.get(FUNDING).status_code, 403)
        self.assertEqual(no_perm.post(FUNDING + 'prepare/', {}, format='json').status_code, 403)

        staff_account, refund_token = self.staff(['order:refund'], name='pc04-refund-clerk')
        staff = self.staff_client(refund_token)
        self.assertEqual(APIClient(HTTP_HOST='admin.esports.club').get(FUNDING).status_code, 401)
        self.assertEqual(staff.get(FUNDING).status_code, 200)
        staff_prepare = staff.post(FUNDING + 'prepare/', {
            'card_id': card.pk, 'expected_principal_hundredths': card.principal_hundredths,
            'client_request_id': 'pc04-perm-staff',
        }, format='json')
        self.assertEqual(staff_prepare.status_code, 201, staff_prepare.content)
        staff_case = staff_prepare.json()['data']
        self.assertEqual((staff_case['prepared_by'], staff_case['status']),
                         (str(staff_account.pk), 'FROZEN'))
        self.assertEqual(staff.get(FUNDING + f"{staff_case['case_id']}/").status_code, 200)
        released = staff.post(FUNDING + f"{staff_case['case_id']}/release/", {
            'reason': '核对未实际打款，解除冻结', 'client_request_id': 'pc04-perm-staff-release',
        }, format='json')
        self.assertEqual(released.status_code, 201, released.content)

        owner = self.owner_client(sale.boss)
        owner_response = owner.get(f'/api/wallet/store-cards/{card.pk}/refunds/')
        self.assertEqual(owner_response.status_code, 200, owner_response.content)
        self.assertEqual(len(owner_response.json()['data']), 2)
        with store_context(self.store):
            other_boss = ClubAccount.objects.create(
                username='pc04-other-boss', account_no='pc04-other-boss',
                account_type=ClubAccount.AccountType.BOSS,
            )
        other_owner = self.owner_client(other_boss)
        self.assertEqual(other_owner.get(f'/api/wallet/store-cards/{card.pk}/refunds/').status_code, 404)
        self.assertEqual(staff.get(f'/api/wallet/store-cards/{card.pk}/refunds/').status_code, 403)
        self.assertEqual(APIClient(HTTP_HOST='sl.esports.club').get(
            f'/api/wallet/store-cards/{card.pk}/refunds/').status_code, 401)
        with store_context(self.store):
            boss_token = issue_account_tokens(sale.boss)[0]
        cross_store = APIClient(HTTP_HOST='xa.esports.club',
                                HTTP_AUTHORIZATION=f'Bearer {boss_token}')
        self.assertIn(cross_store.get(f'/api/wallet/store-cards/{card.pk}/refunds/').status_code, (401, 403, 404))

    def test_unsettled_card_orders_block_prepare(self):
        sale, credit, card = self.open_card()
        self.start_notice()
        with store_context(self.store):
            boss = ClubAccount.objects.get(pk=card.boss_id)
            service = ServiceItem.objects.create(name='PC04退卡订单阻断服务', price=1_000)
            order = Order.objects.create(
                customer_account=boss, service=service, amount=1_000, original_amount=1_000,
                order_no='PC04-UNSETTLED-ORDER', status=Order.Status.PENDING,
                payment_status=Order.PaymentStatus.PAID, business_cycle=boss.business_cycle,
            )
            request = IdempotencyKey.objects.create(
                account=boss, request_id='pc04-order-pay', scope='order.create',
            )
            payment = StoreCardOrderPayment.objects.create(
                order=order, card=card, opening_credit=credit, request=request,
                principal_before_hundredths=card.principal_hundredths, debited_hundredths=10_000,
                principal_after_hundredths=card.principal_hundredths - 10_000,
            )
            request.response = {'code': 0, 'data': {
                'id': order.pk,
                'payment': {
                    'source': 'CARD_PRINCIPAL', 'card_id': card.pk, 'amount': 10_000,
                    'coin_units_per_coin': COIN_HUNDREDTHS, 'receipt_id': payment.pk,
                },
            }}
            request.save(update_fields=['response'])
            card.principal_hundredths -= 10_000
            card.save(update_fields=['principal_hundredths'])
            card.refresh_from_db()

        for status in (Order.Status.PENDING, Order.Status.GRABBED, Order.Status.IN_SERVICE):
            with store_context(self.store):
                Order.objects.filter(pk=order.pk).update(status=status)
            response = self.prepare(card, expected=card.principal_hundredths, request_id=f'pc04-block-{status}')
            self.assertEqual(response.status_code, 409, response.content)
            self.assertEqual(response.json()['errorCode'], 'CARD_REFUND_ORDER_UNSETTLED')
            self.assertIn('订单尚未完成', response.json()['msg'])

        with store_context(self.store):
            Order.objects.filter(pk=order.pk).update(status=Order.Status.COMPLETED, settled_at=None)
        response = self.prepare(card, expected=card.principal_hundredths, request_id='pc04-block-unsettled')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['errorCode'], 'CARD_REFUND_ORDER_UNSETTLED')

        with store_context(self.store):
            Order.objects.filter(pk=order.pk).update(settled_at=timezone.now())
            aftersale = AfterSale.objects.create(order=order, account=boss, reason='待处理售后')
        response = self.prepare(card, expected=card.principal_hundredths, request_id='pc04-block-aftersale')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn('售后', response.json()['msg'])

        with store_context(self.store):
            AfterSale.objects.filter(pk=aftersale.pk).update(status='RESOLVED')
        prepared = self.prepare(card, expected=card.principal_hundredths, request_id='pc04-order-clear')
        self.assertEqual(prepared.status_code, 201, prepared.content)
        self.assertEqual(self.release(self.case_obj(prepared.json()['data']['case_id']),
                                      request_id='pc04-order-clear-release').status_code, 201)

        with store_context(self.store):
            OrderRefund.objects.create(
                order=order, amount=10, reason='未完成退款待核对', operator_account=boss,
                client_request_id='pc04-incomplete-refund',
            )
        response = self.prepare(card, expected=card.principal_hundredths, request_id='pc04-block-refund')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn('未完成退款', response.json()['msg'])
        with store_context(self.store):
            Order.objects.filter(pk=order.pk).update(payment_status=Order.PaymentStatus.PARTIALLY_REFUNDED)
        response = self.prepare(card, expected=card.principal_hundredths, request_id='pc04-block-refund-2')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertIn('未完成退款', response.json()['msg'])

    def test_bank_reversal_and_balance_review_block_prepare(self):
        sale, _credit, card = self.open_card()
        self.start_notice()
        with store_context(self.store):
            self.record_reversal(sale, f'PILOT-PC04-REVERSAL-{uuid4().hex[:8]}', paid_fen=100)
        response = self.prepare(card, request_id='pc04-block-reversal')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['errorCode'], 'CARD_REFUND_BANK_REVERSAL_REVIEW')
        self.assertIn('冲正', response.json()['msg'])
        with store_context(self.store):
            card.refresh_from_db()
            self.assertEqual((card.status, card.principal_hundredths), ('ACTIVE', 3_500_000))

    def test_balance_mismatch_blocks_prepare(self):
        _sale, _credit, card = self.open_card()
        self.start_notice()
        with store_context(self.store):
            BossCard.objects.filter(pk=card.pk).update(principal_hundredths=card.principal_hundredths + 10)
            card.refresh_from_db()
        response = self.prepare(card, expected=card.principal_hundredths, request_id='pc04-block-balance')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['errorCode'], 'CARD_REFUND_BALANCE_REVIEW')
        with store_context(self.store):
            card.refresh_from_db()
            self.assertEqual(card.status, 'ACTIVE')

    def test_paid_case_invalid_evidence_adds_card_refund_review(self):
        _sale, _credit, card = self.open_card()
        self.start_notice()
        case = self.prepared_case(card, request_id='pc04-invalid-prepare')
        paid = self.pay(self.case_obj(case['case_id']), request_id='pc04-invalid-pay',
                        reference='BANK-PC04-INVALID-0001')
        self.assertEqual(paid.status_code, 201, paid.content)
        self.assertEqual(self.card_facts(card)['refund_status'], 'PAID')
        with store_context(self.store):
            saved = self.case_obj(case['case_id'])
            card.refresh_from_db()
            self.assertTrue(verify_refund_case_evidence(saved, card, self.store.slug))
            StoreCardRefundCase.objects.filter(pk=saved.pk).update(refund_reference_masked='')
            saved.refresh_from_db()
            self.assertFalse(verify_refund_case_evidence(saved, card, self.store.slug))
        row = self.card_facts(card)
        self.assertEqual((row['refund_status'], row['fee_fen'], row['refund_fen'], row['review_reasons']),
                         ('REVIEW_REQUIRED', None, None, ['PC04', 'CARD_REFUND_REVIEW']))

    @skipUnless(connection.vendor == 'mysql', 'requires MySQL row-lock concurrency')
    def test_concurrent_prepare_and_payment_keep_single_case_and_event(self):
        _sale, _credit, card = self.open_card()
        self.start_notice()
        actor = self.platform
        barrier = Barrier(2)

        def prepare_worker(request_id):
            close_old_connections()
            try:
                barrier.wait(timeout=20)
                result, created, _event_id = prepare_card_refund(actor, self.store, {
                    'card_id': card.pk, 'expected_principal_hundredths': card.principal_hundredths,
                    'client_request_id': request_id,
                })
                return ('CREATED' if created else 'REPLAY', result['case_id'])
            except CardRefundError as exc:
                return ('ERROR', exc.code)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(prepare_worker, ['pc04-concurrent-prepare-a', 'pc04-concurrent-prepare-b']))
        self.assertEqual(sum(1 for kind, _ in results if kind == 'CREATED'), 1, results)
        with store_context(self.store):
            self.assertEqual(StoreCardRefundCase.objects.count(), 1)
            self.assertEqual(StoreCardRefundEvent.objects.count(), 1)
            case = StoreCardRefundCase.objects.get()

        barrier = Barrier(2)

        def pay_worker(request_id, reference):
            close_old_connections()
            try:
                barrier.wait(timeout=20)
                from wallet.store_card_refund_case import record_card_refund_payment
                data = self.payment_body(case, request_id=request_id, reference=reference)
                data['occurred_at'] = timezone.now()
                result, created, _event_id = record_card_refund_payment(actor, self.store, case.pk, data)
                return ('CREATED' if created else 'REPLAY', result['status'])
            except CardRefundError as exc:
                return ('ERROR', exc.code)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(
                pay_worker,
                ['pc04-concurrent-pay-a', 'pc04-concurrent-pay-b'],
                ['BANK-PC04-CONCURRENT-A', 'BANK-PC04-CONCURRENT-B'],
            ))
        self.assertEqual(sum(1 for kind, _ in results if kind == 'CREATED'), 1, results)
        with store_context(self.store):
            card.refresh_from_db()
            case.refresh_from_db()
            self.assertEqual((card.status, card.principal_hundredths, case.status), ('CLOSED', 0, 'PAID'))
            self.assertEqual(StoreCardRefundEvent.objects.count(), 2)
            self.assertEqual(StoreCardRefundEvent.objects.filter(kind='PAYMENT_RECORDED').count(), 1)
