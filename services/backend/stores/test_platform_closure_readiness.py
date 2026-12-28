"""E3 read-only, platform-scoped settlement preflight API."""
from datetime import datetime, timedelta, timezone as datetime_timezone
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError, connections
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from club_accounts.tokens import issue_account_tokens
from engagement.models import MemberProfile
from stores.closure_clock import CLOCK_SOURCE, ControlClockEvidence
from stores.context import resolve_store, store_context
from stores.models import PlatformAccount, PlatformAuditEvent, PlatformRoleGrant
from stores.platform_auth import issue_tokens
from stores.tests_hosts import xinan_store
from wallet.models import ClosureReturnOutbox, Wallet, WithdrawRequest
from common.test_pk_alignment import align_store_pks_method


OBLIGATION_CODES = (
    'ORDERS', 'RESERVATIONS', 'AFTERSALES', 'REPORTS', 'INCOME_HOLDS', 'WITHDRAWALS',
    'DEPOSIT_DEFICITS', 'RECOVERY_PERMITS', 'GIFT_APPROVALS', 'REWARD_CLAIMS',
    'PAYROLL', 'OTHER_RIGHTS',
)
TOTALS = {
    'wallet_units': 0, 'principal_units': 0, 'gift_units': 0, 'compensation_units': 0,
    'points_hundredths': 0, 'frozen_units': 0, 'refund_fen': 0, 'paid_fen': 0,
}


def obligations_result(*, complete=True, blocked=False):
    blockers = ([{'code': 'OPEN_ORDERS', 'resource': 'order', 'reference': 'order:123'}]
                if blocked else [])
    if not complete:
        blockers = [{'code': 'READ_INCOMPLETE', 'resource': 'store', 'reference': 'store:1'}]
    return {
        'complete': complete,
        'status': 'UNKNOWN' if not complete else 'BLOCKED' if blocked else 'CLEAR',
        'metrics': [
            {'code': code, 'count': None if not complete else 1 if blocked and code == 'ORDERS' else 0}
            for code in OBLIGATION_CODES
        ],
        'blockers': blockers,
        'facts_sha256': ('c' if complete else 'd') * 64,
    }


