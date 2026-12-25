"""SA02-a closure non-principal asset disposal and store closeout attestations."""
from datetime import date, datetime, timedelta, timezone as datetime_timezone
import hashlib
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from club_accounts.models import ClubAccount
from console.payroll_models import PayrollRun, SalaryActivity
from engagement.models import (
    MemberBenefitGrant, MemberProfile, PointFundingLot, PointLedger, VipTier,
)
from orders.tests.factories import make_boss_type
from stores.closure_clock import CLOCK_SOURCE, ControlClockEvidence
from stores.closure_obligations import closure_obligation_readiness
from stores.context import resolve_store, store_context
from stores.models import PlatformAccount, PlatformAuditEvent, PlatformRoleGrant, Store
from stores.platform_auth import issue_tokens
from stores.platform_closure_readiness import settlement_readiness
from stores.tests_hosts import xinan_store
from wallet.closure_settlement_readiness import build_closure_funds_readiness
from wallet.models import (
    BossCard, PrepaidCardProduct, RechargeRecord, StoreCardRefundCase, StoreClosureAssetDisposal,
    StoreClosureBenefitGrantDisposal, StoreClosurePayrollConfirmation,
    StoreClosureRightsConfirmation, Transaction, Wallet, WeChatRechargeIntent,
)
from wallet.store_card_refund_case import record_card_refund_payment


PROOF = hashlib.sha256(b'closure-asset-proof').hexdigest()