def funds_result(store, *, complete=True, blocked=True, digest='a'):
    blockers = []
    if blocked:
        blockers = [{
            'code': 'READY_TO_PREPARE', 'object_type': 'BOSS_ACCOUNT',
            'object_id': '807001', 'account_id': 807001, 'business_cycle': 1,
        }]
    if not complete:
        blockers = [{'code': 'READ_INCOMPLETE', 'object_type': 'STORE', 'object_id': str(store.pk)}]
    return {'funds': {
        'complete': complete,
        'status': 'UNKNOWN' if not complete else 'BLOCKED' if blockers else 'CLEAR',
        'counts': {
            'accounts': 1, 'completed': 0 if blocked or not complete else 1,
            'zero_balance': 0 if blocked or not complete else 1,
        },
        'totals': dict(TOTALS) if complete else None,
        'blockers': blockers,
        'facts_sha256': digest * 64,
    }}


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True, LEGACY_FORCE_AUTH_COMPAT=False, ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan', 'testserver': 'shenglang',
    },
)
class PlatformClosureReadinessTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    if settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES:
        databases.add('store_a')

    def setUp(self):
        if 'store_a' in self.databases:
            from stores.models import Store

            self.first, _ = Store.objects.update_or_create(slug='shenglang', defaults={
                'name': '声浪电竞', 'database_alias': 'store_a', 'status': Store.Status.ACTIVE,
                'initialized_at': datetime.now(datetime_timezone.utc),
            })
        else:
            self.first = resolve_store()
            self.first.status = self.first.Status.ACTIVE
            self.first.save(update_fields=['status', 'updated_at'])
        self.second = xinan_store()
        self.super = self.actor('readiness-api-super', 'SUPER_ADMIN', '*', '13800009801')
        self.finance = self.actor('readiness-api-finance', 'FINANCE', '*', '13800009802')
        self.scoped = self.actor('readiness-api-scoped', 'FINANCE', self.second.slug, '13800009803')
        self.viewer = self.actor('readiness-api-viewer', 'ORDER_VIEWER', '*', '13800009804')
        self.client = self.platform_client(self.super)
        self.now = datetime(2026, 11, 1, 4, 0, tzinfo=datetime_timezone.utc)
        patcher = patch('stores.closure.read_control_clock', side_effect=lambda: ControlClockEvidence(
            self.now, CLOCK_SOURCE, 'sqlite-test:default',
        ))
        patcher.start()
        self.addCleanup(patcher.stop)

    def actor(self, username, role, scope, phone):
        account = PlatformAccount.objects.create(
            username=username, nickname='内部姓名-' + username, phone=phone, is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=account, role=role, scope_slug=scope)
        return account

    def platform_client(self, actor, host='admin.esports.club'):
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def url(self, store):
        return f'/api/admin/platform/store-management/{store.pk}/closure/settlement-readiness'

    def enter_settlement(self, store):
        started = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure',
            {'reason_category': 'OPERATOR_REQUEST', 'reason': '内部闭店秘密原因',
             'client_request_id': f'readiness-api-closure-{store.slug}'}, format='json',
        )
        self.assertEqual(started.status_code, 201, started.content)
        self.now += timedelta(days=31)
        confirmed = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure/confirm-expiry',
            {'reason': '内部到期确认秘密', 'client_request_id': f'readiness-api-expiry-{store.slug}'},
            format='json',
        )
        self.assertEqual(confirmed.status_code, 201, confirmed.content)

    def test_independent_permission_host_scope_and_state_are_enforced(self):
        self.enter_settlement(self.first)
        with (
            patch('stores.platform_closure_readiness.build_closure_funds_readiness',
                  side_effect=lambda store: funds_result(store)),
            patch('stores.platform_closure_readiness.closure_obligation_readiness',
                  side_effect=lambda store: obligations_result()),
        ):
            self.assertEqual(APIClient(HTTP_HOST='admin.esports.club').get(self.url(self.first)).status_code, 401)
            self.assertEqual(self.platform_client(self.viewer).get(self.url(self.first)).status_code, 403)
            self.assertEqual(self.platform_client(self.scoped).get(self.url(self.first)).status_code, 403)
            self.assertEqual(self.platform_client(self.super, 'sl.esports.club').get(self.url(self.first)).status_code, 403)
            self.assertEqual(self.platform_client(self.finance).get(self.url(self.first)).status_code, 200)
        with store_context(self.first):
            boss = ClubAccount.objects.create_account(
                id=807001, username='readiness-api-boss', account_type='BOSS',
                account_no='PILOT807001', nickname='老板隐私',
            )
            token = issue_account_tokens(boss)[0]
        self.assertEqual(APIClient(
            HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token,
        ).get(self.url(self.first)).status_code, 401)
        self.assertEqual(self.client.get(self.url(self.second)).status_code, 409)
        for path, headers in (
            (self.url(self.first) + '?store=xinan', {}),
            (self.url(self.first), {'HTTP_X_STORE_SLUG': 'xinan'}),
        ):
            response = self.client.get(path, **headers)
            self.assertIn(response.status_code, (400, 403), response.content)

    def test_pending_contract_is_complete_redacted_stable_and_not_finalizable_while_blocked(self):
        self.enter_settlement(self.first)
        with (
            patch('stores.platform_closure_readiness.build_closure_funds_readiness',
                  side_effect=lambda store: funds_result(store)),
            patch('stores.platform_closure_readiness.closure_obligation_readiness',
                  side_effect=lambda store: obligations_result()),
        ):
            first = self.client.get(self.url(self.first))
            second = self.client.get(self.url(self.first))
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first['Cache-Control'], 'no-store')
        data = first.data['data']
        self.assertEqual(set(data), {
            'status', 'complete', 'can_finalize', 'observed_at', 'snapshot_sha256',
            'funds', 'obligations', 'policy', 'blocking_reasons',
        })
        self.assertEqual((data['status'], data['complete'], data['can_finalize']), ('BLOCKED', True, False))
        self.assertEqual(set(data['funds']), {
            'complete', 'status', 'account_count', 'completed_count', 'zero_balance_count',
            'totals', 'blockers', 'facts_sha256',
        })
        self.assertEqual(data['funds']['blockers'], [{
            'code': 'READY_TO_PREPARE', 'resource': 'boss_account', 'reference': 'account:807001',
        }])
        self.assertEqual(set(data['funds']['totals']), set(TOTALS))
        self.assertEqual([row['code'] for row in data['obligations']['metrics']], list(OBLIGATION_CODES))
        self.assertEqual(data['policy'], {
            'complete': True, 'fee_rules': 'PC04_READY', 'final_write_barrier': 'ENFORCED',
            'blockers': [],
        })
        self.assertEqual(data['blocking_reasons'], ['FUNDS_REVIEW_REQUIRED'])
        self.assertEqual(first.data['data']['snapshot_sha256'], second.data['data']['snapshot_sha256'])
        rendered = str(first.data)
        for secret in ('内部闭店秘密原因', '内部到期确认秘密', '内部姓名', '807001老板', 'sqlite-test:default'):
            self.assertNotIn(secret, rendered)

    def test_incomplete_reads_and_changed_facts_are_explicit(self):
        self.enter_settlement(self.first)
        with (
            patch('stores.platform_closure_readiness.build_closure_funds_readiness',
                  side_effect=lambda store: funds_result(store, complete=False)),
            patch('stores.platform_closure_readiness.closure_obligation_readiness',
                  side_effect=lambda store: obligations_result(complete=False)),
        ):
            response = self.client.get(self.url(self.first))
        self.assertEqual(response.status_code, 200, response.content)
        data = response.data['data']
        self.assertEqual((data['status'], data['complete']), ('UNKNOWN', False))
        self.assertIsNone(data['funds']['totals'])
        self.assertTrue(all(row['count'] is None for row in data['obligations']['metrics']))
        self.assertIn('READ_INCOMPLETE', data['blocking_reasons'])
        with (
            patch('stores.platform_closure_readiness.build_closure_funds_readiness',
                  side_effect=lambda store: funds_result(store, digest='e')),
            patch('stores.platform_closure_readiness.closure_obligation_readiness',
                  side_effect=lambda store: obligations_result()),
        ):
            changed = self.client.get(self.url(self.first))
        self.assertNotEqual(data['snapshot_sha256'], changed.data['data']['snapshot_sha256'])

    def test_malformed_scanner_projection_fails_closed(self):
        self.enter_settlement(self.first)
        damaged = funds_result(self.first, blocked=False)
        damaged['funds']['facts_sha256'] = 'not-a-digest'
        damaged['funds']['counts']['accounts'] = None
        with (
            patch('stores.platform_closure_readiness.build_closure_funds_readiness',
                  side_effect=lambda store: damaged),
            patch('stores.platform_closure_readiness.closure_obligation_readiness',
                  side_effect=lambda store: obligations_result()),
        ):
            response = self.client.get(self.url(self.first))
        self.assertEqual(response.status_code, 200, response.content)
        data = response.data['data']
        self.assertEqual((data['status'], data['complete'], data['can_finalize']),
                         ('UNKNOWN', False, False))
        self.assertEqual(data['funds']['status'], 'UNKNOWN')
        self.assertIsNone(data['funds']['totals'])
        self.assertRegex(data['funds']['facts_sha256'], r'^[0-9a-f]{64}$')
        self.assertIn('READ_INCOMPLETE', data['blocking_reasons'])

    def test_null_obligation_counts_fail_closed_even_when_scanner_claims_clear(self):
        self.enter_settlement(self.first)
        for unknown_indexes in (set(range(len(OBLIGATION_CODES))), {1, 5, 11}):
            with self.subTest(unknown_indexes=unknown_indexes):
                damaged = obligations_result()
                for index in unknown_indexes:
                    damaged['metrics'][index]['count'] = None
                with (
                    patch('stores.platform_closure_readiness.build_closure_funds_readiness',
                          side_effect=lambda store: funds_result(store, blocked=False)),
                    patch('stores.platform_closure_readiness.closure_obligation_readiness',
                          return_value=damaged),
                ):
                    response = self.client.get(self.url(self.first))
                self.assertEqual(response.status_code, 200, response.content)
                data = response.data['data']
                self.assertEqual((data['status'], data['complete'], data['can_finalize']),
                                 ('UNKNOWN', False, False))
                self.assertEqual((data['obligations']['complete'], data['obligations']['status']),
                                 (False, 'UNKNOWN'))
                self.assertEqual(
                    [row['count'] for row in data['obligations']['metrics']],
                    [None if index in unknown_indexes else 0 for index in range(len(OBLIGATION_CODES))],
                )
                self.assertIn('READ_INCOMPLETE', {
                    row['code'] for row in data['obligations']['blockers']
                })
                self.assertLessEqual(
                    {'BUSINESS_OBLIGATIONS', 'READ_INCOMPLETE'},
                    set(data['blocking_reasons']),
                )

    def test_store_database_failure_is_503_not_an_empty_success(self):
        self.enter_settlement(self.first)
        with patch('wallet.closure_settlement_readiness.closure_return_list',
                   side_effect=DatabaseError('tenant offline')):
            response = self.client.get(self.url(self.first))
        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(response.data['errorCode'], 'CLOSURE_READINESS_UNAVAILABLE')

    def test_completed_lottery_points_require_the_original_same_store_receipt(self):
        from engagement.models import LotteryCampaign, LotteryDraw, LotteryPrize, PointLedger, RewardClaim, RewardItem
        from wallet.models import Transaction

        account_id, claim_id = 809141, 809142
        request_id = 'closure-lottery-points'
        scenarios = ((self.first, 'sl.esports.club', 3), (self.second, 'xa.esports.club', 7))
        proofs = {}
        create_claim = RewardClaim.objects.create
        for store, host, points in scenarios:
            with store_context(store):
                account = ClubAccount.objects.create_account(
                    id=account_id, username='closure-lottery-owner', account_type='BOSS', account_no='PILOT809141',
                )
                Wallet.objects.create(account=account)
                MemberProfile.objects.create(account=account, points_balance=1000)
                campaign = LotteryCampaign.objects.create(
                    id=809143, name='隔离积分奖池', point_cost=10, enabled=True, pity_enabled=False,
                )
                reward = RewardItem.objects.create(
                    code='closure-lottery-points', name='隔离抽奖积分', kind='POINTS',
                    point_value=points, is_active=True, in_shop=False,
                )
                LotteryPrize.objects.create(campaign=campaign, reward=reward, probability=10000)
                token, _ = issue_account_tokens(account)
            boss = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)
            with patch.object(RewardClaim.objects, 'create', side_effect=lambda **fields: create_claim(id=claim_id, **fields)):
                issued = boss.post('/api/club/lottery/', {
                    'campaign_id': campaign.pk, 'version': campaign.version, 'client_request_id': request_id,
                }, format='json')
            self.assertEqual(issued.status_code, 200, issued.data)
            with store_context(store):
                claim = RewardClaim.objects.get(pk=claim_id, account=account, status='COMPLETED')
                draw = LotteryDraw.objects.get(claim=claim)
                cost = PointLedger.objects.get(event_key=draw.event_key, kind='LOTTERY_COST')
                award = PointLedger.objects.get(event_key=f'{draw.event_key}:award', kind='LOTTERY_AWARD')
                self.assertEqual((cost.amount, cost.balance_after, award.amount, award.balance_after),
                                 (-1000, 0, points * 100, points * 100))
                self.assertEqual((draw.business_cycle, draw.batch.business_cycle), (account.business_cycle,) * 2)
                proofs[store.slug] = (draw, cost, award)
            self.enter_settlement(store)

        self.assertEqual(proofs[self.first.slug][-1].event_key, proofs[self.second.slug][-1].event_key)
        finance = self.platform_client(self.finance)
        blocker = {'code': 'REWARD_CLAIMS_OUTSTANDING', 'resource': 'reward_claim',
                   'reference': f'reward_claim:{claim_id}'}

        def preflight(store):
            response = finance.get(self.url(store))
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response['Cache-Control'], 'no-store')
            data = response.data['data']
            self.assertEqual((data['status'], data['complete'], data['can_finalize']), ('UNKNOWN', False, False))
            counts = {row['code']: row['count'] for row in data['obligations']['metrics']}
            return data['snapshot_sha256'], counts['REWARD_CLAIMS'], data['obligations']['blockers']

        draw, cost, award = proofs[self.second.slug]
        with store_context(self.second):
            other_owner = ClubAccount.objects.create_account(
                username='closure-lottery-other-owner', account_type='BOSS', account_no='PILOT809149',
            )
        neighbor = preflight(self.first)
        cleared = preflight(self.second)
        for result in (neighbor, cleared):
            self.assertEqual(result[1], 0)
            self.assertNotIn(blocker, result[2])

        for row, field, invalid in (
            (award, 'event_key', 'detached-closure-lottery-credit'),
            (cost, 'event_key', 'detached-closure-lottery-debit'),
            (award, 'account_id', other_owner.pk),
            (award, 'amount', award.amount + 100),
            (draw, 'business_cycle', draw.business_cycle + 1),
            (draw, 'batch_id', None),
        ):
            with self.subTest(evidence=field):
                with store_context(self.second):
                    type(row).objects.filter(pk=row.pk).update(**{field: invalid})
                try:
                    unproven = preflight(self.second)
                    self.assertIsNone(unproven[1])
                    self.assertIn(blocker, unproven[2])
                    self.assertNotEqual(unproven[0], cleared[0])
                    self.assertEqual(preflight(self.first), neighbor)
                finally:
                    with store_context(self.second):
                        type(row).objects.filter(pk=row.pk).update(**{field: getattr(row, field)})

        self.assertEqual(preflight(self.second), cleared)
        with store_context(self.second):
            self.assertEqual(RewardClaim.objects.get(pk=claim_id).status, 'COMPLETED')
            self.assertEqual(MemberProfile.objects.get(account_id=account_id).points_balance, 700)
            self.assertEqual(PointLedger.objects.filter(account_id=account_id).count(), 2)
            self.assertFalse(Transaction.objects.filter(wallet__account_id=account_id).exists())

    def test_completed_balance_rewards_require_the_original_same_store_credit(self):
        from club_accounts.services import get_or_create_account_for_legacy_user
        from engagement.models import LotteryCampaign, LotteryPrize, OrderFundingAllocation, PointFundingLot
        from engagement.models import RewardClaim, RewardItem
        from orders.tests.factories import make_provider, make_service
        from wallet.models import Transaction

        account_id, claim_id, credit_id = 809151, 809152, 809154
        credits = []
        create_claim = RewardClaim.objects.create
        create_transaction = Transaction.objects.create

        def create_credit(**fields):
            if fields.get('tx_type') == Transaction.TxType.GIFT and fields['wallet'].account_id == account_id:
                fields['id'] = credit_id
            return create_transaction(**fields)

        for store, host, amount in ((self.first, 'sl.esports.club', 300), (self.second, 'xa.esports.club', 700)):
            with store_context(store):
                account = ClubAccount.objects.create_account(
                    id=account_id, username='closure-balance-owner', account_type='BOSS', account_no='PILOT809151',
                )
                Wallet.objects.create(account=account)
                MemberProfile.objects.create(account=account, points_balance=1000)
                campaign = LotteryCampaign.objects.create(
                    id=809153, name='隔离余额奖池', point_cost=10, enabled=True, pity_enabled=False,
                )
                reward = RewardItem.objects.create(
                    code='closure-balance', name='隔离余额奖品', kind='BALANCE',
                    balance_amount=amount, is_active=True, in_shop=False,
                )
                LotteryPrize.objects.create(campaign=campaign, reward=reward, probability=10000)
                token, _ = issue_account_tokens(account)
            boss = APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)
            with (
                patch.object(RewardClaim.objects, 'create',
                             side_effect=lambda **fields: create_claim(id=claim_id, **fields)),
                patch.object(Transaction.objects, 'create', side_effect=create_credit),
            ):
                issued = boss.post('/api/club/lottery/', {
                    'campaign_id': campaign.pk, 'version': campaign.version,
                    'client_request_id': 'closure-balance-reward',
                }, format='json')
            self.assertEqual(issued.status_code, 200, issued.data)
            with store_context(store):
                credit = RewardClaim.objects.get(pk=claim_id, status='COMPLETED').balance_transaction
                self.assertEqual((credit.pk, credit.amount, credit.coin_units_per_coin), (credit_id, amount, 10))
                credits.append(credit)
            if store.pk == self.second.pk:
                spent = 200
                with store_context(store):
                    provider_user = make_provider(deposit_mode='CASH', deposit_paid=40000)
                    provider = get_or_create_account_for_legacy_user(provider_user)
                    profile = provider_user.escort_profile
                    profile.account = provider
                    profile.save(update_fields=['account'])
                    service = make_service(price=spent)
                with override_settings(
                    ORDINARY_SERVICE_FUNDING_ENABLED=True, BOSS_FUNDING_SELECTION_ENABLED=True,
                    ORIGINAL_ATTRIBUTION_ENABLED=True, SEGMENT_ECONOMICS_CAPTURE_ENABLED=True,
                    PLATFORM_PASS_REPAYMENT_ENABLED=True, KOOK_ENABLED=False, WECOM_DISPATCH_ENABLED=False,
                ):
                    paid = boss.post('/api/orders/create/', {
                        'service_id': service.pk, 'provider_id': provider.pk, 'gift_balance_amount': spent,
                        'client_request_id': 'closure-balance-spend',
                    }, format='json')
                self.assertEqual(paid.data['code'], 0, paid.data)
                with store_context(store):
                    lot = PointFundingLot.objects.get(source_key=f'reward-claim:{claim_id}')
                    allocation = OrderFundingAllocation.objects.get(order_id=paid.data['data']['id'], lot=lot)
                    payment = Transaction.objects.get(order_id=allocation.order_id, tx_type=Transaction.TxType.PAY)
                    self.assertEqual((allocation.kind, allocation.amount, payment.amount, lot.remaining),
                                     ('GIFT', spent, -spent, amount - spent))
            self.enter_settlement(store)
        self.assertEqual(credits[0].pk, credits[1].pk)
        self.assertEqual(self.platform_client(self.viewer).get(self.url(self.second)).status_code, 403)
        scoped = self.platform_client(self.scoped)
        self.assertEqual(scoped.get(self.url(self.first)).status_code, 403)

        blocker = {'code': 'REWARD_CLAIMS_OUTSTANDING', 'resource': 'reward_claim',
                   'reference': f'reward_claim:{claim_id}'}

        def preflight(store, client):
            response = client.get(self.url(store))
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response['Cache-Control'], 'no-store')
            data = response.data['data']
            self.assertFalse(data['can_finalize'])
            self.assertNotContains(response, '隔离余额奖品')
            obligations = data['obligations']
            count = next(row['count'] for row in obligations['metrics'] if row['code'] == 'REWARD_CLAIMS')
            return obligations['facts_sha256'], count, blocker in obligations['blockers']

        neighbor = preflight(self.first, self.client)
        self.assertEqual(neighbor[1:], (0, False))
        with (
            CaptureQueriesContext(connections['default']) as control_queries,
            CaptureQueriesContext(connections[self.second.database_alias]) as tenant_queries,
        ):
            verified = preflight(self.second, scoped)
        self.assertEqual(verified[1:], (0, False))
        self.assertEqual(preflight(self.second, scoped), verified)
        writes = {'INSERT', 'UPDATE', 'DELETE', 'CREATE', 'ALTER', 'DROP', 'REPLACE'}
        self.assertFalse([
            row['sql'] for capture in (control_queries, tenant_queries) for row in capture.captured_queries
            if row['sql'].lstrip().split(None, 1)[0].upper() in writes
        ])

        credit = credits[1]
        with store_context(self.second):
            Transaction.objects.filter(pk=credit.pk).update(
                balance_before=credit.balance_before + 1, balance_after=credit.balance_after + 1,
            )
        changed = preflight(self.second, scoped)
        self.assertEqual(changed[1:], verified[1:])
        self.assertNotEqual(changed[0], verified[0])

        with store_context(self.second):
            Transaction.objects.filter(pk=credit.pk).update(
                amount=credit.amount + 1, balance_before=credit.balance_before, balance_after=credit.balance_after,
            )
        damaged = preflight(self.second, scoped)
        self.assertEqual(damaged[1:], (None, True))
        self.assertNotEqual(damaged[0], verified[0])
        self.assertEqual(preflight(self.first, self.client), neighbor)

        with store_context(self.second):
            Transaction.objects.filter(pk=credit.pk).update(amount=credit.amount)
        self.assertEqual(preflight(self.second, scoped), verified)

        with store_context(self.second):
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=credit.amount + 1)
        self.assertEqual(preflight(self.second, scoped)[1:], (None, True))
        with store_context(self.second):
            PointFundingLot.objects.filter(pk=lot.pk).update(remaining=lot.remaining)
        self.assertEqual(preflight(self.second, scoped), verified)

        with store_context(self.second):
            reversal = Transaction.objects.create(
                wallet_id=credit.wallet_id, reversal_of=credit, tx_type='GIFT', amount=-credit.amount,
                balance_before=credit.balance_after, balance_after=credit.balance_before,
                coin_units_per_coin=credit.coin_units_per_coin, status='SUCCESS',
            )
        self.assertEqual(preflight(self.second, scoped)[1:], (None, True))
        with store_context(self.second):
            Transaction.objects.filter(pk=reversal.pk).update(status='FAILED')
        self.assertEqual(preflight(self.second, scoped), verified)
        with store_context(self.second):
            RewardClaim.objects.filter(pk=claim_id).update(balance_transaction=None)
        historical = preflight(self.second, scoped)
        self.assertEqual(historical[1:], (0, False))
        self.assertNotEqual(historical[0], verified[0])
        self.assertEqual(preflight(self.second, scoped), historical)
        with store_context(self.second):
            self.assertIsNone(RewardClaim.objects.get(pk=claim_id).balance_transaction_id)
            Transaction.objects.filter(pk=credit.pk).update(remark='未关联原奖品的流水')
        self.assertEqual(preflight(self.second, scoped)[1:], (None, True))
        self.assertEqual(preflight(self.first, self.client), neighbor)

    def test_legacy_balance_reward_cannot_borrow_a_linked_credit(self):
        from django.utils import timezone

        from engagement.models import PointFundingLot, RewardClaim, RewardItem
        from wallet.models import Transaction

        amount = 700
        with store_context(self.second):
            account = ClubAccount.objects.create_account(
                username='closure-legacy-balance-owner', account_type='BOSS', account_no='PILOT809161',
            )
            wallet = Wallet.objects.create(account=account, balance=2 * amount, total_gift=2 * amount)
            MemberProfile.objects.create(account=account, points_balance=0)
            reward = RewardItem.objects.create(
                code='closure-legacy-balance', name='隔离历史余额奖品', kind='BALANCE', balance_amount=amount,
            )
            fields = {
                'account': account, 'reward': reward, 'source': 'LOTTERY', 'status': 'COMPLETED',
                'kind_snapshot': reward.kind, 'name_snapshot': reward.name, 'balance_amount': amount,
            }
            legacy = RewardClaim.objects.create(event_key='closure-legacy-claim', **fields)
            current = RewardClaim.objects.create(event_key='closure-current-claim', **fields)

            def post_credit(claim, before):
                return Transaction.objects.create(
                    wallet=wallet, tx_type=Transaction.TxType.GIFT, amount=amount,
                    balance_before=before, balance_after=before + amount,
                    remark=f'积分抽奖：{claim.name_snapshot}（权益记录 {claim.pk}）',
                )

            legacy_credit = post_credit(legacy, 0)
            current_credit = post_credit(current, amount)
            for claim in (legacy, current):
                PointFundingLot.objects.create(
                    account=account, source_key=f'reward-claim:{claim.pk}', kind='GIFT', remaining=amount,
                )
            RewardClaim.objects.filter(pk__in=[legacy.pk, current.pk]).update(completed_at=timezone.now())
            RewardClaim.objects.filter(pk=current.pk).update(balance_transaction=current_credit)

        self.enter_settlement(self.second)
        client = self.platform_client(self.scoped)

        def preflight():
            response = client.get(self.url(self.second))
            self.assertEqual(response.status_code, 200, response.data)
            obligations = response.data['data']['obligations']
            count = next(row['count'] for row in obligations['metrics'] if row['code'] == 'REWARD_CLAIMS')
            claims = [row['reference'] for row in obligations['blockers'] if row['resource'] == 'reward_claim']
            return count, claims, response.data['data']['funds']

        count, blockers, funds = preflight()
        self.assertEqual((count, blockers), (0, []))
        wallet_mismatch = {'code': 'WALLET_LOT_MISMATCH', 'resource': 'boss_account',
                           'reference': f'account:{account.pk}'}
        self.assertNotIn(wallet_mismatch, funds['blockers'])

        with store_context(self.second):
            Transaction.objects.filter(pk=legacy_credit.pk).update(remark='原流水证据缺失')
            Transaction.objects.filter(pk=current_credit.pk).update(remark=legacy_credit.remark)
        count, blockers, _funds = preflight()
        self.assertEqual((count, blockers), (None, [f'reward_claim:{legacy.pk}']))

        with store_context(self.second):
            self.assertIsNone(RewardClaim.objects.get(pk=legacy.pk).balance_transaction_id)
            self.assertEqual(RewardClaim.objects.get(pk=current.pk).balance_transaction_id, current_credit.pk)
            Transaction.objects.filter(pk=legacy_credit.pk).update(remark=legacy_credit.remark)
            Transaction.objects.filter(pk=current_credit.pk).update(remark=current_credit.remark)
            PointFundingLot.objects.filter(source_key=f'reward-claim:{legacy.pk}').update(remaining=amount - 10)
        count, blockers, funds = preflight()
        self.assertEqual((count, blockers), (0, []))
        self.assertEqual((funds['status'], funds['totals']), ('UNKNOWN', None))
        self.assertIn(wallet_mismatch, funds['blockers'])

    def test_get_has_no_business_or_audit_writes(self):
        self.enter_settlement(self.first)
        with store_context(self.first):
            account = ClubAccount.objects.create_account(
                id=807001, username='readiness-zero', account_type='BOSS',
                account_no='PILOT807001', nickname='零余额老板',
            )
            Wallet.objects.create(account=account, balance=0, frozen_amount=0)
            MemberProfile.objects.create(account=account, points_balance=0)
        audits = PlatformAuditEvent.objects.count()
        with store_context(self.first):
            outboxes = ClosureReturnOutbox.objects.count()
        with (
            CaptureQueriesContext(connections['default']) as control_queries,
            CaptureQueriesContext(connections[self.first.database_alias]) as tenant_queries,
        ):
            response = self.client.get(self.url(self.first))
        self.assertEqual(response.status_code, 200, response.content)
        data = response.data['data']
        self.assertEqual(data['status'], 'UNKNOWN')
        self.assertEqual(data['can_finalize'], False)
        self.assertEqual([row['code'] for row in data['obligations']['metrics']], list(OBLIGATION_CODES))
        counts = {row['code']: row['count'] for row in data['obligations']['metrics']}
        self.assertIsNone(counts['PAYROLL'])
        self.assertIsNone(counts['OTHER_RIGHTS'])
        writes = []
        for queries in (control_queries, tenant_queries):
            writes.extend(row['sql'] for row in queries.captured_queries
                          if row['sql'].lstrip().split(None, 1)[0].upper() in {
                              'INSERT', 'UPDATE', 'DELETE', 'CREATE', 'ALTER', 'DROP',
                          })
        self.assertEqual(writes, [])
        self.assertEqual(PlatformAuditEvent.objects.count(), audits)
        with store_context(self.first):
            self.assertEqual(ClosureReturnOutbox.objects.count(), outboxes)

    @override_settings(PAYROLL_REFUND_ACCOUNTING_ENABLED=True, PAYROLL_EVENT_BARRIER_INTEGRATION_ENABLED=True)
    @align_store_pks_method
    def test_payroll_separation_requires_the_original_same_store_payment_audit(self):
        from contextlib import nullcontext

        from console.models import AdminAuditLog
        from console.payroll_models import PayrollEventBarrier, PayrollRun, PayrollSeparationSettlement
        from console.test_payroll_late_activity import LateActivityPayrollTest

        from django.contrib.auth import get_user_model
        from django.db.models import Max

        from console.models import AdminMembership, AdminRole

        path = '/api/admin/payroll/separation-settlements/'
        reference = 'TEST-OFFLINE-SALARY-PROOF'
        aliases = {self.first.database_alias, self.second.database_alias}
        shared_operator_pk = max(
            ClubAccount.objects.using(alias).aggregate(m=Max('pk'))['m'] or 0 for alias in aliases
        ) + 50000
        shared_worker_pk = shared_operator_pk + 20000

        def settle(store, *, replay_with_string_ids=False):
            # The read regression uses the real payroll API and its middleware.
            # SQLite substitutes only the unavailable payroll row lock.
            payroll_lock = (patch('console.payroll_event_barrier.lock_payroll_events')
                            if connections[store.database_alias].vendor == 'sqlite' else nullcontext())
            with store_context(store), payroll_lock:
                if connections[store.database_alias].vendor == 'mysql':
                    self._reset_sequences(store.database_alias)
                    PayrollEventBarrier.objects.get_or_create(pk=1)
                salary = LateActivityPayrollTest()
                salary.setUp()
                # SQLite skips _reset_sequences (supports_sequence_reset=False); pin explicit
                # shared worker and operator pks on both backends so collision premises hold.
                old_worker_pk = salary.worker.pk
                new_worker = ClubAccount.objects.create(
                    pk=shared_worker_pk, username=f'sep-w-{store.database_alias}-{shared_worker_pk}',
                    password='pass1234', account_no=f'WK{shared_worker_pk}{store.pk}'[:32],
                    account_type=salary.worker.account_type, business_cycle=salary.worker.business_cycle,
                    license_membership_active=True, can_login=True, can_view=True,
                    is_active=True, is_phone_verified=True, phone='13700000001',
                )
                AdminMembership.objects.filter(account_id=old_worker_pk).update(account=new_worker)
                salary.worker = new_worker
                op_role = AdminRole.objects.create(
                    name=f'薪酬离职结清操作员{store.database_alias}',
                    code=f'sep-op-{store.database_alias}-{shared_operator_pk}',
                    permissions=['salary:view', 'salary:edit', 'salary:confirm'],
                )
                op_user = get_user_model().objects.create_user(
                    username=f'sep-op-{store.database_alias}-{shared_operator_pk}',
                    password='pass1234', role='ADMIN',
                )
                op_account = ClubAccount.objects.create(
                    pk=shared_operator_pk, username=op_user.username, password=op_user.password,
                    account_no=f'SEP{shared_operator_pk}{store.pk}'[:32],
                    account_type=ClubAccount.AccountType.STAFF, business_cycle=1,
                    license_membership_active=True, can_login=True, can_view=True,
                    is_active=True, is_phone_verified=True, phone='13600000001',
                )
                op_membership = AdminMembership.objects.create(
                    user=op_user, account=op_account, is_active=True,
                )
                op_membership.roles.add(op_role)
                salary.client = APIClient(
                    HTTP_HOST='admin.esports.club',
                    HTTP_AUTHORIZATION='Bearer ' + issue_account_tokens(op_account)[0],
                )
                salary.assign(salary.original_text)
                run = salary.confirm(salary.original_text)
                salary.worker.is_active = False
                salary.worker.save(update_fields=['is_active'])
                payload = {
                    'run_id': run['run_id'], 'account_id': salary.worker.pk,
                    'settled_fen': run['lines'][0]['total_fen'], 'all_wages_settled': True,
                    'reference': reference,
                }
                response = salary.client.post(path, payload, format='json')
                self.assertEqual(response.status_code, 200, response.data)
                self.assertGreater(payload['settled_fen'], 0)
                audit = AdminAuditLog.objects.get(path=path, method='POST', status_code=200)
                self.assertEqual(audit.request_body, payload)
                self.assertEqual((audit.resource, audit.object_id), ('payroll', ''))
                if replay_with_string_ids:
                    payload.update(run_id=str(payload['run_id']), account_id=str(payload['account_id']))
                    replay = salary.client.post(path, payload, format='json')
                    self.assertEqual(replay.status_code, 200, replay.data)
                    self.assertEqual(replay.data['data'], response.data['data'])
                    string_audit = AdminAuditLog.objects.exclude(pk=audit.pk).get(
                        path=path, method='POST', status_code=200)
                    self.assertEqual(string_audit.request_body, payload)
                    # The original form is unavailable, so only the retry can prove the receipt.
                    AdminAuditLog.objects.filter(pk=audit.pk).update(request_body={})
                    audit = string_audit
                return response.data['data']['id'], audit, run['run_id']

        first_id, first_audit, first_run_id = settle(self.first)
        second_id, second_audit, second_run_id = settle(self.second, replay_with_string_ids=True)
        self.assertEqual((second_id, second_audit.operator_account_id), (first_id, first_audit.operator_account_id))
        self.assertEqual(int(first_audit.request_body['run_id']), int(first_run_id))
        self.assertEqual(second_audit.request_body, {**first_audit.request_body,
            'run_id': str(second_run_id), 'account_id': str(first_audit.request_body['account_id'])})
        self.enter_settlement(self.first)
        self.enter_settlement(self.second)

        def snapshot(store):
            response = self.client.get(self.url(store))
            self.assertEqual(response.status_code, 200, response.data)
            data = response.data['data']
            counts = {row['code']: row['count'] for row in data['obligations']['metrics']}
            self.assertIsNone(counts['PAYROLL'])
            self.assertFalse(data['can_finalize'])
            self.assertNotContains(response, reference)
            return data

        blocker = {
            'code': 'PAYROLL_SEPARATION_RECEIPT_REVIEW',
            'resource': 'payroll_separation',
            'reference': f'payroll_separation:{second_id}',
        }
        first_before = snapshot(self.first)
        second_before = snapshot(self.second)
        self.assertNotIn(blocker, first_before['obligations']['blockers'])
        self.assertNotIn(blocker, second_before['obligations']['blockers'])

        for label, changes in (
            ('reemploy', {'request_body': {**second_audit.request_body, 'action': 'reemploy',
                                           'settlement_id': second_id, 'reason': '登记重入'}}),
            ('set_reemployment_plan', {'request_body': {**second_audit.request_body,
                'action': 'set_reemployment_plan', 'reemployment_id': 1, 'plan_id': 1, 'revision': 1}}),
            ('wrong resource', {'resource': 'other'}),
            ('wrong object', {'object_id': str(second_id)}),
        ):
            with self.subTest(audit=label):
                with store_context(self.second):
                    AdminAuditLog.objects.filter(pk=second_audit.pk).update(**changes)
                second_review = snapshot(self.second)
                with store_context(self.second):
                    AdminAuditLog.objects.filter(pk=second_audit.pk).update(
                        request_body=second_audit.request_body, resource=second_audit.resource,
                        object_id=second_audit.object_id)
                self.assertIn(blocker, second_review['obligations']['blockers'])
                self.assertEqual(snapshot(self.first)['snapshot_sha256'], first_before['snapshot_sha256'])
        self.assertEqual(snapshot(self.second)['snapshot_sha256'], second_before['snapshot_sha256'])

        body = second_audit.request_body
        account_id = body['account_id']
        for field, value in (
            ('account_id', True), ('account_id', float(account_id)), ('account_id', f'{account_id}.0'),
            ('account_id', ''), ('account_id', f'0{account_id}'), ('account_id', str(first_audit.operator_account_id)),
            ('run_id', True), ('run_id', float(body['run_id'])), ('run_id', ''),
            ('settled_fen', str(body['settled_fen'])),
        ):
            with self.subTest(field=field, value=value):
                with store_context(self.second):
                    AdminAuditLog.objects.filter(pk=second_audit.pk).update(request_body={**body, field: value})
                self.assertIn(blocker, snapshot(self.second)['obligations']['blockers'])
        with store_context(self.second):
            AdminAuditLog.objects.filter(pk=second_audit.pk).update(request_body=body)
        self.assertEqual(snapshot(self.second)['snapshot_sha256'], second_before['snapshot_sha256'])

        with store_context(self.second):
            AdminAuditLog.objects.filter(pk=second_audit.pk).update(request_body={
                **second_audit.request_body, 'settled_fen': second_audit.request_body['settled_fen'] + 1,
            })
        second_after = snapshot(self.second)
        self.assertIn(blocker, second_after['obligations']['blockers'])
        self.assertNotEqual(second_after['snapshot_sha256'], second_before['snapshot_sha256'])
        self.assertEqual(snapshot(self.first)['snapshot_sha256'], first_before['snapshot_sha256'])

        with store_context(self.second):
            AdminAuditLog.objects.filter(pk=second_audit.pk).update(request_body=second_audit.request_body)
            run = PayrollRun.objects.get(pk=second_audit.request_body['run_id'])
            PayrollRun.objects.filter(pk=run.pk).update(snapshot={**run.snapshot, 'basis': '隔离测试修改快照'})
        self.assertIn(blocker, snapshot(self.second)['obligations']['blockers'])

        with store_context(self.second):
            PayrollRun.objects.filter(pk=run.pk).update(snapshot=run.snapshot)
            PayrollSeparationSettlement.objects.filter(pk=second_id).update(reference='')
            AdminAuditLog.objects.filter(pk=second_audit.pk).update(request_body={
                **second_audit.request_body, 'reference': '',
            })
        self.assertIn(blocker, snapshot(self.second)['obligations']['blockers'])
        self.assertEqual(snapshot(self.first)['snapshot_sha256'], first_before['snapshot_sha256'])

    def test_same_account_id_and_changed_clearance_are_isolated_between_stores(self):
        self.enter_settlement(self.first)
        self.enter_settlement(self.second)

        def snapshot(store):
            response = self.client.get(self.url(store))
            self.assertEqual(response.status_code, 200, response.content)
            return response.data['data']

        def add_boss(store):
            with store_context(store):
                account = ClubAccount.objects.create_account(
                    id=807001, username='same-id-readiness', account_type='BOSS',
                    account_no='PILOT807001', nickname='隔离账号',
                )
                Wallet.objects.create(account=account, balance=0, frozen_amount=0)
                MemberProfile.objects.create(account=account, points_balance=0)

        add_boss(self.first)
        first_before, second_before = snapshot(self.first), snapshot(self.second)
        add_boss(self.second)
        first_after, second_after = snapshot(self.first), snapshot(self.second)
        self.assertEqual(first_before['funds']['account_count'], second_after['funds']['account_count'])
        self.assertEqual(first_before['snapshot_sha256'], first_after['snapshot_sha256'])
        self.assertNotEqual(second_before['snapshot_sha256'], second_after['snapshot_sha256'])
        self.assertEqual(second_after['funds']['account_count'], second_before['funds']['account_count'] + 1)
        self.assertFalse(first_after['can_finalize'])
        self.assertFalse(second_after['can_finalize'])

    def test_unknown_withdrawal_blocks_latest_snapshot_and_preflight_never_writes(self):
        self.enter_settlement(self.first)
        url = self.url(self.first)
        before = self.client.get(url)
        self.assertEqual(before.status_code, 200, before.content)
        with store_context(self.first):
            provider = ClubAccount.objects.create_account(
                username='readiness-unknown-withdrawal', account_type='PROVIDER',
                account_no='PILOT809100', nickname='隔离陪玩',
            )
            withdrawal = WithdrawRequest.objects.create(
                account=provider, amount=100, tax_amount=0, payee_method='WECHAT',
                payee_account='synthetic-private-account', payee_name='synthetic-private-name',
                status=WithdrawRequest.Status.PAYMENT_UNKNOWN,
            )
        audits = PlatformAuditEvent.objects.count()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.data['data']
        self.assertFalse(data['can_finalize'])
        self.assertIn('BUSINESS_OBLIGATIONS', data['blocking_reasons'])
        counts = {row['code']: row['count'] for row in data['obligations']['metrics']}
        self.assertEqual(counts['WITHDRAWALS'], 1)
        self.assertNotEqual(data['snapshot_sha256'], before.data['data']['snapshot_sha256'])
        self.assertNotIn('synthetic-private', str(data))

        stale_confirmation = self.client.post(url, {
            'snapshot_sha256': before.data['data']['snapshot_sha256'], 'confirm': True,
        }, format='json')
        self.assertEqual(stale_confirmation.status_code, 405, stale_confirmation.content)
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, self.first.Status.ACTIVE)
        self.assertEqual(PlatformAuditEvent.objects.count(), audits)
        with store_context(self.first):
            withdrawal.refresh_from_db()
            self.assertEqual(withdrawal.status, WithdrawRequest.Status.PAYMENT_UNKNOWN)

    def test_tag_claim_delivery_clears_only_the_own_store_obligation(self):
        from club_accounts.services import get_or_create_account_for_legacy_user
        from engagement.models import MemberTag, PointLedger, RewardClaim, RewardItem
        from orders.tests.factories import make_console_user

        claim_id, account_id = 809122, 809121
        own_tag = '兴安隔离权益'
        tag_key = f'claim:{claim_id}:tag'
        neighbor_tag = '声浪隔离权益'
        for store, tag in ((self.first, neighbor_tag), (self.second, own_tag)):
            with store_context(store):
                account = ClubAccount.objects.create_account(
                    id=account_id, username='closure-tag-owner', account_type='BOSS', account_no='PILOT809121',
                )
                Wallet.objects.create(account=account)
                MemberProfile.objects.create(account=account, points_balance=0)
                reward = RewardItem.objects.create(code='closure-tag', name='隔离标签权益', kind='TAG', point_cost=10)
                event_key = f'redeem:{account_id}:{account.business_cycle}:closure-tag'
                PointLedger.objects.create(account=account, event_key=event_key, kind='REDEMPTION',
                                           amount=-1000, balance_after=0, remark='隔离原兑换')
                RewardClaim.objects.create(
                    id=claim_id, account=account, reward=reward, event_key=event_key, name_snapshot=reward.name,
                    kind_snapshot=reward.kind, points_spent=10, details={'tag': tag},
                )
            self.enter_settlement(store)

        def delivery_client(store):
            with store_context(store):
                user = make_console_user(['engagement:fulfill'])
                operator = get_or_create_account_for_legacy_user(user)
                user.admin_membership.account = operator
                user.admin_membership.save(update_fields=['account'])
                token, _ = issue_account_tokens(operator)
            return operator, APIClient(HTTP_HOST='admin.esports.club', HTTP_AUTHORIZATION='Bearer ' + token)

        operator, staff = delivery_client(self.second)
        finance = self.platform_client(self.finance)

        def preflight(store):
            response = finance.get(self.url(store))
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response['Cache-Control'], 'no-store')
            data = response.data['data']
            counts = {row['code']: row['count'] for row in data['obligations']['metrics']}
            self.assertEqual((data['status'], data['complete'], data['can_finalize']), ('UNKNOWN', False, False))
            self.assertIsNone(counts['OTHER_RIGHTS'])
            self.assertNotIn(own_tag, str(data))
            return data['snapshot_sha256'], counts['REWARD_CLAIMS'], data['obligations']['blockers']

        blocker = {'code': 'REWARD_CLAIMS_OUTSTANDING', 'resource': 'reward_claim',
                   'reference': f'reward_claim:{claim_id}'}
        neighbor = preflight(self.first)
        initial = preflight(self.second)
        for result in (neighbor, initial):
            self.assertEqual(result[1], 1)
            self.assertIn(blocker, result[2])

        process = f'/api/admin/club-claims/{claim_id}/process/'
        delivery = {'status': 'COMPLETED', 'expected_status': 'PENDING', 'expected_details': {'tag': own_tag},
                    'note': '隔离审核通过并发放'}
        denied = staff.post(process, delivery, format='json')
        self.assertEqual(denied.status_code, 400, denied.data)
        self.assertEqual(preflight(self.second), initial)
        with store_context(self.second):
            self.assertFalse(MemberTag.objects.filter(event_key=tag_key).exists())

        done = staff.post(process, {**delivery, 'tag_reviewed': True}, format='json')
        self.assertEqual(done.status_code, 200, done.data)
        with store_context(self.second):
            claim = RewardClaim.objects.get(pk=claim_id)
            tag = MemberTag.objects.get(account_id=account_id, event_key=tag_key)
            self.assertEqual((claim.status, claim.operator_id, tag.reviewed_by_id, tag.title),
                             ('COMPLETED', operator.pk, operator.pk, own_tag))
            self.assertIsNotNone(claim.completed_at)
            self.assertIsNotNone(tag.reviewed_at)
        cleared = preflight(self.second)
        self.assertNotEqual(cleared[0], initial[0])
        self.assertEqual(cleared[1], 0)
        self.assertNotIn(blocker, cleared[2])
        self.assertEqual(preflight(self.first), neighbor)

        def unavailable_claims(execute, sql, params, many, context):
            if sql.lstrip().upper().startswith('SELECT') and 'engagement_rewardclaim' in sql.lower():
                raise DatabaseError('隔离权益凭证读取失败')
            return execute(sql, params, many, context)

        with connections[self.second.database_alias].execute_wrapper(unavailable_claims):
            unreadable = preflight(self.second)
        self.assertIsNone(unreadable[1])
        self.assertIn('REWARD_CLAIMS_READ_FAILED', {row['code'] for row in unreadable[2]})
        with store_context(self.first):
            self.assertEqual(RewardClaim.objects.get(pk=claim_id).status, 'PENDING')
            self.assertFalse(MemberTag.objects.filter(event_key=tag_key).exists())

        _, neighbor_staff = delivery_client(self.first)
        delivered = neighbor_staff.post(process, {
            **delivery, 'expected_details': {'tag': neighbor_tag}, 'tag_reviewed': True,
        }, format='json')
        self.assertEqual(delivered.status_code, 200, delivered.data)
        neighbor_cleared = preflight(self.first)
        self.assertEqual(neighbor_cleared[1], 0)
        self.assertNotIn(blocker, neighbor_cleared[2])

        for invalid, original in (
            ({'event_key': 'detached-closure-tag'}, {'event_key': tag_key}),
            ({'account_id': operator.pk}, {'account_id': account_id}),
            ({'reviewed_at': None}, {'reviewed_at': tag.reviewed_at}),
            ({'reviewed_by_id': None}, {'reviewed_by_id': operator.pk}),
            ({'title': '错误交付标签'}, {'title': own_tag}),
        ):
            with self.subTest(evidence=tuple(invalid)):
                with store_context(self.second):
                    MemberTag.objects.filter(pk=tag.pk).update(**invalid)
                try:
                    unproven = preflight(self.second)
                    self.assertIsNone(unproven[1])
                    self.assertIn(blocker, unproven[2])
                    self.assertNotEqual(unproven[0], cleared[0])
                    self.assertEqual(preflight(self.first), neighbor_cleared)
                finally:
                    with store_context(self.second):
                        MemberTag.objects.filter(pk=tag.pk).update(**original)

        with store_context(self.second):
            RewardClaim.objects.filter(pk=claim_id).update(completed_at=None)
        self.assertIsNone(preflight(self.second)[1])
        with store_context(self.second):
            claim.refresh_from_db()
            wallet = Wallet.objects.get(account_id=account_id)
            self.assertEqual((claim.status, wallet.balance, wallet.frozen_amount), ('COMPLETED', 0, 0))
            self.assertEqual(PointLedger.objects.filter(account_id=account_id).count(), 1)