@override_settings(
    PLATFORM_IDENTITY_ENABLED=True,
    LEGACY_FORCE_AUTH_COMPAT=False,
    ALLOWED_HOSTS=['*'],
    STORE_HOST_BINDINGS={
        'sl.esports.club': 'shenglang', 'xa.esports.club': 'xinan',
        'testserver': 'shenglang',
    },
)
class ClosureAssetDisposalTests(TransactionTestCase):
    databases = {'default', 'store_b'}
    if settings.ISOLATED_CONTROL_PLANE and 'store_a' in settings.DATABASES:
        databases.add('store_a')

    def setUp(self):
        self.enterContext(override_settings(
            MEDIA_ROOT=self.enterContext(TemporaryDirectory(prefix='pilot-sa02-assets-')),
        ))
        if settings.ISOLATED_CONTROL_PLANE and 'store_a' in self.databases:
            self.first, self.second = [
                Store.objects.update_or_create(slug=slug, defaults={
                    'database_alias': alias, 'name': name, 'status': Store.Status.ACTIVE,
                    'initialized_at': datetime.now(datetime_timezone.utc),
                })[0] for slug, alias, name in (
                    ('shenglang', 'store_a', '声浪电竞'), ('xinan', 'store_b', '兴安电竞'),
                )
            ]
        else:
            self.first, self.second = resolve_store(), xinan_store()
        self.first.status = Store.Status.ACTIVE
        self.first.save(update_fields=['status', 'updated_at'])
        self.super = self.actor('asset-super', 'SUPER_ADMIN', '*', '13800009101')
        self.finance = self.actor('asset-finance', 'FINANCE', '*', '13800009102')
        self.viewer = self.actor('asset-viewer', 'ORDER_VIEWER', '*', '13800009103')
        self.client = self.platform_client(self.super)
        self.finance_client = self.platform_client(self.finance)
        self.viewer_client = self.platform_client(self.viewer)
        self.now = datetime(2026, 11, 1, 4, 0, tzinfo=datetime_timezone.utc)
        patcher = patch('stores.closure.read_control_clock', side_effect=lambda: ControlClockEvidence(
            self.now, CLOCK_SOURCE, 'sqlite-test:default',
        ))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sequence = 0

    def actor(self, username, role, scope, phone):
        account = PlatformAccount.objects.create(
            username=username, nickname=username, phone=phone, is_phone_verified=True,
        )
        PlatformRoleGrant.objects.create(account=account, role=role, scope_slug=scope)
        return account

    def platform_client(self, actor, host='admin.esports.club'):
        token, _ = issue_tokens(actor, 'SMS', actor.phone)
        return APIClient(HTTP_HOST=host, HTTP_AUTHORIZATION='Bearer ' + token)

    def boss(self, pk, username, nickname='隔离老板'):
        return ClubAccount.objects.create_account(
            id=pk, username=username, account_type='BOSS', account_no=f'PILOT{pk}', nickname=nickname,
        )

    def points(self, account, amount):
        MemberProfile.objects.create(account=account, points_balance=amount)
        if amount:
            PointLedger.objects.create(
                account=account, event_key=f'asset-test:points:{account.pk}', kind='TEST',
                amount=amount, balance_after=amount, remark='闭店资产处置测试积分',
            )

    def verified_recharge(self, store, account, wallet, amount, *, gift=0):
        self.sequence += 1
        trade_no = f'{store.slug}-asset-cash-{account.pk}-{self.sequence}'
        record = RechargeRecord.objects.create(
            account=account, account_business_cycle=account.business_cycle,
            amount=amount, gift_amount=gift, trade_no=trade_no,
            receipt_key=hashlib.sha256(trade_no.casefold().encode()).hexdigest(),
            proof_image='recharges/closure-asset-proof.jpg',
            bonus_snapshot={
                'amount': amount, 'gift_amount': gift, 'remaining': amount,
                'matches': [], 'version': '0' * 64, 'points_rule': 'VIP_AT_PAYMENT',
            },
        )
        before = wallet.balance
        recharge_tx = Transaction.objects.create(
            wallet=wallet, tx_type='TOPUP', amount=amount, status='SUCCESS',
            balance_before=before, balance_after=before + amount,
            remark='闭店资产处置真实充值夹具',
        )
        gift_tx = None
        if gift:
            gift_tx = Transaction.objects.create(
                wallet=wallet, tx_type='GIFT', amount=gift, status='SUCCESS',
                balance_before=before + amount, balance_after=before + amount + gift,
                remark='闭店资产处置真实赠送夹具',
            )
        record.recharge_tx, record.gift_tx = recharge_tx, gift_tx
        record.save(update_fields=['recharge_tx', 'gift_tx'])
        wallet.balance += amount + gift
        wallet.total_recharge += amount
        wallet.total_gift += gift
        wallet.save(update_fields=['balance', 'total_recharge', 'total_gift'])
        return PointFundingLot.objects.create(
            account=account, source_key=f'recharge:{record.pk}', kind='RECHARGE',
            remaining=amount + gift, gift_remaining=gift,
        )

    def enter_settlement(self, store):
        started = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure',
            {'reason_category': 'OPERATOR_REQUEST', 'reason': '闭店资产处置测试',
             'client_request_id': f'asset-closure-{store.slug}'}, format='json',
        )
        self.assertEqual(started.status_code, 201, started.content)
        self.now += timedelta(days=31)
        confirmed = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure/confirm-expiry',
            {'reason': '公示已满三十天', 'client_request_id': f'asset-expiry-{store.slug}'}, format='json',
        )
        self.assertEqual(confirmed.status_code, 201, confirmed.content)

    def url(self, store, suffix=''):
        return f'/api/admin/platform/store-management/{store.pk}/closure/asset-disposals{suffix}'

    def dispose(self, store, body, *, client=None):
        return (client or self.client).post(self.url(store, '/dispose'), body, format='json')

    def confirm_payroll(self, store, request_id, *, proof=PROOF, reason='核实全部工资已结清'):
        return self.client.post(self.url(store, '/confirm-payroll'), {
            'reason': reason, 'proof_sha256': proof, 'client_request_id': request_id,
        }, format='json')

    def confirm_rights(self, store, request_id, *, proof=PROOF, reason='逐项核对其他权益并结清'):
        return self.client.post(self.url(store, '/confirm-rights'), {
            'reason': reason, 'proof_sha256': proof, 'client_request_id': request_id,
        }, format='json')

    def funds(self, store):
        return build_closure_funds_readiness(store)['funds']

    def obligations(self, store):
        with store_context(store):
            return closure_obligation_readiness(store)

    def codes(self, result):
        return [row['code'] for row in result['blockers']]

    def test_principal_with_gift_and_points_clears_funds_and_obligations_after_disposal(self):
        store = self.first
        with store_context(store):
            boss = self.boss(810001, 'asset-core-boss')
            wallet = Wallet.objects.create(account=boss, balance=0)
            self.verified_recharge(store, boss, wallet, 8000, gift=1000)
            self.points(boss, 321)
        self.enter_settlement(store)
        self.assertIn('NON_PRINCIPAL_BALANCE', self.codes(self.funds(store)))

        disposed = self.dispose(store, {
            'account_id': boss.pk, 'business_cycle': boss.business_cycle,
            'reason': '按 SA02 处置赠送余额与积分', 'client_request_id': 'asset-core-dispose',
        })
        self.assertEqual(disposed.status_code, 201, disposed.content)
        data = disposed.data['data']
        self.assertEqual(
            (data['gift_units'], data['points_before'], data['points_after'],
             data['wallet_before_units'], data['wallet_after_units']),
            (1000, 321, 0, 9000, 8000),
        )
        self.assertIsNotNone(data['gift_transaction_id'])
        self.assertIsNotNone(data['point_ledger_id'])
        with store_context(store):
            wallet.refresh_from_db()
            lot = PointFundingLot.objects.get(account=boss)
            self.assertEqual((wallet.balance, lot.remaining, lot.gift_remaining), (8000, 8000, 0))
            self.assertEqual(MemberProfile.objects.get(account=boss).points_balance, 0)
            gift_tx = Transaction.objects.get(pk=data['gift_transaction_id'])
            self.assertEqual(
                (gift_tx.tx_type, gift_tx.amount, gift_tx.balance_before, gift_tx.balance_after),
                ('ADJUST', -1000, 9000, 8000),
            )
            self.assertIn('CLOSURE_GIFT_WRITE_OFF', gift_tx.remark)
            ledger = PointLedger.objects.get(pk=data['point_ledger_id'])
            self.assertEqual((ledger.amount, ledger.balance_after, ledger.kind), (-321, 0, 'CLOSURE_ASSET_DISPOSAL'))

        prepared = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure/returns/prepare',
            {'account_id': boss.pk, 'business_cycle': boss.business_cycle,
             'expected_wallet_units': 8000, 'expected_principal_units': 8000,
             'client_request_id': 'asset-core-prepare'}, format='json',
        )
        self.assertEqual(prepared.status_code, 201, prepared.content)
        case_id = prepared.data['data']['case_id']
        paid = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure/returns/{case_id}/record-payment',
            {'amount_fen': 8000, 'external_reference': 'OFFLINE-ASSET-CORE-0001',
             'proof_sha256': PROOF, 'occurred_at': '2026-11-25T02:00:00+00:00',
             'client_request_id': 'asset-core-payment'}, format='json',
        )
        self.assertEqual(paid.status_code, 200, paid.content)
        self.assertEqual(paid.data['data']['fee_fen'], 0)
        self.assertEqual(self.funds(store)['status'], 'CLEAR')
        self.assertEqual(self.obligations(store)['status'], 'UNKNOWN')

        payroll = self.confirm_payroll(store, 'asset-core-payroll')
        self.assertEqual(payroll.status_code, 201, payroll.content)
        rights = self.confirm_rights(store, 'asset-core-rights')
        self.assertEqual(rights.status_code, 201, rights.content)

        funds = self.funds(store)
        self.assertEqual((funds['status'], funds['complete'], funds['blockers']), ('CLEAR', True, []))
        obligations = self.obligations(store)
        self.assertEqual(
            (obligations['complete'], obligations['status'], obligations['blockers']),
            (True, 'CLEAR', []),
        )
        counts = {row['code']: row['count'] for row in obligations['metrics']}
        self.assertEqual((counts['PAYROLL'], counts['OTHER_RIGHTS']), (0, 0))
        combined = settlement_readiness(store)
        self.assertTrue(combined['complete'])
        self.assertFalse(combined['can_finalize'])
        self.assertEqual((combined['funds']['status'], combined['obligations']['status']), ('CLEAR', 'CLEAR'))
        store.refresh_from_db()
        self.assertEqual(store.status, Store.Status.ACTIVE)
        with store_context(store):
            boss.refresh_from_db()
            self.assertEqual(boss.business_cycle, 1)
            self.assertTrue(boss.license_membership_active)

        overview = self.finance_client.get(self.url(store) + f'?account_id={boss.pk}')
        self.assertEqual(overview.status_code, 200, overview.content)
        row = overview.data['data']['accounts'][0]
        self.assertEqual((row['gift_units'], row['points_hundredths'], row['wallet_units'],
                          row['needs_disposal'], row['wallet_lot_matched']), (0, 0, 0, False, True))
        self.assertIsNotNone(overview.data['data']['payroll_confirmation'])
        self.assertIsNotNone(overview.data['data']['rights_confirmation'])

    def test_principal_paid_before_nonprincipal_disposal_still_clears(self):
        store = self.first
        with store_context(store):
            boss = self.boss(810011, 'asset-reverse-order-boss')
            wallet = Wallet.objects.create(account=boss, balance=0)
            self.verified_recharge(store, boss, wallet, 8000, gift=1000)
            self.points(boss, 200)
        self.enter_settlement(store)
        prepared = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure/returns/prepare',
            {'account_id': boss.pk, 'business_cycle': boss.business_cycle,
             'expected_wallet_units': 9000, 'expected_principal_units': 8000,
             'client_request_id': 'asset-reverse-prepare'}, format='json',
        )
        self.assertEqual(prepared.status_code, 201, prepared.content)
        case_id = prepared.data['data']['case_id']
        paid = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/closure/returns/{case_id}/record-payment',
            {'amount_fen': 8000, 'external_reference': 'OFFLINE-ASSET-REVERSE-0001',
             'proof_sha256': PROOF, 'occurred_at': '2026-11-25T02:00:00+00:00',
             'client_request_id': 'asset-reverse-payment'}, format='json',
        )
        self.assertEqual(paid.status_code, 200, paid.content)
        paid_funds = self.funds(store)
        self.assertIn('PAID_WITH_NEW_BALANCE', self.codes(paid_funds))
        self.assertIn('NON_PRINCIPAL_BALANCE', self.codes(paid_funds))

        disposed = self.dispose(store, {
            'account_id': boss.pk, 'business_cycle': boss.business_cycle,
            'reason': '本金返还后继续处置赠送与积分', 'client_request_id': 'asset-reverse-dispose',
        })
        self.assertEqual(disposed.status_code, 201, disposed.content)
        self.assertEqual(
            (disposed.data['data']['gift_units'], disposed.data['data']['wallet_after_units']),
            (1000, 0),
        )
        funds = self.funds(store)
        self.assertEqual((funds['status'], funds['blockers']), ('CLEAR', []))

    def test_gift_partial_disposal_and_new_balance_reblock(self):
        store = self.first
        with store_context(store):
            boss = self.boss(810002, 'asset-gift-boss')
            wallet = Wallet.objects.create(account=boss, balance=1000)
            PointFundingLot.objects.create(
                account=boss, source_key='asset:gift-only', kind='GIFT', remaining=1000,
            )
            MemberProfile.objects.create(account=boss, points_balance=-50)
            PointLedger.objects.create(
                account=boss, event_key='asset-test:points:negative', kind='TEST',
                amount=-50, balance_after=-50, remark='闭店资产处置测试负积分',
            )
        self.enter_settlement(store)
        self.assertIn('NON_PRINCIPAL_BALANCE', self.codes(self.funds(store)))

        partial = self.dispose(store, {
            'account_id': boss.pk, 'business_cycle': boss.business_cycle,
            'gift_action': 'NONE', 'points_action': 'CLEAR',
            'reason': '只处置负积分，保留赠送待处理', 'client_request_id': 'asset-gift-partial',
        })
        self.assertEqual(partial.status_code, 201, partial.content)
        self.assertEqual(
            (partial.data['data']['gift_units'], partial.data['data']['points_before'],
             partial.data['data']['points_after']),
            (0, -50, 0),
        )
        self.assertIn('NON_PRINCIPAL_BALANCE', self.codes(self.funds(store)))
        with store_context(store):
            self.assertEqual(Wallet.objects.get(account=boss).balance, 1000)
            self.assertEqual(MemberProfile.objects.get(account=boss).points_balance, 0)

        full = self.dispose(store, {
            'account_id': boss.pk, 'business_cycle': boss.business_cycle,
            'reason': '作废核销全部赠送余额', 'client_request_id': 'asset-gift-full',
        })
        self.assertEqual(full.status_code, 201, full.content)
        self.assertEqual(full.data['data']['gift_units'], 1000)
        self.assertEqual(self.funds(store)['status'], 'CLEAR')

        with store_context(store):
            PointFundingLot.objects.create(
                account=boss, source_key='asset:gift-new', kind='GIFT', remaining=500,
            )
            wallet = Wallet.objects.get(account=boss)
            Transaction.objects.create(
                wallet=wallet, tx_type='GIFT', amount=500, status='SUCCESS',
                balance_before=0, balance_after=500, remark='处置后新增加赠送余额',
            )
            Wallet.objects.filter(pk=wallet.pk).update(balance=500)
        blocked = self.funds(store)
        self.assertEqual(blocked['status'], 'BLOCKED')
        self.assertIn('NON_PRINCIPAL_BALANCE', self.codes(blocked))

    def test_compensation_cash_write_off_proofs_tail_and_reference_uniqueness(self):
        store = self.first
        with store_context(store):
            cash_boss = self.boss(810003, 'asset-comp-cash')
            Wallet.objects.create(account=cash_boss, balance=500)
            PointFundingLot.objects.create(
                account=cash_boss, source_key='asset:comp:cash', kind='COMPENSATION', remaining=500,
            )
            self.points(cash_boss, 0)
            second_cash = self.boss(810004, 'asset-comp-cash-2')
            Wallet.objects.create(account=second_cash, balance=500)
            PointFundingLot.objects.create(
                account=second_cash, source_key='asset:comp:cash2', kind='COMPENSATION', remaining=500,
            )
            self.points(second_cash, 0)
            writeoff = self.boss(810005, 'asset-comp-writeoff')
            Wallet.objects.create(account=writeoff, balance=700)
            PointFundingLot.objects.create(
                account=writeoff, source_key='asset:comp:wo', kind='COMPENSATION', remaining=700,
            )
            self.points(writeoff, 0)
            tail_boss = self.boss(810006, 'asset-comp-tail')
            Wallet.objects.create(account=tail_boss, balance=15, coin_units_per_coin=100)
            PointFundingLot.objects.create(
                account=tail_boss, source_key='asset:comp:tail', kind='COMPENSATION', remaining=15,
                coin_units_per_coin=100,
            )
            self.points(tail_boss, 0)
        self.enter_settlement(store)

        base = {
            'account_id': cash_boss.pk, 'business_cycle': cash_boss.business_cycle,
            'compensation_mode': 'CASH', 'reason': '赔付余额线下现金实付结清',
            'client_request_id': 'asset-comp-cash-1',
        }
        cash_fields = {
            'amount_fen': 500, 'external_reference': 'BANK-COMP-0001',
            'proof_sha256': PROOF, 'occurred_at': '2026-11-25T02:00:00+00:00',
        }
        self.assertEqual(self.dispose(store, {**base, **cash_fields, 'proof_sha256': 'bad'}).status_code, 400)
        self.assertEqual(
            self.dispose(store, {**base, **cash_fields, 'amount_fen': 499}).status_code, 409,
        )
        self.assertEqual(
            self.dispose(store, {
                'account_id': cash_boss.pk, 'business_cycle': cash_boss.business_cycle,
                'compensation_mode': 'CASH', 'reason': '缺凭证', 'client_request_id': 'asset-comp-missing',
            }).status_code, 400,
        )
        ok = self.dispose(store, {**base, **cash_fields})
        self.assertEqual(ok.status_code, 201, ok.content)
        data = ok.data['data']
        self.assertEqual(
            (data['compensation_units'], data['compensation_fen'], data['compensation_tail_hundredths']),
            (500, 500, 0),
        )
        with store_context(store):
            self.assertEqual(Wallet.objects.get(account=cash_boss).balance, 0)
            self.assertEqual(PointFundingLot.objects.get(account=cash_boss).remaining, 0)
            tx = Transaction.objects.get(pk=data['compensation_transaction_id'])
            self.assertEqual(
                (tx.tx_type, tx.amount, tx.balance_before, tx.balance_after),
                ('ADJUST', -500, 500, 0),
            )
            self.assertIn('CLOSURE_COMPENSATION_CASH', tx.remark)
            self.assertEqual(tx.external_tx_id, data['external_reference_sha256'])
            audit = PlatformAuditEvent.objects.get(action='closure_asset.disposed', target_id=data['id'])
            self.assertEqual((audit.account_id, audit.target_store_slug), (self.super.pk, store.slug))

        duplicate = self.dispose(store, {
            **base, **cash_fields, 'account_id': second_cash.pk,
            'business_cycle': second_cash.business_cycle, 'client_request_id': 'asset-comp-cash-2',
        })
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.data['errorCode'], 'CLOSURE_ASSET_REFERENCE_CONFLICT')

        replay = self.dispose(store, {**base, **cash_fields})
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(replay.data['data']['id'], data['id'])
        conflict = self.dispose(store, {**base, **cash_fields, 'reason': '同号不同内容'})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')

        write_off = self.dispose(store, {
            'account_id': writeoff.pk, 'business_cycle': writeoff.business_cycle,
            'compensation_mode': 'WRITE_OFF', 'reason': '赔付余额按原约定确认核销',
            'client_request_id': 'asset-comp-writeoff-1',
        })
        self.assertEqual(write_off.status_code, 201, write_off.content)
        write_data = write_off.data['data']
        self.assertEqual(
            (write_data['compensation_units'], write_data['compensation_fen'],
             write_data['external_reference_masked'], write_data['proof_sha256'],
             write_data['offline_occurred_at']),
            (700, 0, '', '', None),
        )
        with store_context(store):
            self.assertEqual(Wallet.objects.get(account=writeoff).balance, 0)
            tx = Transaction.objects.get(pk=write_data['compensation_transaction_id'])
            self.assertIn('CLOSURE_COMPENSATION_WRITE_OFF', tx.remark)
            self.assertEqual(tx.external_tx_id, '')
            row = StoreClosureAssetDisposal.objects.get(pk=write_data['id'])
            self.assertEqual(row.snapshot_before['wallet_units'], 700)
            self.assertEqual(row.snapshot_after['wallet_units'], 0)
            self.assertEqual(row.compensation_fen, 0)

        tail = self.dispose(store, {
            'account_id': tail_boss.pk, 'business_cycle': tail_boss.business_cycle,
            'compensation_mode': 'CASH', 'amount_fen': 1,
            'external_reference': 'BANK-COMP-TAIL-1', 'proof_sha256': PROOF,
            'occurred_at': '2026-11-25T02:00:00+00:00', 'reason': '赔付尾额归店',
            'client_request_id': 'asset-comp-tail-1',
        })
        self.assertEqual(tail.status_code, 201, tail.content)
        self.assertEqual(
            (tail.data['data']['compensation_fen'], tail.data['data']['compensation_tail_hundredths']),
            (1, 5),
        )

    def test_payroll_confirmation_requires_zero_items_and_reblocks_new_activity(self):
        store = self.first
        with store_context(store):
            staff = ClubAccount.objects.create_account(
                id=810010, username='asset-payroll-staff', account_type='STAFF',
                account_no='PILOT810010', nickname='隔离员工',
            )
            activity = SalaryActivity.objects.create(
                kind='EXAM', account=staff, source_key='asset-payroll-api-unsettled-1',
                performed_at=timezone.now(), reason='尚未确认工资的考试记录', created_by=staff,
            )
        self.enter_settlement(store)
        blocked = self.obligations(store)
        counts = {row['code']: row['count'] for row in blocked['metrics']}
        self.assertIsNone(counts['PAYROLL'])
        self.assertIn('PAYROLL_ACTIVITY_UNSETTLED', self.codes(blocked))
        refused = self.confirm_payroll(store, 'asset-payroll-refused-1')
        self.assertEqual(refused.status_code, 409, refused.content)

        with store_context(store):
            PayrollRun.objects.create(
                month=date(2026, 12, 1), fingerprint='c' * 64, confirmed_by=staff,
                snapshot={'month': '2026-12', 'can_confirm': True, 'lines': [],
                          'activity_ids': [activity.pk]},
            )
        confirmed = self.confirm_payroll(store, 'asset-payroll-ok')
        self.assertEqual(confirmed.status_code, 201, confirmed.content)
        self.assertEqual(confirmed.data['data']['platform_actor_id'], str(self.super.pk))
        self.assertEqual(confirmed.data['data']['clock_source'], CLOCK_SOURCE)
        cleared = self.obligations(store)
        counts = {row['code']: row['count'] for row in cleared['metrics']}
        self.assertEqual(counts['PAYROLL'], 0)
        self.assertNotIn('PAYROLL_UNVERIFIABLE', self.codes(cleared))
        with store_context(store):
            self.assertEqual(StoreClosurePayrollConfirmation.objects.count(), 1)

        with store_context(store):
            SalaryActivity.objects.create(
                kind='EXAM', account=staff, source_key='asset-payroll-api-unsettled-2',
                performed_at=timezone.now(), reason='确认后新增未结工资记录', created_by=staff,
            )
        reblocked = self.obligations(store)
        counts = {row['code']: row['count'] for row in reblocked['metrics']}
        self.assertEqual(counts['PAYROLL'], 1)
        self.assertIn('PAYROLL_ACTIVITY_UNSETTLED', self.codes(reblocked))
        self.assertEqual(self.confirm_payroll(store, 'asset-payroll-refused-2').status_code, 409)

    def test_payroll_confirmation_reblocks_modified_covered_activity_and_recovers(self):
        store = self.first
        with store_context(store):
            staff = ClubAccount.objects.create_account(
                id=810060, username='asset-payroll-change-staff', account_type='STAFF',
                account_no='PILOT810060', nickname='隔离工资变更员工',
            )
            activity = SalaryActivity.objects.create(
                kind='EXAM', account=staff, source_key='asset-payroll-change-1',
                performed_at=timezone.now(), reason='已确认工资活动', created_by=staff,
                source_snapshot={'late_compensation': {'amount_fen': 5000}, 'note': 'original'},
            )
            PayrollRun.objects.create(
                month=date(2026, 12, 1), fingerprint='d' * 64, confirmed_by=staff,
                snapshot={'month': '2026-12', 'can_confirm': True, 'lines': [],
                          'activity_ids': [activity.pk]},
            )
        self.enter_settlement(store)
        confirmed = self.confirm_payroll(store, 'asset-payroll-change-confirm')
        self.assertEqual(confirmed.status_code, 201, confirmed.content)
        with store_context(store):
            stored = StoreClosurePayrollConfirmation.objects.get(pk=confirmed.data['data']['id'])
            fingerprints = stored.snapshot_before['activity_fingerprints']
            self.assertEqual(set(fingerprints), {str(activity.pk)})
            self.assertRegex(fingerprints[str(activity.pk)], r'^[0-9a-f]{64}$')
        cleared = self.obligations(store)
        counts = {row['code']: row['count'] for row in cleared['metrics']}
        self.assertEqual(counts['PAYROLL'], 0)
        self.assertNotIn('PAYROLL_UNVERIFIABLE', self.codes(cleared))

        with store_context(store):
            SalaryActivity.objects.filter(pk=activity.pk).update(
                source_snapshot={'late_compensation': {'amount_fen': 9000}, 'note': 'original'},
            )
        amount_changed = self.obligations(store)
        counts = {row['code']: row['count'] for row in amount_changed['metrics']}
        self.assertGreater(counts['PAYROLL'], 0)
        self.assertIn('PAYROLL_ACTIVITY_CHANGED', self.codes(amount_changed))

        with store_context(store):
            SalaryActivity.objects.filter(pk=activity.pk).update(
                source_snapshot={'late_compensation': {'amount_fen': 5000}, 'note': 'original'},
                is_void=True,
            )
        state_changed = self.obligations(store)
        counts = {row['code']: row['count'] for row in state_changed['metrics']}
        self.assertGreater(counts['PAYROLL'], 0)
        self.assertIn('PAYROLL_ACTIVITY_CHANGED', self.codes(state_changed))

        with store_context(store):
            SalaryActivity.objects.filter(pk=activity.pk).update(is_void=False)
        restored = self.obligations(store)
        counts = {row['code']: row['count'] for row in restored['metrics']}
        self.assertEqual(counts['PAYROLL'], 0)
        self.assertNotIn('PAYROLL_UNVERIFIABLE', self.codes(restored))

    def test_rights_confirmation_requires_cleared_items_and_reblocks_new_grant(self):
        store = self.first
        with store_context(store):
            boss = self.boss(810020, 'asset-rights-boss')
            Wallet.objects.create(account=boss, balance=0)
            self.points(boss, 0)
            tier = VipTier.objects.create(boss_type=make_boss_type(), level=1, recharge_threshold=0)
            grant = MemberBenefitGrant.objects.create(
                account=boss, tier=tier, event_key='asset-rights-grant-1',
                name='待交付权益', kind='SERVICE', quantity=1, details={'desc': '待履行'},
            )
            intent = WeChatRechargeIntent.objects.create(
                buyer=boss, buyer_cycle=boss.business_cycle, client_request_id='asset-wx-1',
                merchant_order_no='WX-ASSET-ORDER-1', mchid='mchid', appid='appid',
                openid='openid', amount_fen=100, recharge_quote={}, points_rate=100,
                last_submit_at=timezone.now(),
            )
        self.enter_settlement(store)
        blocked = self.obligations(store)
        codes = set(self.codes(blocked))
        self.assertIn('MEMBER_BENEFIT_GRANT_UNSETTLED', codes)
        self.assertIn('WECHAT_RECHARGE_ORDER_UNRESOLVED', codes)
        self.assertNotIn('不得输出', str(blocked))
        self.assertEqual(self.confirm_rights(store, 'asset-rights-refused-1').status_code, 409)

        disposed = self.client.post(self.url(store, '/dispose-right'), {
            'grant_id': grant.pk, 'reason': '凭原约定作废核销待交付权益',
            'proof_sha256': PROOF, 'client_request_id': 'asset-rights-grant-dispose-1',
        }, format='json')
        self.assertEqual(disposed.status_code, 201, disposed.content)
        with store_context(store):
            self.assertEqual(StoreClosureBenefitGrantDisposal.objects.count(), 1)
        self.assertEqual(self.confirm_rights(store, 'asset-rights-refused-2').status_code, 409)

        with store_context(store):
            WeChatRechargeIntent.objects.filter(pk=intent.pk).update(channel_closed_at=timezone.now())
        confirmed = self.confirm_rights(store, 'asset-rights-ok')
        self.assertEqual(confirmed.status_code, 201, confirmed.content)
        cleared = self.obligations(store)
        counts = {row['code']: row['count'] for row in cleared['metrics']}
        self.assertEqual(counts['OTHER_RIGHTS'], 0)
        self.assertNotIn('OTHER_RIGHTS_UNVERIFIABLE', self.codes(cleared))
        self.assertNotIn('OTHER_RIGHTS_UNVERIFIABLE', {row['code'] for row in cleared['blockers']})
        with store_context(store):
            self.assertEqual(StoreClosureRightsConfirmation.objects.count(), 1)

        with store_context(store):
            MemberBenefitGrant.objects.create(
                account=boss, tier=tier, event_key='asset-rights-grant-2',
                name='确认后新权益', kind='SERVICE', quantity=1,
            )
        reblocked = self.obligations(store)
        counts = {row['code']: row['count'] for row in reblocked['metrics']}
        self.assertEqual(counts['OTHER_RIGHTS'], 1)
        self.assertIn('MEMBER_BENEFIT_GRANT_UNSETTLED', self.codes(reblocked))
        self.assertEqual(self.confirm_rights(store, 'asset-rights-refused-3').status_code, 409)

    def test_guarantee_net_received_blocks_until_offline_refund_recorded(self):
        store = self.first
        self.enter_settlement(store)
        configured = self.client.put(
            f'/api/admin/platform/store-management/{store.pk}/guarantee',
            {'amount_due_fen': 10000, 'expected_version': 0, 'reason': 'SA02 保证金合同登记'},
            format='json',
        )
        self.assertEqual(configured.status_code, 200, configured.content)
        receipt = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/guarantee/events',
            {'business_key': 'ASSET-GUAR-RECEIPT-1', 'client_request_id': 'asset-guar-receipt-1',
             'direction': 'RECEIPT', 'amount_fen': 6000, 'occurred_at': '2026-11-20T10:00:00+08:00',
             'evidence_sha256': hashlib.sha256(b'asset-guarantee-receipt').hexdigest(),
             'evidence_ref': 'offline:asset/guarantee-receipt-1'}, format='json',
        )
        self.assertEqual(receipt.status_code, 201, receipt.content)
        blocked = self.obligations(store)
        self.assertIn('GUARANTEE_REFUND_PENDING', self.codes(blocked))
        self.assertEqual(self.confirm_rights(store, 'asset-guar-rights-refused').status_code, 409)

        refund = self.client.post(
            f'/api/admin/platform/store-management/{store.pk}/guarantee/events',
            {'business_key': 'ASSET-GUAR-REFUND-1', 'client_request_id': 'asset-guar-refund-1',
             'direction': 'REFUND', 'amount_fen': 6000, 'occurred_at': '2026-11-21T10:00:00+08:00',
             'evidence_sha256': hashlib.sha256(b'asset-guarantee-refund').hexdigest(),
             'evidence_ref': 'offline:asset/guarantee-refund-1'}, format='json',
        )
        self.assertEqual(refund.status_code, 201, refund.content)
        cleared = self.obligations(store)
        self.assertNotIn('GUARANTEE_REFUND_PENDING', self.codes(cleared))
        self.assertEqual(self.confirm_rights(store, 'asset-guar-rights-ok').status_code, 201)
        self.assertEqual(
            next(row for row in self.obligations(store)['metrics'] if row['code'] == 'OTHER_RIGHTS')['count'],
            0,
        )

    def test_store_card_principal_blocks_until_pc04_refund_completed(self):
        store = self.first
        with store_context(store):
            boss = self.boss(810040, 'asset-card-boss')
            Wallet.objects.create(account=boss, balance=0)
            self.points(boss, 0)
            product = PrepaidCardProduct.objects.create(
                name='闭店退卡档', opening_fen=10000, minimum_renewal_fen=100,
                principal_ceiling_fen=900000, price_rate=100, eligible_service_ids=[11],
                enabled=True, review=PrepaidCardProduct.Review.APPROVED,
            )
            card = BossCard.objects.create(
                boss=boss, product=product, status=BossCard.Status.ACTIVE,
                principal_hundredths=1000, opening_version=1, opening_price_rate=100,
                opening_service_ids=[11],
            )
        self.enter_settlement(store)
        blocked = self.obligations(store)
        self.assertIn('STORE_CARD_REFUND_PENDING', self.codes(blocked))
        self.assertEqual(self.confirm_rights(store, 'asset-card-rights-refused').status_code, 409)

        with store_context(store):
            BossCard.objects.filter(pk=card.pk).update(status=BossCard.Status.FROZEN)
            case = StoreCardRefundCase.objects.create(
                card=card, boss=boss, store_slug=store.slug, business_cycle=boss.business_cycle,
                status='FROZEN', active_key='ACTIVE', version=1,
                principal_hundredths=1000, tail_hundredths=0, gross_refund_fen=100,
                fee_mode='NONE', fee_fen=0, refund_fen=100, fee_policy='PC04_NONE_V1',
                terms_snapshot={}, prepared_by=str(self.super.pk), prepared_at=timezone.now(),
            )
        self.assertIn('STORE_CARD_REFUND_PENDING', self.codes(self.obligations(store)))

        result, created, _event = record_card_refund_payment(self.super, store, case.pk, {
            'amount_fen': 100, 'external_reference': 'BANK-CARD-REFUND-0001',
            'proof_sha256': PROOF, 'occurred_at': datetime.now(datetime_timezone.utc),
            'client_request_id': 'asset-card-refund-pay-1',
        })
        self.assertTrue(created)
        self.assertEqual(result['status'], 'PAID')
        cleared = self.obligations(store)
        self.assertNotIn('STORE_CARD_REFUND_PENDING', self.codes(cleared))
        self.assertEqual(self.confirm_rights(store, 'asset-card-rights-ok').status_code, 201)
        self.assertEqual(
            next(row for row in self.obligations(store)['metrics'] if row['code'] == 'OTHER_RIGHTS')['count'],
            0,
        )

    def test_permissions_idempotency_and_overview(self):
        store = self.first
        with store_context(store):
            boss = self.boss(810050, 'asset-perm-boss')
            Wallet.objects.create(account=boss, balance=300)
            PointFundingLot.objects.create(
                account=boss, source_key='asset:perm:gift', kind='GIFT', remaining=300,
            )
            self.points(boss, 50)
        self.enter_settlement(store)
        body = {
            'account_id': boss.pk, 'business_cycle': boss.business_cycle,
            'reason': '权限与幂等测试处置', 'client_request_id': 'asset-perm-dispose-1',
        }
        self.assertEqual(self.finance_client.get(self.url(store)).status_code, 200)
        self.assertEqual(self.finance_client.post(self.url(store, '/dispose'), body, format='json').status_code, 403)
        self.assertEqual(self.viewer_client.get(self.url(store)).status_code, 403)
        first = self.dispose(store, body)
        self.assertEqual(first.status_code, 201, first.content)
        replay = self.dispose(store, body)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.data['data']['replayed'])
        self.assertEqual(replay.data['data']['id'], first.data['data']['id'])
        with store_context(store):
            self.assertEqual(StoreClosureAssetDisposal.objects.filter(account=boss).count(), 1)
            wallet = Wallet.objects.get(account=boss)
            self.assertEqual(wallet.balance, 0)
            self.assertEqual(Transaction.objects.filter(wallet=wallet, tx_type='ADJUST').count(), 1)
            self.assertEqual(
                PointLedger.objects.filter(account=boss, kind='CLOSURE_ASSET_DISPOSAL').count(), 1,
            )
        conflict = self.dispose(store, {**body, 'reason': '同号不同内容'})
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['errorCode'], 'REQUEST_ID_CONFLICT')

        payroll = self.confirm_payroll(store, 'asset-perm-payroll-1')
        self.assertEqual(payroll.status_code, 201, payroll.content)
        payroll_replay = self.confirm_payroll(store, 'asset-perm-payroll-1')
        self.assertEqual(payroll_replay.status_code, 200, payroll_replay.content)
        self.assertTrue(payroll_replay.data['data']['replayed'])
        self.assertEqual(payroll_replay.data['data']['id'], payroll.data['data']['id'])
        payroll_conflict = self.confirm_payroll(store, 'asset-perm-payroll-1', proof='a' * 64)
        self.assertEqual(payroll_conflict.status_code, 409)
        rights = self.confirm_rights(store, 'asset-perm-rights-1')
        self.assertEqual(rights.status_code, 201, rights.content)
        rights_conflict = self.confirm_rights(store, 'asset-perm-rights-1', reason='同号不同原因')
        self.assertEqual(rights_conflict.status_code, 409)

        overview = self.finance_client.get(self.url(store) + f'?account_id={boss.pk}')
        self.assertEqual(overview.status_code, 200, overview.content)
        row = overview.data['data']['accounts'][0]
        self.assertEqual(
            (row['gift_units'], row['points_hundredths'], row['wallet_units'],
             row['needs_disposal'], row['latest_disposal_id']),
            (0, 0, 0, False, first.data['data']['id']),
        )
